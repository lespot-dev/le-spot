"""Parseurs des sites de salles. Chaque parseur renvoie une liste d'Événements."""
import base64
import html
import json
import os
import queue
import re
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests
from bs4 import BeautifulSoup, Comment, Doctype, NavigableString, Tag
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

from config import FESTIVALS_TITRES, LIEUX_CANONIQUES, SOURCES
from normalize import detecter_categorie, groupe_valide, normaliser, sans_accents, tete_affiche

MOIS_FR = {
    "janvier": 1, "janv": 1, "fevrier": 2, "fevr": 2, "mars": 3,
    "avril": 4, "avr": 4, "mai": 5, "juin": 6, "juillet": 7, "juil": 7,
    "aout": 8, "septembre": 9, "sept": 9, "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11, "decembre": 12, "dec": 12,
}

# User-Agent de navigateur : plusieurs salles filtrent les robots par UA et
# renvoient alors une page 200 sans contenu (0 événement, sans erreur).
# 'From' garde une trace polie du robot pour les webmasters.
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "fr-FR,fr;q=0.9",
    "From": "lespot.musique@gmail.com",
}


def http_get(url: str, essais: int = 2) -> str:
    """GET avec relance (1s) : un timeout isolé ne tue plus la source.
    Timeout court : 30 s sur chaque fiche injoignable faisaient durer
    l'enrichissement des 300+ fiches plus de 10 minutes. Plafond de 10 Mo :
    une réponse géante (relais en crise, fichier détourné...) est tronquée
    au lieu de saturer la mémoire du runner et tuer toute la collecte."""
    erreur = None
    for tentative in range(essais):
        reponse = None
        try:
            reponse = requests.get(url, headers=HEADERS, timeout=12, stream=True)
            reponse.raise_for_status()
            morceaux, taille = [], 0
            for morceau in reponse.iter_content(65536):
                taille += len(morceau)
                if taille > 10 * 1024 * 1024:
                    raise requests.RequestException(f"réponse > 10 Mo : {url}")
                morceaux.append(morceau)
            brut = b"".join(morceaux)
            return brut.decode(reponse.encoding or "utf-8", "replace")
        except requests.RequestException as e:
            erreur = e
            time.sleep(1 + tentative)
        finally:
            if reponse is not None:
                reponse.close()
    raise erreur


def mois_depuis(texte: str):
    """Mois dans un fragment de date, majuscules et point tolérés ('Déc', 'Avril')."""
    return MOIS_FR.get(sans_accents(texte or "").rstrip(".").lower())


def nettoyer_html(texte: str) -> str:
    """Décode les entités HTML ('&rsquo;' -> apostrophe, '&#8211;' -> tiret),
    retire les balises et resserre les espaces (les titres multi-artistes de
    certains sites arrivent avec des dizaines d'espaces par séparateur)."""
    texte = html.unescape(re.sub(r"<[^>]+>", " ", texte or ""))
    return re.sub(r"\s{2,}", " ", texte).strip()


def heure_normale(heure: str) -> str:
    """'19h30', '19h', '19:30', '20 : 00' -> '19:30' (format attendu par Notion)."""
    m = re.match(r"^(\d{1,2})\s*[h:]\s*(\d{2})?$", (heure or "").strip())
    if m:
        return f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}"
    return heure or ""


# ---------- textes voisins ----------

def _textes_bornes(el, borne_avant=None, borne_apres=None, avant=6, apres=6):
    """(lignes avant, lignes après) l'élément, les plus proches d'abord.

    Les bornes (éléments) empêchent d'empiéter sur la carte voisine : sans
    elles, un statut 'Annulé' migrait vers les événements suivants (Zénith).
    """
    lignes_avant, lignes_apres = [], []
    node = el.previous_element
    while node is not None and node is not borne_avant and len(lignes_avant) < avant:
        if isinstance(node, NavigableString) and str(node).strip():
            lignes_avant.append(str(node).strip())
        node = node.previous_element
    node = el.next_element
    while node is not None and node is not borne_apres and len(lignes_apres) < apres:
        if isinstance(node, NavigableString) and str(node).strip():
            lignes_apres.append(str(node).strip())
        node = node.next_element
    return lignes_avant, lignes_apres


# ---------- images et liens de cartes ----------

def _nettoyer_img(img, url_page: str) -> str:
    """URL propre d'une image ('' pour icônes, logos, data:...).
    srcset/data-srcset : Jazzdor met un placeholder data:image dans src et
    les VRAIES sources dans srcset -> on prend alors le candidat le plus
    large ('... 360w, ... 1920w' -> 1920w)."""
    srcset = img.get("srcset") or img.get("data-srcset") or ""
    if srcset:
        choix, largeur = "", 0
        for candidat in srcset.split(","):
            morceaux = candidat.strip().split()
            if len(morceaux) < 2:
                continue
            url_c = morceaux[0]
            if url_c.startswith(("data:", "blob:")):
                continue
            m_l = re.match(r"(\d+)w$", morceaux[-1])
            l = int(m_l.group(1)) if m_l else 0
            if url_c and l >= largeur:
                choix, largeur = url_c, l
        if choix:
            src = choix
        else:
            src = ""
    else:
        src = img.get("src") or img.get("data-src") or ""
    if not src or src.startswith(("data:", "blob:")) or src.endswith(".svg"):
        return ""
    if any(mot in src.lower() for mot in ("logo", "icone", "icon-", "banner", "avatar", "pixel")):
        return ""
    src = urljoin(url_page, src.strip())
    # '-350x524.jpg' -> '.jpg' : le nom nettoyé porte les dimensions d'origine.
    return re.sub(r"-\d{2,4}x\d{2,4}(\.[a-z0-9]+)(?:\?.*)?$", r"\1", src, flags=re.IGNORECASE)


def mots_image(cfg: dict) -> set:
    """Mots repères (ville, salle) pour repérer l'affiche de la date LOCALE
    dans les noms de fichiers ('...GCM_2027_Strasbourg-350x524.jpg')."""
    bases = {normaliser(cfg.get("ville", "").split(",")[0]), normaliser(cfg.get("lieu", ""))}
    return {m for m in bases | {w for p in bases for w in p.split()} if len(m) > 3}


def _img_preferee(candidates: list[str], mots=()) -> str:
    """Affiche de l'événement local si son nom le laisse voir (ville/salle),
    sinon la plus grande (dimensions lues dans le nom '-1080x1440'), sinon la 1re."""
    def taille(url):
        m = re.search(r"(\d{2,4})x(\d{2,4})", url)
        return int(m.group(1)) * int(m.group(2)) if m else 0
    locale = [u for u in candidates
              if any(mot in sans_accents(u.rsplit("/", 1)[-1]).lower() for mot in mots)]
    pool = locale or candidates
    return max(pool, key=taille) if pool else ""


def _choisir_image(carte, url_page: str, mots=()) -> str:
    urls = []
    for img in carte.find_all("img"):
        src = _nettoyer_img(img, url_page)
        if src and src not in urls:
            urls.append(src)
    return _img_preferee(urls, mots)


def _media_avant(el, url_page: str, arret=("h2", "h3", "h4"), mots=()) -> tuple[str, str]:
    """(image, lien) de la carte qui précède l'élément titre."""
    lien, urls = "", []
    node = el.previous_element
    while node is not None:
        nom = getattr(node, "name", "")
        if nom in arret:
            break
        if nom == "img":
            src = _nettoyer_img(node, url_page)
            if src and src not in urls:
                urls.append(src)
        elif nom == "a" and not lien and node.get("href"):
            lien = urljoin(url_page, node["href"])
        node = node.previous_element
    return _img_preferee(urls, mots), lien


def _img_avant(el, url_page: str, mots=()) -> str:
    image, _ = _media_avant(el, url_page, arret=(), mots=mots)
    return image


def annee_par_defaut(jour: int, mois: int) -> int:
    """Année d'une date sans année : cette année si à venir, ou passée
    depuis peu (30 jours) : l'événement resté en ligne sera alors filtré
    comme déjà passé au lieu de créer un fantôme un an plus tard
    (Grillen : '09 décembre' lu 2027 au lieu de 2026). Au-delà, c'est une
    récurrence annuelle encore lointaine : année suivante."""
    aujourdhui = date.today()
    try:
        candidat = date(aujourdhui.year, mois, jour)
    except ValueError:  # 29 février hors année bissextile
        return aujourdhui.year + 1
    if candidat >= aujourdhui - timedelta(days=30):
        return aujourdhui.year
    return aujourdhui.year + 1


def lieu_canonique(texte: str, defaut: dict) -> dict:
    """Salle connue (config.LIEUX_CANONIQUES) dans un texte, sinon le défaut."""
    cle = sans_accents(texte or "").lower()
    for alias, (salle, ville, dept) in LIEUX_CANONIQUES.items():
        if sans_accents(alias).lower() in cle:
            return {"lieu": salle, "ville": ville, "departement": dept}
    return {"lieu": defaut.get("lieu", ""), "ville": defaut.get("ville", ""),
            "departement": defaut.get("dept", "")}


def _sans_concert_de(titre: str) -> str:
    """'Concert de Machin', "Concert d'Autre", 'Concert du Trio', 'Concert
    des Soeurs' -> 'Machin', 'Autre', ... Le préfixe ne dit rien sur
    l'affiche et polluait Groupes, l'empreinte de fusion et les pages
    artiste (Marché Off titre tous ses concerts ainsi) : généralisé à
    toutes les sources. 'Concert' seul n'est pas touché (jeté ailleurs)."""
    m = re.match(r"^concert\s+(?:de|d'|du|des)\s+(.{2,})$", (titre or "").strip(), re.I)
    return m.group(1).strip() if m else titre


def _evenement(nom_source: str, cfg: dict, titre: str, artistes_brut: str, date_ev,
               heure: str, categorie: str = "", genres: str = "", statut: str = "",
               complement: str = "", image: str = "", lieu: dict | None = None,
               url_billetterie: str = "", type_ev: str = "", prix: str = "",
               description: str = "", url_evenement: str = "",
               salle: str = "", heure_fin: str = "") -> dict:
    """Dictionnaire Événement standard ; Festival si 'festi' dans le titre.
    Nettoyage global : entités HTML décodées, heure normalisée ('19h30' ->
    '19:30'), catégorie déduite des genres/description si le site n'en donne pas."""
    ou = lieu or {"lieu": cfg["lieu"], "ville": cfg["ville"], "departement": cfg.get("dept", "")}
    # Canonisation GLOBALE des lieux : 'Zénith Europe' (See You Soon),
    # 'Zenith Strasbourg' (Label LN) et 'Zénith de Strasbourg Europe' (Zénith)
    # doivent donner la MÊME salle, sinon les doublons inter-sources ne se
    # reconnaissent pas. Sans alias reconnu : la valeur d'origine.
    ou = lieu_canonique(ou.get("lieu", ""),
                        {"lieu": ou.get("lieu", ""), "ville": ou.get("ville", ""),
                         "dept": ou.get("departement", cfg.get("dept", ""))})
    titre, artistes_brut = nettoyer_html(titre), nettoyer_html(artistes_brut)
    # 'Concert de Machin' -> 'Machin' (voir _sans_concert_de) : titre ET
    # artistes, pour des Groupes et des fusions propres.
    titre = _sans_concert_de(titre)
    artistes_brut = _sans_concert_de(artistes_brut)
    complement, description = nettoyer_html(complement), nettoyer_html(description)
    salle = nettoyer_html(salle)  # précision du lieu ('Amphithéâtre de Plein Air'...)
    heure = heure_normale(heure)
    # Heure de FIN quand le site la donne ('20:30 - 23:00') : colonne
    # séparée pour réutilisation des données. '23:59' d'une fin de soirée
    # n'est crédible que distincte du début.
    heure_fin = heure_normale(heure_fin)
    if heure_fin and heure_fin == heure:
        heure_fin = ""
    # Prix : une seule écriture pour la gratuité ('Gratos', 'Entrée Libre',
    # '0 €', 'Prix libre'... -> 'Gratuit'), quelle que soit la source.
    if prix and re.search(r"gratuit|gratos|entr[ée]e\s+libre|prix\s+libre", prix, re.I):
        prix = "Gratuit"
    elif prix and re.fullmatch(r"0(?:[,.]0{1,2})?\s*€?", prix.strip()):
        prix = "Gratuit"
    if not categorie:
        categorie = detecter_categorie(f"{genres} {complement} {description}")
    if not type_ev:
        # 'fest' couvre 'festival', 'festi', 'FEST'... dans le titre OU les artistes.
        type_ev = "Festival" if "fest" in f"{titre} {artistes_brut}".lower() else "Concert"
    if type_ev != "Festival" and (any(f in titre.lower() for f in FESTIVALS_TITRES)
                                  or re.search(r"\bfests?\b|\bfestiv", titre, re.I)):
        type_ev = "Festival"  # 'Rock Your Brain Fest', '... Festival' même abrégé
    return {
        "titre": titre,
        "complement": complement,
        "artistes_brut": artistes_brut,
        "date": date_ev.isoformat(),
        "heure": heure,
        "heure_fin": heure_fin,
        "lieu": ou["lieu"],
        "salle": salle,
        "ville": ou["ville"],
        "departement": ou["departement"],
        "categorie": categorie,
        "type": type_ev,
        "source": nom_source,
        "url_billetterie": url_billetterie,
        "url_evenement": url_evenement or url_billetterie,
        "image": image,
        "genres": genres,
        "statut_billetterie": statut,
        "prix": prix,
        "description": description,
    }


def _prix_fiche(texte: str) -> str:
    """Premier tarif d'un texte de fiche ('Tarif plein 39 €', 'Pré-ventes :
    25€', '24,5 €'...) -> '24,5 €'. Variantes de gratuité ('gratuit',
    'gratos', 'entrée libre', '0 €'...) -> 'Gratuit'. Sinon ''."""
    m_grat = re.search(r"gratuit|gratos|entr[ée]e\s+libre|prix\s+libre", texte, re.I)
    # Plage de tarifs Eurométropole ('De 6€ à 62€') : lue telle quelle.
    m_plage = re.search(r"de\s+(\d+(?:[.,]\d{1,2})?)\s*€\s*à\s+"
                        r"(\d+(?:[.,]\d{1,2})?)\s*€", texte, re.I)
    if m_plage and (not m_grat or m_plage.start() < m_grat.start()):
        return f"De {m_plage.group(1)} € à {m_plage.group(2)} €"
    m = (re.search(r"tarif[^\d\n]{0,30}(\d+(?:[.,]\d{1,2})?)\s*€", texte, re.I)
         or re.search(r"pr[ée]-?vente\w*[^\d\n]{0,25}?(\d+(?:[.,]\d{1,2})?)\s*€", texte, re.I)
         or re.search(r"\b(\d+(?:[.,]\d{1,2})?)\s*€", texte))
    if m and m.group(1).replace(",", ".").rstrip("0").rstrip(".") in ("", "0"):
        return "Gratuit"  # '0 €'
    if m and (not m_grat or m.start() < m_grat.start()):
        return f"{m.group(1)} €"
    return "Gratuit" if m_grat else ""


# --- Rendu local (Playwright) -------------------------------------------------
# Un vrai navigateur Chromium tourne DANS le runner GitHub Actions (gratuit,
# open source, aucune API ni service externe) : il rend le JavaScript des
# sites qui vident leur GET direct. L'API Playwright ne se partage pas entre
# threads : un unique thread « rendeur » possède le navigateur et traite une
# file de demandes (les autres threads attendent leur tour via Future).

_file_rendu: "queue.Queue" = queue.Queue()


def _boucle_rendu():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        navigateur = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        contexte = navigateur.new_context(
            user_agent=HEADERS["User-Agent"], locale="fr-FR",
            viewport={"width": 1366, "height": 900})
        while True:
            url, attente_ms, cliques, futur = _file_rendu.get()
            if url is None:
                break
            page = contexte.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                # Les agendas chargent leurs cartes en Ajax après la page :
                # on lui laisse un petit délai.
                page.wait_for_timeout(attente_ms)
                if cliques:
                    # 1) Défilement jusqu'en bas : le 'Voir plus' n'existe
                    #    pas toujours en texte (Grillen : chargement de la
                    #    suite du listing au scroll, infinite scroll) et un
                    #    bouton présent peut n'apparaître qu'une fois visible.
                    #    Seulement pour les sources qui demandent des cliques :
                    #    le scroll coûterait ~4 s à CHAQUE fiche autrement.
                    for _ in range(8):
                        page.mouse.wheel(0, 12000)
                        page.wait_for_timeout(500)
                    # 2) Bouton 'En savoir plus' / 'Load more' qui charge la suite
                    # du listing en Ajax SANS changer d'URL : on clique jusqu'à
                    # disparition (12 fois au plus, par sécurité).
                    for _ in range(12):
                        boutons = page.get_by_text(re.compile(cliques, re.IGNORECASE))
                        if boutons.count() == 0:
                            break
                        try:
                            boutons.last.click(timeout=3000)
                            page.wait_for_timeout(1200)
                        except Exception:
                            break
                futur.set_result(page.content())
            except BaseException as erreur:
                futur.set_exception(erreur)
            finally:
                page.close()


_rendu_thread_demarre = False
_rendu_verrou = threading.Lock()


def _rendu_playwright(url: str, attente_ms: int = 2500, cliques: str = "") -> str:
    """HTML rendu par le navigateur local ; '' si Playwright est absent
    (ordi perso sans Chromium) ou en échec : les relais prennent alors le
    relais. Avec `cliques` (expression régulière), on clique les boutons
    'En savoir plus' qui chargent la suite du listing en Ajax."""
    global _rendu_thread_demarre
    try:
        import playwright  # noqa: F401
    except ImportError:
        return ""
    with _rendu_verrou:
        if not _rendu_thread_demarre:
            threading.Thread(target=_boucle_rendu, daemon=True).start()
            _rendu_thread_demarre = True
    futur = Future()
    _file_rendu.put((url, attente_ms, cliques, futur))
    try:
        return futur.result(timeout=120)
    except Exception:
        return ""


_domaines_sans_relais: set[str] = set()  # secours échoué 3 fois de suite : on ne réessaie plus
# 'seeyousoon.info' pré-seedé : fiches = coquille JavaScript en GET direct,
# l'enrichissement doit passer d'emblée par le navigateur.
_domaines_navigateur: set[str] = {"seeyousoon.info"}  # GET direct déjà échoué : pages suivantes -> navigateur/relais directement
# Domaines où le GET direct ne rend JAMAIS le contenu (agenda en JavaScript,
# rendu selon la langue du serveur) : navigateur direct, dès le 1er appel.
# Le navigateur Playwright rend en fr-FR : Mapado ne mélange plus de pages
# anglaises (dates 'Wed, Feb 17, 2027') au listing français.
_DOMAINES_NAVIGATEUR_FORCE: set[str] = {"tanzmatten-billetterie.mapado.com"}
_echecs_secours: dict[str, int] = {}  # domaine -> échecs totaux consécutifs
_dernier_relais = 0.0
_etat_fetch = threading.local()  # par thread : sauter le GET direct (2e essai)


def _rendu_secours(url: str, cliques: str = "") -> str:
    """HTML d'une page quand le GET direct est vidé (mur de consentement,
    agenda en JavaScript, filtrage des robots). Voies essayées dans l'ordre :
    navigateur Chromium local (rend le JavaScript, gratuit, sans service
    externe), puis relais publics allorigins et codetabs (HTML brut, autres
    adresses IP). Chaque tentative est affichée pour diagnostiquer dans le
    log GitHub."""
    domaine = re.search(r"https?://([^/]+)/", url)
    if domaine and domaine.group(1) in _domaines_sans_relais:
        return ""
    # 1 : navigateur local, le seul qui rend le JavaScript.
    html_nav = _rendu_playwright(url, cliques=cliques)
    if html_nav and "<" in html_nav and len(html_nav) > 500:
        if domaine:
            # Le GET direct a échoué sur ce domaine : les pages suivantes
            # iront directement au navigateur (gain de temps, moins de
            # requêtes inutiles aux sites qui ralentissent les robots).
            _domaines_navigateur.add(domaine.group(1))
            _echecs_secours[domaine.group(1)] = 0
        print(f" [fetch] navigateur a rendu {url}")
        return html_nav
    # Diagnostic : le navigateur a échoué (timeout, page blanche) ou a rendu
    # une page trop courte ; on le dit dans le log avant de passer aux relais.
    if html_nav:
        print(f" [fetch] navigateur : rendu trop court pour {url} ({len(html_nav)} car.)")
    else:
        print(f" [fetch] navigateur : échec de rendu pour {url}")
    # 2 : relais HTTP publics, HTML brut. Ils débloquent les murs de
    #    consentement, pas les agendas JavaScript.
    global _dernier_relais
    attente = 1.5 - (time.time() - _dernier_relais)
    if attente > 0:
        time.sleep(attente)
    _dernier_relais = time.time()
    cible = quote(url, safe="")
    for nom, relais_url in [
        ("allorigins", f"https://api.allorigins.win/raw?url={cible}"),
        ("codetabs", f"https://api.codetabs.com/v1/proxy?quest={cible}"),
    ]:
        try:
            reponse = requests.get(relais_url, headers=HEADERS, timeout=25)
            if reponse.ok and "<" in reponse.text and len(reponse.text) > 500:
                if domaine:
                    _domaines_navigateur.add(domaine.group(1))
                    _echecs_secours[domaine.group(1)] = 0
                print(f" [fetch] {nom} a rendu {url}")
                return reponse.text
            print(f" [fetch] {nom} : code {reponse.status_code} pour {url}")
        except requests.RequestException as erreur:
            print(f" [fetch] {nom} injoignable pour {url} ({erreur.__class__.__name__})")
    if domaine:
        # Blacklist molle : 3 échecs TOTAUX consécutifs pour un domaine,
        # pas un seul (un fiche lente ne doit pas couper tout un site).
        cle = domaine.group(1)
        _echecs_secours[cle] = _echecs_secours.get(cle, 0) + 1
        if _echecs_secours[cle] >= 3:
            _domaines_sans_relais.add(cle)
            print(f" [fetch] aucun secours n'a réussi 3 fois de suite pour {cle} : "
                  "les autres pages de ce site ne réessaieront pas.")
    return ""


def _get_rendu(url: str, motif: str = "", cliques: str = "") -> str:
    """HTML d'une page : GET direct, puis navigateur local / relais publics si
    le contenu direct ne contient pas le motif attendu (page vide, mur,
    robot). Sans motif, le contenu direct n'est jamais suffisant (utilisé
    par le script de test). `cliques` : boutons 'En savoir plus' à cliquer
    dans le navigateur (listings qui chargent la suite en Ajax)."""
    domaine = re.search(r"https?://([^/]+)/", url)
    if (getattr(_etat_fetch, "sans_direct", False)
            or (domaine and domaine.group(1) in (_domaines_navigateur
                                                 | _DOMAINES_NAVIGATEUR_FORCE))):
        return _rendu_secours(url, cliques)  # 2e essai ou domaine déjà vu en échec : secours uniquement
    try:
        brut = http_get(url, essais=1)
    except requests.RequestException as erreur:
        print(f" [fetch] GET direct impossible pour {url} ({erreur.__class__.__name__})")
        brut = ""
    if motif and brut and len(brut) > 2000 and re.search(motif, brut):
        return brut
    if brut:
        print(f" [fetch] {url} : contenu direct insuffisant, relais en secours...")
    return _rendu_secours(url, cliques) or brut


def _avec_relais_si_vide(parseur):
    """Si un parseur ne trouve RIEN au premier passage (page directe vidée dont
    la coquille ressemble au contenu, contenu rendu trop tard...), on relance
    tout le parseur en sautant le GET direct : il travaillera sur le HTML
    rendu par le navigateur local ou les relais."""
    def wrapper(nom: str = ""):
        evenements = parseur(nom)
        if evenements:
            return evenements
        cfg = SOURCES.get(nom) or {}
        if not cfg.get("url"):
            return evenements
        print(f" [fetch] {nom} : 0 événement, nouvel essai complet via relais...")
        _etat_fetch.sans_direct = True
        try:
            return parseur(nom)
        finally:
            _etat_fetch.sans_direct = False
    return wrapper


def _fiches_parallele(urls: list[str], max_workers: int = 6, motif: str = "") -> dict[str, str]:
    """Récupère plusieurs pages en parallèle (I/O pur) -> {url: html}, '' en
    échec. Six connexions par site au plus : chaque source tourne déjà dans
    son propre thread, on ne dépasse donc pas 6 requêtes simultanées par site.
    Avec un motif, chaque page est vérifiée et rendue par le navigateur local
    (ou les relais) si elle ne le contient pas (mur de consentement, robot)."""
    def une(url: str):
        try:
            return url, (_get_rendu(url, motif) if motif else http_get(url, essais=1))
        except requests.RequestException:
            return url, ""
    fiches = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for url, html in pool.map(une, [u for u in dict.fromkeys(urls) if u]):
            fiches[url] = html
    return fiches


# --- Enrichissement générique --------------------------------------------------
# Presque tous les sites déposent une description, une image et parfois les
# tarifs dans les métadonnées OpenGraph de leur fiche d'événement : on les lit
# quand le listing ne donne pas l'info. Les liens vers les plateformes de
# billetterie sont reconnus par domaine ou par texte du lien.

DOMAINES_BILLETTERIE = (
    "shotgun.live", "mapado.com", "billetweb", "weezevent.com", "digitick.com",
    "ticketmaster", "fnacspectacles", "billetreduc", "dice.fm", "seetickets",
    "uidlik", "helloasso", "billetlibre", "guichet.com",
    # themisweb.fr : plateforme de billetterie de l'Eurométropole
    # (indiv.themisweb.fr, liens class='btn-billeterie' des fiches
    # culture.strasbourg.eu).
    "themisweb.fr",
)


def _liens_billetterie(soup, base: str) -> str:
    """Premier lien de billetterie d'une fiche (domaine connu, ou texte du
    lien du style 'Réserver' / 'Billetterie')."""
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        texte = a.get_text(" ", strip=True)
        if any(d in href for d in DOMAINES_BILLETTERIE):
            return href
        if re.search(r"billetterie|r[ée]server|acheter|buy tickets|billet\b", texte, re.I):
            # Page billetterie GÉNÉRIQUE du site (le lien 'Billetterie' du
            # menu, ex. Label LN -> /billetterie.html) : elle ne porte aucune
            # info du concert, on ne la retient jamais.
            if re.search(r"/billetterie(\.html?)?/?$", re.sub(r"[?#].*$", "", href)):
                continue
            return href
    return ""


def _statut_fiche(texte: str) -> str:
    """Statut annoncé sur une fiche : 'Annulé', 'Reporté' ou 'Complet'.
    'Complet' n'est retenu qu'à proximité de billets/places, pour éviter les
    faux positifs ('programme complet')."""
    if re.search(r"\bannul[ée]e?s?\b", texte, re.I):
        return "Annulé"
    # 'Bientôt complet' AVANT le test 'Complet' : sinon le mot 'complet'
    # tout court l'emportait (The Ocean au Grillen noté Complet à tort).
    if re.search(r"bient[ôo]t\s+complet", texte, re.I):
        return "Bientôt complet"
    # 'reporté' avec accent obligatoire : 'Information report : les billets
    # du 10 novembre restent valables' (Label LN) n'est PAS un report.
    if re.search(r"\breport[ée](?:e?s)?\b", texte, re.I):
        return "Reporté"
    if re.search(r"((billet|place|ticket|entr[ée]e)s?[^.]{0,60}\bcomplet|\bcomplet\b[^.]{0,60}(billet|place|ticket|entr[ée]e))", texte, re.I):
        return "Complet"
    # 'épuisée(s)' / 'sold out' : badges de billetterie, PAS les récits.
    # 'Après un passage remarqué quasi SOLD OUT en 2022, The Ocean revient...'
    # raconte une TOUNÉE PASSÉE : ignoré (The Ocean au Grillen était noté
    # 'Complet' à tort). Un badge réel n'est encadré ni par 'quasi/presque',
    # ni par une année.
    for m in re.finditer(r"[ée]puis[ée]e?s?|sold\s*out", texte, re.I):
        contexte = (texte[max(0, m.start() - 60):m.start()]
                    + " " + texte[m.end():m.end() + 60])
        if re.search(r"quasi|presque|passage|en\s+(?:19|20)\d\d", contexte, re.I):
            continue
        return "Complet"
    return ""


def _horaires_fiche(texte: str) -> tuple[str, str]:
    """(heure de début, heure de fin) d'une fiche : '20h30', '20:30',
    '20 h 30', '20 : 00' (composants web séparés en spans). Ordre de
    priorité pour le DÉBUT : horaire près de 'début/concert/spectacle',
    puis premier horaire isolé HORS 'portes' (l'horaire des portes n'est
    pas celui du concert), puis 'portes 19h' en dernier recours. Durées
    ('durée 2h30') ignorées. La FIN est cherchée juste derrière le début
    ('20:30 - 23:00', 'de 20h à 23h', 'jusqu'à 23h59') : pris au-delà,
    on capturerait l'horaire d'un autre bloc de la page."""
    texte = texte.lower()

    def horaires(motif: str, evite_portes: bool = False) -> tuple[str, str]:
        for m in re.finditer(motif, texte):
            if evite_portes and "porte" in texte[max(0, m.start() - 15):m.start()]:
                continue
            if "durée" in texte[max(0, m.start() - 10):m.start()]:
                continue
            h, mn = int(m.group(1)), int(m.group(2) or 0)
            if h > 23 or mn > 59:
                continue
            debut = heure_normale(f"{h}h{mn:02d}")
            # Fin : un 2e horaire dans les 30 caractères qui suivent.
            suite = texte[m.end():m.end() + 30]
            m_f = re.match(r"[^\d\n]{0,30}?(\d{1,2})\s*[h:]\s*(\d{2})?\b", suite)
            fin = ""
            if m_f:
                h2, mn2 = int(m_f.group(1)), int(m_f.group(2) or 0)
                if h2 <= 23 and mn2 <= 59:
                    cand = heure_normale(f"{h2}h{mn2:02d}")
                    if cand != debut:
                        fin = cand
            return debut, fin
        return "", ""

    t, f = horaires(r"(?:d[ée]but|concert|spectacle|show)"
                    r"[^\d\n]{0,25}(\d{1,2})\s*[h:]\s*(\d{2})?\b")
    if t:
        return t, f
    t, f = horaires(r"\b(\d{1,2})\s*[h:]\s*(\d{2})?\b", evite_portes=True)
    if t:
        return t, f
    return horaires(r"portes?[^\d\n]{0,25}(\d{1,2})\s*[h:]\s*(\d{2})?\b")


def _heure_fiche(texte: str) -> str:
    """Premier horaire plausible d'une fiche (voir _horaires_fiche)."""
    return _horaires_fiche(texte)[0]


_genres_wd_cache: dict[str, list[str]] = {}
_wd_dernier_appel = 0.0


def _wd_pause():
    """Wikidata : max ~1 requête/s, politesse d'usage."""
    global _wd_dernier_appel
    attente = 0.7 - (time.time() - _wd_dernier_appel)
    if attente > 0:
        time.sleep(attente)
    _wd_dernier_appel = time.time()


def _texte_wd(valeur) -> str:
    """Champ de résultat Wikidata réduit à du texte : 'label' est une chaîne,
    'match' un DICT ({'text': ..., 'language': ...}), 'aliases' une LISTE de
    chaînes. Un .strip() direct sur l'un des deux derniers plante ('dict'
    object has no attribute 'strip'), d'où cette normalisation."""
    if isinstance(valeur, dict):
        valeur = valeur.get("text") or valeur.get("label") or ""
    if isinstance(valeur, list):
        valeur = " ".join(_texte_wd(v) for v in valeur)
    return valeur.strip() if isinstance(valeur, str) else ""


def genres_wikidata(artiste: str) -> list[str]:
    """Genres (styles) d'un artiste via Wikidata, base sous CC0 (domaine
    public : utilisable commercialement, contrairement aux tags MusicBrainz,
    sous licence NC). Recherche l'entité au nom de l'artiste puis lit sa
    propriété P136 'genre' -> libellés français. Cache par nom pour le run,
    [] en cas d'échec ou d'absence."""
    cle = artiste.strip().lower()
    if not cle:
        return []
    if cle in _genres_wd_cache:
        return _genres_wd_cache[cle]
    _genres_wd_cache[cle] = []
    try:
        _wd_pause()
        recherche = requests.get(
            "https://www.wikidata.org/w/api.php",
            params={"action": "wbsearchentities", "search": artiste.strip(),
                    "language": "fr", "uselang": "fr", "type": "item",
                    "limit": 3, "format": "json"},
            headers=HEADERS, timeout=12)
        recherche.raise_for_status()
        # Correspondance stricte : la recherche Wikidata est floue, 'Vitaa &
        # Slimane' ne doit pas hériter des styles de 'Vitaa'. Sans entité au
        # nom exact (ou alias exact), on renvoie [].
        cible = sans_accents(artiste.strip().lower())
        candidats = [r.get("id") for r in recherche.json().get("search", [])
                     if r.get("id") and cible in {
                         sans_accents(_texte_wd(r.get(k)).lower())
                         for k in ("label", "match")}
                     | {sans_accents(_texte_wd(al).lower())
                        for al in (r.get("aliases") or [])}]
        for qid in candidats:
            _wd_pause()
            reponse = requests.get(
                "https://www.wikidata.org/w/api.php",
                params={"action": "wbgetentities", "ids": qid,
                        "props": "claims", "format": "json"},
                headers=HEADERS, timeout=12)
            reponse.raise_for_status()
            claims = (reponse.json().get("entities", {}).get(qid, {})
                      .get("claims", {}).get("P136") or [])
            qids_genres = []
            for affirmation in claims:
                valeur = ((affirmation.get("mainsnak") or {}).get("datavalue")
                          or {}).get("value") or {}
                if isinstance(valeur, dict) and valeur.get("id"):
                    qids_genres.append(valeur["id"])
            if not qids_genres:
                continue
            _wd_pause()
            etiquettes = requests.get(
                "https://www.wikidata.org/w/api.php",
                params={"action": "wbgetentities", "ids": "|".join(qids_genres[:5]),
                        "props": "labels", "languages": "fr|en", "format": "json"},
                headers=HEADERS, timeout=12)
            etiquettes.raise_for_status()
            genres = []
            for qid_genre in qids_genres[:5]:
                for langue in ("fr", "en"):
                    label = ((etiquettes.json().get("entities", {})
                              .get(qid_genre, {}).get("labels") or {})
                             .get(langue, {}) or {}).get("value")
                    if label:
                        genres.append(label)
                        break
            if genres:
                _genres_wd_cache[cle] = genres
                return genres
    except requests.RequestException:
        pass  # Wikidata injoignable : on continuera sans
    return _genres_wd_cache[cle]


def separer_duos(evenements: list[dict]) -> None:
    """'Vitaa & Slimane' = deux artistes ; 'Mumford & Sons' = un seul groupe.
    Le '&' seul n'est PAS un séparateur fiable (les noms de groupes en usent).
    Test Wikidata (CC0, mêmes requêtes que pour les styles) : scinde sur ' & '
    seulement si l'ensemble n'a pas d'entité musicale et que chaque moitié en
    a une. Plafonné à 10 titres par run (les requêtes Wikidata sont lentes)."""
    cibles = [ev for ev in evenements
              if " & " in (ev.get("titre") or "")
              and "+" not in ev["titre"]]
    for ev in cibles[:10]:
        titre = ev["titre"]
        parties = [p.strip() for p in titre.split(" & ") if p.strip()]
        if len(parties) != 2:
            continue
        if genres_wikidata(titre):
            continue  # l'ensemble existe (Mumford & Sons...) : pas de séparation
        genres_1, genres_2 = genres_wikidata(parties[0]), genres_wikidata(parties[1])
        if genres_1 and genres_2:
            nouveau = " + ".join(parties)
            ev["titre"] = nouveau
            ev["artistes_brut"] = nouveau
            ev["genres"] = ", ".join(genres_1)
            if not ev.get("categorie"):
                ev["categorie"] = detecter_categorie(ev["genres"])
            print(f"[duo] '{titre}' -> {nouveau}")


def enrichir_avec_fiches(evenements: list[dict]) -> None:
    """Complète description, visuel, prix, billetterie et statut depuis la
    fiche de chaque événement quand le listing ne les donne pas. Ne touche
    jamais à un champ déjà rempli, et ne relit pas les fiches qui sont déjà
    des liens de billetterie (plateformes externes)."""
    a_voir = [ev for ev in evenements
              if ev.get("url_evenement")
              and not any(d in ev["url_evenement"] for d in DOMAINES_BILLETTERIE)
              and (not ev.get("description") or not ev.get("prix")
                   or not ev.get("url_billetterie") or not ev.get("image")
                   or not ev.get("statut_billetterie") or not ev.get("heure"))]
    if not a_voir:
        return
    print(f"[fiches] complément d'infos pour {len(a_voir)} événement(s)...")
    # Domaines où le GET direct est mort (déjà vus par les parseurs) : fiches
    # via navigateur local / relais ; les autres restent en GET direct.
    urls_direct, urls_secours = [], []
    for ev in a_voir:
        d = re.search(r"https?://([^/]+)/", ev["url_evenement"])
        (urls_secours if d and d.group(1) in _domaines_navigateur
         else urls_direct).append(ev["url_evenement"])
    htmls = _fiches_parallele(urls_direct, max_workers=6)
    if urls_secours:
        htmls.update(_fiches_parallele(urls_secours, max_workers=6, motif=r"<"))
    # Fiches restées vides (timeout, file navigateur partagée, relais en
    # surcharge) : une seconde passe, sinon ces événements partent sans
    # description, prix, image ni billetterie pour de bon.
    rates = [ev for ev in a_voir if not htmls.get(ev["url_evenement"], "")]
    if rates:
        print(f"[fiches] {len(rates)} fiche(s) vide(s), nouvel essai...")
        r_direct, r_secours = [], []
        for ev in rates:
            d = re.search(r"https?://([^/]+)/", ev["url_evenement"])
            (r_secours if d and d.group(1) in _domaines_navigateur
             else r_direct).append(ev["url_evenement"])
        if r_direct:
            htmls.update(_fiches_parallele(r_direct, max_workers=6))
        if r_secours:
            htmls.update(_fiches_parallele(r_secours, max_workers=6, motif=r"<"))
    for ev in a_voir:
        page_html = htmls.get(ev["url_evenement"], "")
        if not page_html:
            continue
        soup = BeautifulSoup(page_html, "html.parser")
        if not ev.get("description"):
            # Bloc descriptif explicite AVANT les métadonnées : Galaxie
            # ('div.about-us__container__content'), fiches WooCommerce (Z7,
            # 'short-description'/'product-details') : le texte affiché est
            # plus fiable que l'og:description, souvent tronqué ou générique.
            bloc = (soup.find(id=re.compile(r"artdesc|description", re.I))
                    or soup.find(class_=re.compile(
                        r"about-us|short-description|product-details|event-details"
                        r"|event-description|container_description|css-146c3p1"
                        r"|field--name-field-texte|node-artiste-texte", re.I)))
            if bloc is not None and 120 < len(bloc.get_text(" ", strip=True)):
                ev["description"] = bloc.get_text(" ", strip=True)[:1000]
        if not ev.get("description"):
            # JSON-LD : les fiches React/Next (Mapado/Tanzmatten, Z7...)
            # embarquent une description complète côté serveur, alors que ni
            # le bloc explicite ni les métadonnées n'en donnent.
            desc_ld = str(_ld_json(soup).get("description") or "").strip()
            if len(desc_ld) > 120:
                ev["description"] = desc_ld[:1000]
        if not ev.get("description"):
            meta = (soup.find("meta", attrs={"property": "og:description"})
                    or soup.find("meta", attrs={"name": "description"}))
            # Plancher de 40 caractères : '(Sous réserve de modifications)'
            # (Z7) n'est pas une description.
            if meta and len(meta.get("content", "").strip()) > 40:
                ev["description"] = meta["content"].strip()[:1000]
        # Contenu principal de la page (main/article) : pour la description,
        # mais AUSSI pour heure/prix/statut/genres ci-dessous. Les menus et
        # blocs 'aussi au programme' annoncent des statuts d'AUTRES événements
        # ('Complet', 'Reporté' à tort : ISHA & Limsa d'Aulnay au Noumatrouff,
        # faux statuts en cascade sur le réseau Zénith).
        principal = soup.find("main") or soup.find("article")
        if principal is not None and len(principal.get_text(" ", strip=True)) <= 120:
            principal = None  # trop court : coquille vide, on garde la page
        if not ev.get("description") and principal is not None:
            # Dernier recours : contenu principal de la page (h3 + <p><strong>
            # des fiches Z7, sans classe identifiable).
            ev["description"] = principal.get_text(" ", strip=True)[:1000]
        if not ev.get("image"):
            meta = soup.find("meta", attrs={"property": "og:image"})
            if meta and meta.get("content"):
                ev["image"] = urljoin(ev["url_evenement"], meta["content"])
        # Artistes manquants : bloc 'Artistes' des fiches MEC (See You Soon...),
        # noms dans les <span class="mec-speaker-name">.
        if not ev.get("artistes_brut"):
            noms = [nettoyer_html(s.get_text(" ", strip=True))
                    for s in soup.select(".mec-speaker-name")]
            noms = [n for n in noms if n and n.lower() not in (ev.get("titre") or "").lower()]
            if noms:
                ev["artistes_brut"] = " + ".join(dict.fromkeys(noms))
        texte = (principal if principal is not None else soup).get_text(" ", strip=True)
        # Genre affiché sur la fiche en ligne courte ('Rap / Hip-Hop' au
        # Noumatrouff, 'Rock'...) : ligne de 30 caractères au plus dont le
        # style est reconnu. Les lignes de menu/description longues sont
        # écartées d'elles-mêmes.
        if not ev.get("categorie") and principal is not None:
            for l_fiche in principal.get_text("\n", strip=True).split("\n"):
                if 0 < len(l_fiche) <= 30:
                    cat_fiche = detecter_categorie(l_fiche)
                    if cat_fiche:
                        ev["categorie"] = cat_fiche
                        break
        # Horaire : la Laiterie n'affiche que l'heure des PORTES sur son
        # listing -> l'horaire de la fiche (début du concert) remplace.
        # La fiche peut aussi donner une fin ('20:30 - 23:00').
        if not ev.get("heure") or ev.get("source") == "Laiterie":
            h_fiche, f_fiche = _horaires_fiche(texte)
            if h_fiche:
                ev["heure"] = h_fiche
            if f_fiche and not ev.get("heure_fin"):
                ev["heure_fin"] = f_fiche
        # 'Durée : 1h15' affichée sur la fiche (BNU...) : heure de FIN
        # calculée quand le site ne l'annonce pas explicitement.
        if ev.get("heure") and not ev.get("heure_fin"):
            m_d = re.search(r"dur[ée]e\s*:\s*(\d{1,2})\s*h\s*(\d{2})?", texte, re.I)
            if m_d:
                debut = int(ev["heure"][:2]) * 60 + int(ev["heure"][3:5])
                fin_min = (debut + int(m_d.group(1)) * 60
                           + int(m_d.group(2) or 0)) % (24 * 60)
                ev["heure_fin"] = f"{fin_min // 60:02d}:{fin_min % 60:02d}"
        # One Woman/Man Show et stand-up que le site type LUI-MÊME
        # 'ComedyEvent' en JSON-LD : hors musique, on écarte, quelle que
        # soit la source (lecture générique des fiches ; le PMC fait la
        # même lecture sur sa billetterie). Retirés ensuite par main.py.
        types_ld = str(_ld_json(soup).get("@type") or "")
        if re.search(r"comedyevent", types_ld, re.I):
            ev["_ecarter"] = True
        if not ev.get("prix"):
            ev["prix"] = _prix_fiche(texte)
        if not ev.get("statut_billetterie") and not SOURCES.get(
                ev.get("source") or "", {}).get("statut_badge"):
            # 'statut_badge' (réseau Zénith) : le statut ne se lit QUE sur
            # le badge/bouton dédié ; le texte de la fiche dit 'Complet' ou
            # 'sold out' pour des places qui existent encore (Mosimann au
            # Zénith de Strasbourg, Dorothé au Galaxie) -> faux 'Complet'.
            ev["statut_billetterie"] = _statut_fiche(texte)
        if not ev.get("url_billetterie"):
            ev["url_billetterie"] = _liens_billetterie(soup, ev["url_evenement"])
        # Label LN : le titre vient du slug et porte le nom de la tournée
        # ('Bigflo Oli Karma Tour', 'Jeanne Nairi Tour') ; le <h1> de la
        # fiche porte le vrai nom ('BigFlo & Oli', 'Jeanne'). On préfère le
        # h1 quand tous ses mots sont déjà dans le titre : c'est ce qui
        # reconnaissait les doublons avec les sites de salles.
        if ev.get("source") == "Label LN":
            h1_ln = soup.find("h1")
            if h1_ln:
                t_ln = nettoyer_html(h1_ln.get_text(" ", strip=True))
                mots_ln = set(normaliser(t_ln).split()) if t_ln else set()
                if (3 <= len(t_ln) <= 120 and mots_ln
                        and mots_ln <= set(normaliser(ev["titre"]).split())):
                    ev["titre"] = t_ln
                    if ev.get("artistes_brut"):
                        ev["artistes_brut"] = t_ln
        # 'À propos' : nom de la section description des fiches Zénith, qui
        # fuyait en tête de chaque description ('À propos Robert...').
        if ev.get("description"):
            ev["description"] = re.sub(r"^à\s*propos\s*:?\s*", "",
                                       ev["description"], flags=re.IGNORECASE).strip()
            # '(Sous réserve de modifications)' (Z7) et 'Numéro de licence :
            # PLATESV-...' (Mapado) ne sont pas de la description.
            ev["description"] = re.sub(
                r"\s*\(?\s*sous\s+r[ée]serve\s+de\s+modifications\s*\)?\s*$", "",
                ev["description"], flags=re.IGNORECASE).strip()
            ev["description"] = re.sub(
                r"\s*Num[ée]ro de licence\s*:.*$", "",
                ev["description"], flags=re.IGNORECASE).strip()
            # Crédit photo des fiches Eurométropole ('@Marco Borggreve',
            # bouton credits__btn) qui fuyait en fin de description.
            ev["description"] = re.sub(
                r"\s*@\s*[A-Za-zÀ-ÿ'’\- ]{2,40}\s*$", "",
                ev["description"]).strip()
        # Image : dernier recours, une image de contenu au src parlant
        # (Label LN : images/images_spectacles/spectacle1438_detail.jpg).
        if not ev.get("image"):
            img_fiche = soup.find("img", src=re.compile(
                r"detail|spectacle|affiche|visuel|event", re.I))
            if img_fiche and img_fiche.get("src"):
                ev["image"] = urljoin(ev["url_evenement"], img_fiche["src"])
    # Duos 'A & B' : deux artistes distincts (Vitaa & Slimane) ou un seul
    # groupe (Mumford & Sons) ? Wikidata (CC0) tranche : on scinde seulement
    # si l'ensemble n'a aucune entité musicale et que CHAQUE moitié en a une.
    # Blindage : un imprévu Wikidata (champ au format inattendu) ne doit
    # JAMAIS tuer l'enrichissement, donc toute la collecte.
    try:
        separer_duos(evenements)
    except Exception as erreur:
        print(f" [enrichir] séparation des duos en échec ({erreur.__class__.__name__}"
              f" : {erreur}) : on continue sans.")
    # Styles manquants : Wikidata (CC0, utilisable commercialement) en dernier
    # recours, quand ni le listing ni la fiche n'en donnent. Plafonné à 25
    # artistes par run (1 requête/s) pour ne pas allonger la collecte.
    sans_genre = [ev for ev in evenements if not ev.get("genres")]
    if sans_genre:
        print(f"[wikidata] styles manquants : recherche pour "
              f"{min(len(sans_genre), 25)} artiste(s)...")
        for ev in sans_genre[:25]:
            tete, _ = tete_affiche(ev["titre"] or ev["artistes_brut"])
            if not tete:
                continue
            genres = genres_wikidata(tete)
            if genres:
                ev["genres"] = ", ".join(genres)
                if not ev.get("categorie"):
                    ev["categorie"] = detecter_categorie(ev["genres"])
    print("[fiches] compléments terminés.")


def scraper_laiterie(nom: str = "Laiterie") -> list[dict]:
    """Chaque concert est un bloc <a href=".../la-laiterie/evenements/..."> avec
    TOUTE la fiche : affiche, 'Jeudi 21 janvier 2027 19h00', <h4>titre</h4>,
    <h5>+ parties</h5>, '#genres', salle. Pagination en /page/N/."""
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie/prix lus après
    cfg = SOURCES[nom]
    mots = mots_image(cfg)
    page = 1
    while page <= 20:
        url = cfg["url"]
        if page > 1:
            url = url.rstrip("/") + f"/page/{page}/"
        soup = BeautifulSoup(http_get(url), "html.parser")
        cartes = [a for a in soup.find_all("a", href=re.compile(r"/la-laiterie/evenements/"))
                  if a.find("h4")]
        if not cartes:
            break
        nouveaux = 0
        for carte in cartes:
            titre = carte.find("h4").get_text(" ", strip=True)
            if not titre:
                continue
            tete, complement = tete_affiche(titre)
            lignes = [l.strip() for l in carte.get_text("\n").split("\n") if l.strip()]

            # Ligne date+heure COMPLÈTE ('... 2027 19h00') : la ligne courte
            # répétée ('Jeudi 21 janvier') fait perdre les horaires.
            date_heure_brut = next(
                (l for l in lignes
                 if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b", l, re.I)
                 and re.search(r"\d{4}\s+\d{1,2}h\d{2}", l, re.I)), "")
            m = re.search(r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s+(\d{1,2})h(\d{2})"
                          r"(?:\s*[-–]\s*|\s+à\s+)?(?:(\d{1,2})h(\d{2}))?",
                          date_heure_brut, re.IGNORECASE)
            if not m or not (mois := mois_depuis(m.group(2))):
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            heure = f"{int(m.group(4)):02d}:{m.group(5)}"
            # La ligne peut porter un créneau ('20h00 - 23h00') : le 2e
            # horaire est la fin, pas le début.
            heure_fin = (f"{int(m.group(6)):02d}:{m.group(7)}"
                         if m.group(6) else "")

            support_el = carte.find("h5")
            genres = next((l.lstrip("#").strip() for l in lignes if l.startswith("#")), "")
            statut = next(("Complet" if l.upper() == "COMPLET" else "Annulé"
                           for l in lignes
                           if l.upper() == "COMPLET" or "ANNUL" in l.upper()), "")

            artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
            if support_el:
                artistes += [g.strip() for g in
                             re.split(r"\s+\+\s+", re.sub(r"^\+\s*", "", support_el.get_text(" ", strip=True)))
                             if g.strip()]
            artistes = [a for a in artistes if groupe_valide(a)]
            if not artistes:
                continue
            artistes_brut = " + ".join(artistes)

            cle = (date_ev.isoformat(), artistes_brut.lower())
            if cle in vus:
                continue
            vus.add(cle)
            url_ev = urljoin(url, carte.get("href", ""))
            ev = _evenement(
                nom, cfg, titre, artistes_brut, date_ev, heure,
                categorie=detecter_categorie(genres), genres=genres, statut=statut,
                complement=complement, image=_choisir_image(carte, url, mots),
                url_evenement=url_ev, heure_fin=heure_fin)
            evenements.append(ev)
            en_attente.append((ev, url_ev))
            nouveaux += 1
        if nouveaux == 0:
            break
        page += 1
    # Billetterie + prix : lus sur les fiches, récupérées en parallèle
    # ('Acheter un billet' vers seetickets, bloc 'Tarif prévente 24,5 €').
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        a_bil = (fiche.find("a", class_=re.compile("event-btn"))
                 or fiche.find("a", href=re.compile(r"billetterie|seetickets", re.I)))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(url_ev, a_bil["href"])
        ev["prix"] = _prix_fiche(fiche.get_text(" "))
    if not evenements:
        raise RuntimeError(
            "Laiterie : 0 événement parsé. Tester via le workflow 'Tests source'.")
    return evenements


def _festival_lineup(nom: str, cfg: dict, fest: dict) -> list[dict]:
    """Line-up d'un festival hébergé par la salle, lu sur le site du festival
    (ex. Heavy Week-End au Zénith de Nancy, absent de l'agenda Zénith qui
    n'y expose que des PASS de billetterie). UNE LIGNE PAR JOURNÉE (les
    groupes de chaque jour doivent ressortir, pas être noyés dans une seule
    ligne) : titre du festival, date du jour, artistes du jour en
    artistes_brut ET en description, tarif le plus bas de chaque passe dans
    le prix (sur toutes les lignes). Structure reconnue EN PRIORITÉ :
    classes du site du festival
    ('<div class="artist-same-day-date"><div class="artist-same-day-date-text">
    Vendredi 4</div></div>' puis '<h3 class="artist-same-day-name">HELLOWEEN</h3>')
    ; repli générique : libellés de journée en texte ('Jour 1', 'Vendredi 4
    juin') puis artistes en titres. La description de la fiche Zénith
    (fest['fiche'], JSON-LD puis 'À propos'/og:description) est posée sur la
    première ligne seulement."""
    try:
        html = http_get(fest["url"])
    except requests.RequestException:
        return []
    if len(html) < 2000:
        return []
    soup = BeautifulSoup(html, "html.parser")
    jours: dict[str, list[str]] = {}
    noms_classe = soup.select(".artist-same-day-name")
    if noms_classe:
        # --- Structure classée du site du festival (Heavy Week-End) ---
        for h3 in noms_classe:
            artiste = h3.get_text(" ", strip=True)
            if not artiste:
                continue
            date_el = h3.find_previous(class_="artist-same-day-date-text")
            jour = (date_el.get_text(" ", strip=True).lower()
                    if date_el else "line-up")
            jours.setdefault(jour, [])
            if artiste not in jours[jour]:
                jours[jour].append(artiste)
        page_txt0 = re.sub(r"\s+", " ", soup.get_text(" ")).lower()
        m_mois = re.search(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)"
                           r"\s+\d{1,2}\s+([a-zéûôà]+)", page_txt0)
        mois_txt = m_mois.group(2) if m_mois else ""
    else:
        # --- Repli générique : libellés de journée en texte, artistes en titres.
        mois_txt = ""
        jour_courant = ""
        for node in soup.find_all(string=True):
            texte = str(node).strip()
            if not texte:
                continue
            bas = texte.lower()
            m_jour = (re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)"
                               r"\s+(\d{1,2})(?:\s*([a-zéûôà]+))?", bas)
                      or re.match(r"^jour\s*\d+\b\s*(?:[a-zéûôà]+)?", bas))
            if m_jour:
                jour_courant = m_jour.group(0).strip()
                jours.setdefault(jour_courant, [])
                if m_jour.lastindex and m_jour.lastindex >= 3 and m_jour.group(3):
                    mois_txt = m_jour.group(3).rstrip(".")
                continue
            if not jour_courant:
                continue
            parent = node.find_parent(["h1", "h2", "h3", "h4", "h5"])
            if parent is None:
                continue
            if re.search(r"\bpass\b|\bpack\b|playlist|line-?up|tickets?|newsletter"
                         r"|follow|stay tuned|\bapp\b|programme", bas):
                continue
            # Nom d'artiste : court, commence par une lettre ou un chiffre
            # ('HELLOWEEN', 'Blue Medusa', 'Jayler', '2TH'...).
            if len(texte) > 60 or not re.match(r"^[A-ZÀ-Þ0-9«\"'(]", texte):
                continue
            if texte not in jours[jour_courant]:
                jours[jour_courant].append(texte)
    if not jours:
        return []
    # Tarifs : sections 'Pass 3 jours' puis 'Pass 1 jour' (ou l'inverse) ;
    # dans chaque section on garde le montant LE PLUS BAS ('dès ...').
    page_txt = re.sub(r"\s+", " ", soup.get_text(" ")).lower()
    passes: dict[str, float] = {}
    for m in re.finditer(r"pass(?:\s+(?:\d+|un|une|trois|\w+))*\s*jours?", page_txt):
        fin = re.search(r"pass(?:\s+(?:\d+|un|une|trois|\w+))*\s*jours?", page_txt[m.end():])
        borne = m.end() + (fin.start() if fin else len(page_txt))
        montants = [float(t.replace(",", ".")) for t in
                    re.findall(r"(\d+(?:[.,]\d{1,2})?)\s*€", page_txt[m.end():borne])]
        if montants:
            nom_passe = re.sub(r"\s+", " ", m.group(0)).strip()
            passes[nom_passe] = min(passes.get(nom_passe, 9e9), min(montants))
    prix = " ; ".join(f"{k.capitalize()} : dès {v:g} €" for k, v in passes.items())
    # Dates : UNE LIGNE PAR JOURNÉE ('Vendredi 4' -> 4), mois du libellé ou
    # du contexte, année déduite du titre du festival ('... 2027'). Les
    # journées sans numéro reconnu sont regroupées sur la première ligne.
    m_prem = re.search(r"(\d{1,2})", next(iter(jours), ""))
    mois = mois_depuis(mois_txt) if mois_txt else None
    annee_m = re.search(r"(20\d{2})", fest["titre"])
    if not m_prem or not mois or not annee_m:
        return []
    journees: list[tuple[date, str, list[str]]] = []
    for j, artistes in jours.items():
        m_j = re.search(r"(\d{1,2})", j)
        if not m_j:
            continue
        try:
            journees.append(
                (date(int(annee_m.group(1)), mois, int(m_j.group(1))), j, artistes))
        except ValueError:
            continue
    if not journees:
        try:
            journees = [(date(int(annee_m.group(1)), mois, int(m_prem.group(1))),
                         next(iter(jours)),
                         [a for arts in jours.values() for a in arts])]
        except ValueError:
            return []
    journees.sort(key=lambda t: t[0])
    # Description : section 'À propos' de la fiche Zénith du festival
    # (JSON-LD puis og:description), posée sur la première ligne ; chaque
    # journée porte ensuite son propre line-up.
    desc = ""
    if fest.get("fiche"):
        try:
            fiche = BeautifulSoup(http_get(fest["fiche"]), "html.parser")
        except requests.RequestException:
            fiche = None
        if fiche is not None:
            ld = _ld_json(fiche)
            desc = nettoyer_html(str(ld.get("description") or ""))
            if len(desc) < 80:
                meta = (fiche.find("meta", attrs={"property": "og:description"})
                        or fiche.find("meta", attrs={"name": "description"}))
                cand = nettoyer_html(meta.get("content") or "") if meta else ""
                if len(cand) > len(desc):
                    desc = cand
    lignes: list[dict] = []
    for k, (d_ev, libelle, artistes) in enumerate(journees):
        line_up = "Line-up : " + ", ".join(a for a in artistes[:12])
        desc_j = f"{desc}\n{line_up}" if (desc and k == 0) else line_up
        ev = _evenement(nom, cfg, fest["titre"], " + ".join(artistes) or fest["titre"],
                        d_ev, "", categorie="", genres="Rock / Metal",
                        type_ev="Festival", prix=prix, description=desc_j,
                        url_billetterie=fest.get("billetterie", fest["url"]),
                        url_evenement=fest.get("fiche") or fest["url"])
        # Pas de relecture de fiche Zénith pour ces lignes : la billetterie
        # Zénith peut y afficher 'Complet' à tort (le festival vend sur son
        # site).
        ev["_festival"] = True
        lignes.append(ev)
    return lignes


def scraper_zenith(nom: str) -> list[dict]:
    """Réseau Zénith (Strasbourg, Nancy, Galaxie, Arènes de Metz).

    Chaque événement apparaît deux fois (carte puis liste détaillée), fusionnées
    par (date, titre). Layout : badge Annulé? + affiche (lien /evenement/<slug>)
    / type / TITRE / date. Le badge est COLLÉ au lien de sa propre carte : on
    l'attribue via le slug de ce lien, jamais via une fenêtre de texte qui
    empiétait sur les cartes voisines (faux 'Annulé' de Disiz & Harry Potter).
    Statut fiabilisé sur la fiche de chaque événement sans badge : span
    'bl-he__session-status' ('Annulé', 'Reporté'), présent même quand la
    liste n'affiche rien (cas Eric Serra). Horaire complété sur la fiche
    quand le listing n'en donne pas (séances 'bl-he__sessions', puis
    horaire général de la page).
    """
    cfg = SOURCES[nom]
    mots = mots_image(cfg)
    # Les agendas du réseau sont paginés ('/evenements/page/2/') : on suit les
    # pages tant qu'elles révèlent de nouveaux événements (sinon 3 seulemnt).
    htmls, slugs_vus = [], set()
    for page in range(1, 9):
        url_page = cfg["url"] if page == 1 else urljoin(cfg["url"], f"page/{page}/")
        try:
            html_page = http_get(url_page)
        except requests.RequestException:
            break
        if len(html_page) < 2000:
            break
        htmls.append(html_page)
        slugs = set(re.findall(r"/evenement/[^/?#\s]+", html_page))
        if not (slugs - slugs_vus):
            break  # page déjà vue (fin de pagination, boucle du site...)
        slugs_vus |= slugs
    soup = BeautifulSoup("".join(htmls), "html.parser")
    types_ret = {t.lower() for t in cfg.get("types", ["Concert"])}
    TYPES = re.compile(
        r"^(ballet|cin[ée][- ]concert|com[ée]die musicale|concert.*|convention|danse"
        r"|festival|événement|humour|one (?:man|woman) show|salon|spectacle(?: musical)?"
        r"|sport.*|théâtre)$", re.IGNORECASE)
    def _cle_t(t: str) -> str:
        """Clé de comparaison de titres : sans accents, espaces ni
        ponctuation ('Vitaa & Slimane' ~ 'VITAA & SLIMANE', \"Jok'air\" ~
        \"JOK'AIR\")."""
        return re.sub(r"[^a-z0-9]", "", sans_accents(t).lower())

    # slug -> titre de carte : le lien /evenement/<slug>/ porte l'affiche de
    # la carte, le titre suit immédiatement. L'exigence d'une <img> dans le
    # lien est levée : une affiche non chargée faisait disparaître la carte
    # du mapping, et l'événement repartait alors vers la fiche du VOISIN
    # (Vianney au Zénith de Nancy -> lien et billetterie d'U2 ; même cause
    # pour Vitaa & Slimane au Galaxie).
    slug_titre, titre_lien = {}, {}
    for a in soup.find_all("a", href=re.compile(r"/evenement/[^/?#]+/?$")):
        node = a.next_element
        while node is not None and getattr(node, "name", "") not in ("h2", "h3"):
            node = node.next_element
        if node is not None:
            titre = node.get_text(" ", strip=True)
            slug_titre[a["href"].rstrip("/").rsplit("/", 1)[-1]] = titre
            titre_lien.setdefault(_cle_t(titre), urljoin(cfg["url"], a["href"]))
    # Badge 'Annulé'/'Reporté' : dans le lien de la carte (badge avant l'affiche)
    # ou juste à côté (liste détaillée) -> même slug dans les deux cas.
    statuts_carte = {}
    for s in soup.find_all(string=re.compile(r"\b(?:annul[ée]e?s?|report[ée]e?s?)\b", re.I)):
        conteneur = s.parent
        lien = conteneur if getattr(conteneur, "name", "") == "a" else None
        if lien is None and getattr(conteneur, "name", "") in (None, "span", "strong", "em"):
            parent = getattr(conteneur, "parent", None)
            if getattr(parent, "name", "") == "a":
                lien = parent
        if lien is None:
            suivant = s.next_element
            if getattr(suivant, "name", "") == "a" and "/evenement/" in (suivant.get("href") or ""):
                lien = suivant
        if lien is None:
            continue
        mot = "Annulé" if "annul" in str(s).lower() else "Reporté"
        slug = (lien.get("href") or "").rstrip("/").rsplit("/", 1)[-1]
        if slug in slug_titre:
            statuts_carte[_cle_t(slug_titre[slug])] = mot
    titres = [t for t in soup.find_all(["h2", "h3"])
              if 0 < len(t.get_text(" ", strip=True)) <= 120]
    # Titres normalisés des festivals configurés (comparaison sans espaces
    # ni ponctuation : 'HEAVY WEEK-END' ~ 'Heavy Week-End 2027').
    fests_norm = [re.sub(r"[^a-z]", "", f["titre"].lower())
                  for f in cfg.get("festivals", [])]
    collecte = {}
    for i, t_el in enumerate(titres):
        titre = t_el.get_text(" ", strip=True)
        # '🎟️ PASS 1 JOUR - vendredi 4 juin 2027' : produit de billetterie,
        # pas un événement au programme (Heavy Week-End au Zénith de Nancy)
        # -> écarté ; le festival lui-même est ajouté plus bas.
        if re.match(r"^\W*pass\b", titre, re.I):
            continue
        # Cartes d'un festival configuré ('HEAVY WEEK-END'...) : les lignes
        # par journée viennent du site du festival (_festival_lineup) ; la
        # carte de l'agenda Zénith (statut 'Complet' côté billetterie
        # Zénith) serait fusionnée avec et lui collerait un faux 'Complet'.
        tn = re.sub(r"[^a-z]", "", titre.lower())
        if tn and any(f and (f in tn or tn in f) for f in fests_norm):
            continue
        avant, apres = _textes_bornes(
            t_el, titres[i - 1] if i else None,
            titres[i + 1] if i + 1 < len(titres) else None, avant=6, apres=40)
        type_ligne = next((l for l in avant if TYPES.match(l)), "")
        if type_ligne.lower() not in types_ret:
            continue
        date_ev, heure, idx_date, dates = None, "", -1, []
        for j, ligne in enumerate(apres):
            plage = re.match(r"^Du (\d{1,2}) au (\d{1,2})\s+([a-zéûôà.]+)\.?\s+(\d{4})\s*$",
                             ligne, re.IGNORECASE)
            m = None if plage else re.match(
                r"^(?:(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+)?"
                r"(\d{1,2})\s+([a-zéûôà.]+)\s+(\d{4})"
                r"(?:\s*[-–:]\s*(\d{1,2}h\d{2}|\d{2}:\d{2}))?\s*$", ligne, re.IGNORECASE)
            if plage:
                mois = mois_depuis(plage.group(3))
                annee = plage.group(4)
            elif m:
                mois = mois_depuis(m.group(2))
                annee = m.group(3)
            else:
                continue
            if not mois:
                continue
            try:
                date_ev = date(int(annee), mois, int((plage or m).group(1)))
            except ValueError:
                continue
            if plage:
                # Plage 'Du 6 au 7 octobre 2028' : UNE soirée PAR JOUR (Vitaa
                # & Slimane au Galaxie : 2 dates recensées, pas une seule
                # noyée dans le commentaire).
                try:
                    fin = date(int(annee), mois, int(plage.group(2)))
                except ValueError:
                    continue
                if fin >= date_ev:
                    n_jours = min((fin - date_ev).days, 13) + 1
                    dates = [date.fromordinal(date_ev.toordinal() + k)
                             for k in range(n_jours)]
            else:
                dates = [date_ev]
                if m.lastindex and m.lastindex >= 4 and m.group(4):
                    heure = m.group(4).replace("h", ":")
            idx_date = j
            break
        if date_ev is None or not dates:
            continue
        # Statut : attribué au slug de la carte (voir ci-dessus), pas au voisin.
        cle_t = _cle_t(titre)
        statut = statuts_carte.get(cle_t, "")
        complement = next((l for l in apres[idx_date + 1:]
                           if l.lower() not in ("annulé", "reporté", "réserver")
                           and not TYPES.match(l) and len(l) <= 90), "")
        # Précision de salle ('Amphithéâtre de Plein Air' au Zénith de Nancy,
        # 'Salle Erasme' au PMC...) : stockée à part, pas dans le complément.
        salle = ""
        if re.match(r"^(amphith[ée][âa]tre\b|grande salle\b|salle\s+\S|auditorium\b"
                    r"|rotonde\b|foyer\b|espace\s+\S|club\b)", complement, re.I):
            salle, complement = complement, ""
        # L'image vient du voisinage immédiat (affiche de la carte) ; le
        # LIEN, lui, est attribué PAR TITRE (titre -> slug de son affiche),
        # avec repli par contenance pour les variantes ('Heavy Week-End
        # 2027' ~ 'HEAVY WEEK-END', clés d'au moins 5 caractères pour éviter
        # les faux amis). Sans correspondance, on ne garde PAS le lien du
        # voisin trouvé en arrière : mieux vaut pas de lien qu'un lien FAUX
        # (Vianney -> billetterie d'U2, Vitaa & Slimane -> autre fiche).
        image, _lien_voisin = _media_avant(t_el, cfg["url"], mots=mots)
        lien_t = titre_lien.get(cle_t)
        if lien_t is None and len(cle_t) >= 5:
            lien_t = next((u for k, u in titre_lien.items()
                           if len(k) >= 5 and (k in cle_t or cle_t in k)), "")
        lien = lien_t or ""
        for d_ev in dates:
            cle = (d_ev.isoformat(), titre.lower())
            if cle in collecte:
                ev = collecte[cle]
                collecte[cle] = {**ev, **{k: v for k, v in
                                          (("heure", heure), ("statut_billetterie", statut),
                                           ("complement", complement), ("image", image),
                                           ("salle", salle),
                                           ("url_evenement", lien)) if v and not ev[k]}}
                continue
            collecte[cle] = _evenement(
                nom, cfg, titre, titre, d_ev, heure,
                categorie="Flow" if "rap" in type_ligne.lower() else "",
                genres=type_ligne,
                type_ev="Festival" if "festival" in type_ligne.lower() else "",
                statut=statut,
                complement=complement if d_ev == dates[0] else "",
                salle=salle, image=image, url_evenement=lien)
    # Statut fiabilisé : la fiche porte <span class="bl-he__session-status
    # status">Annulé</span>, même quand la liste n'affiche aucun badge.
    # Les fiches sont aussi relues quand l'HORAIRE manque (peu d'horaires
    # remontés du listing alors qu'ils sont sur les fiches).
    # Fiches puis pages billetterie récupérées EN PARALLÈLE.
    a_relire = [ev for ev in collecte.values()
                if not ev.get("_festival") and ev["url_evenement"]
                and (not ev["statut_billetterie"] or not ev["prix"]
                     or not ev["url_billetterie"] or not ev["heure"])]
    fiches = _fiches_parallele([ev["url_evenement"] for ev in a_relire])
    a_tarifer = []
    for ev in a_relire:
        brut = fiches.get(ev["url_evenement"], "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        el = fiche.find(class_=re.compile("session-status"))
        texte = el.get_text(" ", strip=True).lower() if el else ""
        # Mots entiers : 'Information report : les billets...' et
        # "en cas d'annulation" ne sont ni un report ni une annulation
        # (le sous-mot 'report'/'annul' suffisait -> faux Reporté, Zénith
        # de Strasbourg).
        if not ev["statut_billetterie"]:
            # Un statut déjà lu sur le listing ('Complet') n'est pas écrasé :
            # pour ces événements la fiche sert surtout aux prix et au lien
            # de billetterie (un complet a quand même un tarif affiché).
            if re.search(r"\bannul[ée]", texte):
                ev["statut_billetterie"] = "Annulé"
            elif re.search(r"\breport[ée]", texte):
                ev["statut_billetterie"] = "Reporté"
        # Lien billetterie : bouton 'Réserver' de la fiche (modal-booking__cta),
        # différent de la page événement. Repli : uniquement un lien DONT LE
        # TEXTE est un bouton de réservation (sinon on attrapait le premier
        # lien /product/ de la page : produit d'un AUTRE spectacle, blocs
        # 'aussi au programme' ou sélecteur de langue).
        a_bil = fiche.find("a", class_=re.compile("modal-booking__cta"))
        if a_bil is None:
            a_bil = next((a for a in fiche.find_all("a", href=re.compile(r"billetterie\.|/product/", re.I))
                          if re.search(r"r[ée]server|billetterie|acheter|book|tickets?",
                                       a.get_text(" ", strip=True), re.I)), None)
        if a_bil and a_bil.get("href"):
            # Réseau Zénith : la version /en/ est servie hors de France ;
            # la billetterie et son prix 'TARIF NORMAL' sont en français.
            ev["url_billetterie"] = re.sub(r"/en(/|$)", r"/fr\1", a_bil["href"])
            a_tarifer.append((ev, ev["url_billetterie"]))
        # Séances multiples sur la fiche (Les Enfoirés : 7 séances, chacune
        # avec son horaire, dans <ul class="bl-he__sessions">) : le listing
        # ne donne qu'une date -> crée les séances manquantes avec l'horaire
        # lu, et complète l'horaire des dates déjà collectées.
        for li in fiche.select("ul.bl-he__sessions li"):
            m_sess = re.search(r"(\d{1,2})\s+([a-zéûôà]+)\.?\s+(\d{4})",
                               li.get_text(" ", strip=True), re.IGNORECASE)
            mois_sess = mois_depuis(m_sess.group(2)) if m_sess else None
            if not mois_sess:
                continue
            try:
                d_sess = date(int(m_sess.group(3)), mois_sess, int(m_sess.group(1)))
            except ValueError:
                continue
            h_sess = ""
            h_el = li.select_one(".bl-he__session-time")
            if h_el:
                m_h = re.search(r"(\d{1,2})\s*h\s*(\d{2})?",
                                h_el.get_text(" ", strip=True), re.I)
                if m_h:
                    h_sess = f"{int(m_h.group(1)):02d}:{m_h.group(2) or '00'}"
            cle_sess = (d_sess.isoformat(), ev["titre"].lower())
            if cle_sess in collecte:
                if h_sess and not collecte[cle_sess]["heure"]:
                    collecte[cle_sess]["heure"] = h_sess
            else:
                collecte[cle_sess] = {**ev, "date": d_sess.isoformat(), "heure": h_sess}
        # Horaire toujours absent après les séances : texte général de la
        # fiche ('20h30', 'début du concert à 20 h 00' ; 'portes' et
        # 'durée' écartés par _horaires_fiche).
        if not ev["heure"]:
            ev["heure"] = _horaires_fiche(fiche.get_text(" ", strip=True))[0] or ""
    # Prix : le 'TARIF NORMAL' le plus bas de la page billetterie.
    pages_bil = _fiches_parallele([u for _, u in a_tarifer])
    for ev, url_bil in a_tarifer:
        page_bil = pages_bil.get(url_bil, "")
        if not page_bil:
            continue
        tarifs = re.findall(r"tarif\s+normal[^0-9]{0,60}(\d+(?:[.,]\d{1,2})?)\s*€",
                            page_bil, re.IGNORECASE)
        if tarifs:
            # 'à partir de' : le tarif normal le plus bas, d'autres tarifs
            # (carré or, réduit...) existent sur la page.
            ev["prix"] = f"à partir de {min(float(t.replace(',', '.')) for t in tarifs):g} €"
    # Festivals hébergés (config 'festivals' de la source) : line-up et
    # tarifs lus sur le site du festival, UNE LIGNE PAR JOURNÉE, même
    # source.
    for fest in cfg.get("festivals", []):
        try:
            evs_fest = _festival_lineup(nom, cfg, fest)
        except requests.RequestException:
            evs_fest = []
        for ev_fest in evs_fest:
            collecte[(ev_fest["date"], ev_fest["titre"].lower())] = ev_fest
    return list(collecte.values())


@_avec_relais_si_vide
def scraper_grillen(nom: str = "Grillen") -> list[dict]:
    """Site refait : chaque carte est un <a href="/programmation/<slug>"> qui
    PORTE tout : h2 (titre, avec span.orga ' par NEO'), span.cat_item (style),
    div.box_body (résumé), div.box_infos (salle + tarifs 'Early Ticket +
    15,99 € Regular + 17,99 € normal 18,99 €' -> Regular, puis normal, puis
    1er montant) et div.box_date_container ('du 09 janvier au 10 janvier' :
    1re date gardée, année déduite). Le bouton 'Je réserve' (shotgun.live...)
    SUIT la carte : rattaché via find_previous. Une seule requête, pas de
    fiche ; l'heure viendra de l'enrichissement."""
    cfg = SOURCES[nom]
    # Motif : classes propres aux cartes (absentes du menu) : un contenu vidé
    # déclenche bien le secours navigateur/relais. 'cliques' (config) : le
    # bouton 'Voir plus' charge la suite du listing en Ajax sans changer
    # d'URL (sinon la liste s'arrête à la première fenêtre de cartes).
    soup = BeautifulSoup(
        _get_rendu(cfg["url"], r"box_date_container|cat_item",
                   cliques=cfg.get("cliques", "")),
        "html.parser")
    # Billetteries : bouton 'Je réserve' qui suit chaque carte, rattaché à la
    # carte qui le précède (find_previous).
    billetteries = {}
    for a_bil in soup.find_all("a", href=True):
        if re.search(r"je\s*r[ée]serve", a_bil.get_text(" ", strip=True), re.I):
            carte = a_bil.find_previous("a", href=re.compile(r"/programmation/"))
            if carte is not None:
                billetteries[urljoin(cfg["url"], carte["href"])] = \
                    urljoin(cfg["url"], a_bil["href"])
    # Le DOM réel mélange deux formes de cartes : un lien-affiche ('<a
    # href=/programmation/slug><img> 09 décembre * * * 18h30</a>') puis un
    # heading-lien portant titre + organisateur + description + tarif. On
    # fusionne tout ce qui partage le même href ; la structure 'carte unique'
    # (tout dans un seul <a>) reste couverte.
    entrees: dict[str, dict] = {}
    ordre = []
    for a in soup.find_all("a", href=re.compile(r"/programmation/")):
        href = urljoin(cfg["url"], a["href"])
        entree = entrees.get(href)
        if entree is None:
            entree = entrees[href] = {"titre": "", "orga": "", "date": "",
                                      "infos": "", "corps": "", "genre": "", "img": ""}
            ordre.append(href)
        h2 = a.find("h2")
        if h2 is not None:
            entree["titre"] = h2.get_text(" ", strip=True)
            if (orga := h2.find("span", class_="orga")) is not None:
                entree["orga"] = orga.get_text(" ", strip=True)
            if not entree["infos"]:
                # Salle + tarif collés à la fin du heading ('Le GRILLEN 25€
                # en pré-vente') quand il n'y a pas de div.box_infos.
                entree["infos"] = entree["titre"]
        if (infos := a.find("div", class_="box_infos")) is not None \
                and not entree["infos"]:
            entree["infos"] = infos.get_text(" ", strip=True)
        if (corps := a.find("div", class_="box_body")) is not None \
                and not entree["corps"]:
            entree["corps"] = corps.get_text(" ", strip=True)[:1000]
        if (cat_el := a.find("span", class_="cat_item")) is not None \
                and not entree["genre"]:
            entree["genre"] = cat_el.get_text(" ", strip=True)
        # Lien-affiche : il porte la date ('09 décembre * * * 18h30', ou
        # 'du 09 janvier au 10 janvier') et l'image.
        txt = a.get_text(" ", strip=True)
        if not entree["date"] and re.search(r"\d{1,2}(?:er)?\s+[a-zéûôà]+", txt, re.I):
            entree["date"] = txt
            if (img := a.find("img")) is not None:
                entree["img"] = _nettoyer_img(img, cfg["url"])
    evenements = []
    for href in ordre:
        entree = entrees[href]
        titre = entree["titre"]
        # Titre : coupé à l'organisateur (' par NEO') qui précède la
        # description collée dans le même heading.
        if entree["orga"] and f" {entree['orga']}" in titre:
            titre = titre.split(f" {entree['orga']}", 1)[0]
        else:
            titre = re.sub(r"\s+par\s+[^+]*$", "", titre).strip()
        # 'REPORT : ARKONA + SETH + ...' : ancienne date d'un concert
        # reporté (la nouvelle date est déjà suivie par les autres
        # sources) : on écarte la ligne parasite. 'ANNULÉ : ...' : gardé
        # avec le statut, l'information d'annulation n'existe que là.
        if re.match(r"^(?:report[ée]s?|reporte)\b\s*:", titre, re.I):
            continue
        m_statut = re.match(r"^annul[ée]e?\s*:\s*(.+)$", titre, re.I)
        statut = ""
        if m_statut:
            statut, titre = "Annulé", m_statut.group(1).strip()
        tete, complement = tete_affiche(titre)
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
        if not artistes:
            continue
        m = re.search(r"(\d{1,2})(?:er)?\s+([a-zéûôà]+)", entree["date"], re.I)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        jour = int(m.group(1))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        mh = re.search(r"(\d{1,2})\s*h\s*(\d{2})?", entree["date"])
        heure = f"{mh.group(1)}h{mh.group(2) or '00'}" if mh else ""
        m_prix = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*€", entree["infos"])
        description = entree["corps"]
        if not description and entree["orga"] and f" {entree['orga']}" in entree["titre"]:
            description = entree["titre"].split(f" {entree['orga']}", 1)[1].strip(" .,-–—")[:1000]
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            statut=statut,
            categorie=detecter_categorie(entree["genre"]), genres=entree["genre"],
            complement=complement, description=description,
            lieu=lieu_canonique(entree["infos"], cfg), image=entree["img"],
            url_evenement=href, url_billetterie=billetteries.get(href, ""),
            prix=f"{m_prix.group(1)} €" if m_prix else ""))
    return evenements


@_avec_relais_si_vide
def scraper_headbang(nom: str = "Headbang") -> list[dict]:
    """Cartes <a href="/events/..."> : 'mer. 09 décembre 2026' / titre /
    '+ supports' / 'Salle — Ville (68)', répétées trois fois : dédoublonnées
    par URL. Salle variable : lue sur chaque carte."""
    cfg = SOURCES[nom]
    # Motif : classes des cartes (F12), absentes de la coquille de l'appli JS.
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"v-bands"), "html.parser")
    DEPT_FR = {"67": "67 – Bas-Rhin", "68": "68 – Haut-Rhin",
               "57": "57 – Moselle", "54": "54 – Meurthe-et-Moselle"}
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie/prix lus après
    for a_el in soup.find_all("a", href=re.compile(r"/events/", re.IGNORECASE)):
        lignes = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes) < 3:
            continue
        url_ev = urljoin(cfg["url"], a_el.get("href", ""))
        if url_ev in vus:
            continue
        # Jour abrégé ou complet ('mer. 09 décembre 2026' ou 'mercredi ...').
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
                     r"lun|mar|mer|jeu|ven|sam|dim)\.?\s+"
                     r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", lignes[0], re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre, support, lieu_texte = lignes[1], "", ""
        for l in lignes[2:6]:
            if "—" in l and not lieu_texte:
                lieu_texte = l
                break
            if l.startswith("+") and not support:
                support = l
        tete, complement = tete_affiche(titre)
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
        if support:
            artistes += [g.strip() for g in re.split(r"\s+\+\s+", support.lstrip("+ ")) if g.strip()]
        artistes = [a for a in artistes if groupe_valide(a)]
        if not artistes:
            continue
        vus.add(url_ev)
        salle_partie, _, ville_partie = lieu_texte.partition("—")
        ou = lieu_canonique(lieu_texte, cfg)
        if ou["lieu"] == "" and ville_partie:  # salle inconnue : parsing brut
            m_dept = re.search(r"\((\d{2})\)", ville_partie)
            ou = {"lieu": salle_partie.strip(),
                  "ville": re.sub(r"\s*\(\d{2}\)", "", ville_partie).strip() + ", France",
                  "departement": DEPT_FR.get(m_dept.group(1) if m_dept else "", "")}
        ev = _evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, "",
            categorie=detecter_categorie("metal"), genres="Metal",
            complement=complement, lieu=ou,
            image=_img_avant(a_el, cfg["url"]), url_evenement=url_ev)
        evenements.append(ev)
        en_attente.append((ev, url_ev))
    # Billetterie + prix : lus sur les fiches (bouton 'Billetterie',
    # ligne 'Pré-ventes : 25€'), récupérées en parallèle.
    fiches = _fiches_parallele([u for _, u in en_attente], motif=r"(?i)headbang")
    for ev, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        a_bil = (fiche.find("a", class_=re.compile("v-overview__button"))
                 or fiche.find("a", href=re.compile(r"billetterie|seetickets|ticket", re.I)))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(url_ev, a_bil["href"])
        ev["prix"] = _prix_fiche(fiche.get_text(" "))
        # Heure : bloc 'c-date__label' de la fiche ('sam. 27 février 2027
        # — 18:30' ou 'mercredi 17 février 2027 à 19:00') ; le listing
        # n'affiche pas d'horaire.
        if not ev.get("heure"):
            m_h = re.search(r"c-date__label[^>]*>\s*[^<]*?(\d{1,2}):(\d{2})", brut)
            if m_h:
                ev["heure"] = f"{int(m_h.group(1)):02d}:{m_h.group(2)}"
            else:
                ev["heure"] = _heure_fiche(fiche.get_text(" "))
        # Description : les blocs 'v-bands__description' (un par artiste).
        # L'og:description de la fiche est le texte GÉNÉRIQUE de
        # l'association Headbang, identique sur toutes les fiches.
        if not ev.get("description"):
            descs = [d.get_text(" ", strip=True)
                     for d in fiche.find_all(class_="v-bands__description")]
            descs = [d for d in descs if len(d) > 40]
            if descs:
                ev["description"] = "\n".join(descs)[:2000]
    return evenements


@_avec_relais_si_vide
def scraper_maison_bleue(nom: str = "Maison Bleue") -> list[dict]:
    """Carte : <img> liée / genre / <h4>titre lié</h4> / date / 'Réserver'
    (ou 'Annulé', 'Gratuit'). Genres exclus configurés dans SOURCES."""
    cfg = SOURCES[nom]
    mots = mots_image(cfg)
    # Motif : bouton de réservation d'une carte (pas seulement des classes CSS
    # du thème, présentes même sans événement). Le bouton 'En savoir plus' du
    # bas de page charge la suite du listing en Ajax : cliqué par le
    # navigateur (cliques de la config).
    soup = BeautifulSoup(
        _get_rendu(cfg["url"], r"mec-booking-button", cliques=cfg.get("cliques", "")),
        "html.parser")
    exclus = {g.lower() for g in cfg.get("genres_exclus", [])}
    titres = [t for t in soup.find_all(["h3", "h4"])
              if t.get_text(" ", strip=True) and len(t.get_text(" ", strip=True)) <= 140]
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie lue après
    for i, t_el in enumerate(titres):
        titre = t_el.get_text(" ", strip=True)
        avant, apres = _textes_bornes(t_el, titres[i - 1] if i else None,
                                      titres[i + 1] if i + 1 < len(titres) else None,
                                      avant=4, apres=4)
        genre = avant[0] if avant else ""
        if genre and re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)",
                              genre, re.IGNORECASE):
            genre = ""
        if genre.lower() in exclus:
            continue
        date_ev = None
        for ligne in apres:
            # Jour abrégé ou complet ('ven. 11 décembre 2026' ou 'vendredi ...').
            m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
                         r"lun|mar|mer|jeu|ven|sam|dim)\.?\s+"
                         r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
            if m and (mois := mois_depuis(m.group(2))):
                try:
                    date_ev = date(int(m.group(3)), mois, int(m.group(1)))
                except ValueError:
                    date_ev = None
                break
        if date_ev is None:
            continue
        titre_propre = titre
        statut = "Annulé" if any(l.lower() == "annulé" for l in apres) else ""
        m_complet = re.match(r"^[\[(]complet[\])] (.*)$", titre, re.IGNORECASE)
        if m_complet:
            statut, titre_propre = "Complet", m_complet.group(1).strip()
        m_annule = re.match(r"^[\[(]annulé[\])] (.*)$", titre, re.IGNORECASE)
        if m_annule:
            statut, titre_propre = "Annulé", m_annule.group(1).strip()
        cle = (date_ev.isoformat(), titre_propre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        a_titre = t_el.find("a", href=True)
        url_ev = urljoin(cfg["url"], a_titre["href"]) if a_titre else ""
        ev = _evenement(
            nom, cfg, titre_propre, titre_propre, date_ev, "",
            categorie=detecter_categorie(genre), genres=genre, statut=statut,
            image=_img_avant(t_el, cfg["url"], mots=mots),
            url_evenement=url_ev)
        evenements.append(ev)
        en_attente.append((ev, url_ev))
    # Billetterie : bouton 'Réserver' de la fiche (mec-booking-button vers
    # billetterie.lamaisonbleue-stbg.com). Prix : affiché côté billetterie
    # en JS (sonic-select), non lisible en statique.
    fiches = _fiches_parallele([u for _, u in en_attente], motif=r"mec-")
    for ev, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        a_bil = fiche.find("a", class_=re.compile("mec-booking-button"))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(url_ev, a_bil["href"])
        # Heure manquante sur certaines fiches : 'OUVERTURE DES PORTES 18H
        # / CONCERT 19H' (le bloc horaire peut sortir du <main> lu par
        # l'enrichissement, on la prend ici sur la fiche entière).
        if not ev.get("heure"):
            m_h = re.search(r"concert\s*:?\s*(\d{1,2})\s*h\s*(\d{2})?",
                            fiche.get_text(" "), re.IGNORECASE)
            if m_h:
                ev["heure"] = heure_normale(f"{m_h.group(1)}h{m_h.group(2) or '00'}")
    return evenements


def _titre_hv(titre: str) -> str:
    """Nettoie un titre Halle Verrière : retire la mention de pays entre
    parenthèses ('NENA (DE)' → 'NENA') et les 'invités' finaux, puis
    capitalise les titres tout en majuscules ('PLATEAU TRIBUTE METAL' →
    'Plateau Tribute Metal'). Sont épargnés : les mots de 2 lettres max et
    sans voyelle (DJ, MC, NTM), les mots contenant un chiffre ou un '/'
    (AC/DC, U2), et les articles français courants (mis en minuscules sauf
    en début de titre). Un titre déjà en casse mixte n'est jamais retouché."""
    t = re.sub(r"\s*\([A-Z]{2,3}\)\s*", " ", titre).strip()
    t = re.sub(r"[\s,+]*invit[ée]s?\s*$", "", t, flags=re.IGNORECASE).strip(" -–+")
    if not t or t.upper() != t:
        return t
    articles = {"de", "du", "la", "le", "les", "des", "et", "à", "au", "aux",
                "en", "d", "l", "sur"}
    mots = t.split()
    for k, mot in enumerate(mots):
        base = mot.lower().strip(".,'")
        if any(c.isdigit() for c in mot) or "/" in mot or len(mot) <= 2:
            continue  # sigle court, U2, AC/DC : on garde la casse d'origine
        if base in articles and k > 0:
            mots[k] = mot.lower()
        elif not re.search(r"[aeiouyà-ÿ]", mot.lower()):
            continue  # sigle sans voyelle (NTM) : on garde la casse
        else:
            mots[k] = mot.capitalize()
    return " ".join(mots)


@_avec_relais_si_vide
def scraper_halle_verriere(nom: str = "Halle Verrière") -> list[dict]:
    """Cartes ancrées sur les liens 'En savoir plus' : elles ne portent que la
    date ('dim 13 Déc - 14h30 & 16h', ligne qui peut suivre un titre de série).
    Titre (div#nomsoiree / h1.titevt), style (#genreevt), tarifs et lien
    digitick/cutt.ly sont lus sur la FICHE. Séances multiples : 1re séance en
    Heure, les autres en complément. Événement sans fiche lisible : écarté."""
    cfg = SOURCES[nom]
    # Motif : 'savoir plus' est présent dans le GET direct (les cartes y sont
    # toutes listées) ; l'ancien motif (classes de fiche) déclenchait le rendu
    # navigateur, qui ne révélait que la fin de saison (4 cartes).
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"savoir plus|genreevt"), "html.parser")
    liens = [a for a in soup.find_all("a", href=re.compile(r"/evenement/", re.IGNORECASE))
             if "en savoir plus" in a.get_text(" ", strip=True).lower()]
    evenements, vus = [], set()
    en_attente = []  # (date, séances, url de fiche)
    for a_el in liens:
        _, apres_brut = _textes_bornes(a_el, None, None, avant=0, apres=8)
        apres = [l for l in apres_brut if l.lower() != "en savoir plus"]
        # Ligne date : 'dim 13 Déc - 14h30 & 16h'. Deux pièges du site réel :
        # l'horaire passe parfois à la ligne suivante ('sam 18 Sep' puis
        # '- 19h'), et les minutes sont optionnelles ('19h', '18h30').
        m, i_date = None, -1
        for k, l in enumerate(apres[:5]):
            mm = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\s+(\d{1,2})\s+([a-zéûôà]+)"
                          r"(?:\s*-\s*(\d{1,2}h(?:\d{2})?(?:\s*&\s*\d{1,2}h(?:\d{2})?)?))?",
                          l, re.IGNORECASE)
            if mm and mois_depuis(mm.group(2)):
                m, i_date = mm, k
                break
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        horaires = m.group(3) or ""
        if not horaires and i_date + 1 < len(apres):
            ms = re.match(r"^-\s*(\d{1,2}h(?:\d{2})?(?:\s*&\s*\d{1,2}h(?:\d{2})?)?)",
                          apres[i_date + 1], re.IGNORECASE)
            if ms:
                horaires = ms.group(1)
        if not horaires:
            continue
        jour = int(m.group(1))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        seances = [heure_normale(s) for s in re.split(r"\s*&\s*", horaires)]
        # Titre de secours lu sur la carte (la fiche est parfois injoignable) :
        # 1re ligne après la date ('NOËLS DE MOSELLE', 'TOM FRAGER INVITÉS').
        # On saute la ligne d'horaire ('- 14h30 & 16h') quand la date est
        # coupée en deux lignes : ce n'est pas un titre.
        titre_carte = _titre_hv(next(
            (l.strip() for l in apres[i_date + 1:i_date + 5]
             if len(l.strip()) > 2 and not re.match(r"^-\s*\d{1,2}h", l)),
            ""))
        url_ev = urljoin(cfg["url"], a_el.get("href", ""))
        cle = (url_ev, date_ev.isoformat(), seances[0])
        if cle in vus:
            continue
        vus.add(cle)
        en_attente.append((date_ev, seances, url_ev, titre_carte))
    # Titre/style/prix lus sur les fiches (rendues via navigateur/relais si le
    # GET direct est vide) : motif = classes propres à la fiche. Piège : la
    # liste de compréhension doit prendre le 3e élément du tuple (l'URL), pas
    # le 4e (le titre de secours, qu'on ne doit JAMAIS passer à _fiches_...).
    fiches = _fiches_parallele([u for _, _, u, _ in en_attente],
                               motif=r"titevt|genreevt|digitick")
    # Le domaine passe par le navigateur (rendu séquentiel partagé par toutes
    # les sources) : certaines fiches peuvent rester vides (départ de la file
    # trop long) -> un 2e essai les récupère.
    vides = [u for _, _, u, _ in en_attente if not fiches.get(u)]
    if vides:
        print(f" [hv] {len(vides)} fiche(s) vides, nouvel essai...")
        fiches.update(_fiches_parallele(vides, motif=r"titevt|genreevt|digitick"))
    for date_ev, seances, url_ev, titre_carte in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            # Fiche toujours injoignable : on garde la carte avec son titre
            # de secours (sans genre/prix/billetterie) plutôt que d'écarter.
            if not titre_carte:
                continue
            evenements.append(_evenement(
                nom, cfg, titre_carte, titre_carte, date_ev, seances[0],
                categorie="Concert", genres="Musique",
                complement=f"Également à {' et '.join(seances[1:])}"
                           if len(seances) > 1 else "",
                url_evenement=url_ev))
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        # Titre et artistes : spans .titarthome du h1 (le 1er est le titre,
        # les suivants sont les premières parties) ; 'invités' n'est pas un
        # artiste. h2.nomartiste donne les groupes, en secours/complément.
        spans = [_titre_hv(s.get_text(" ", strip=True))
                 for s in fiche.select("h1 .titarthome")]
        spans = [s for s in spans if s
                 and not re.fullmatch(r"invit[ée]s?", s, re.IGNORECASE)]
        # Le site duplique le span de l'artiste : dédup en gardant l'ordre
        # ('Nena + Nena' -> 'Nena', '¿Who's The Cuban? + Atelier Salsa'
        # reste avec sa 1re partie).
        spans = list(dict.fromkeys(spans))
        groupes = [_titre_hv(s.get_text(" ", strip=True))
                   for s in fiche.select("h2.nomartiste span")]
        titre_el = (fiche.find(id="nomsoiree")
                    or fiche.find("h1", class_=re.compile("titevt"))
                    or fiche.find("h1"))
        titre = spans[0] if spans else ""
        if not titre and groupes:
            titre = groupes[0]
        if not titre:
            # Fiche illisible : on garde au moins le titre de la carte.
            titre = _titre_hv(titre_el.get_text(" ", strip=True)) if titre_el is not None else ""
        if not titre:
            titre = titre_carte
        if not titre:
            continue
        # artistes_brut doit être une CHAÎNE (elle repasse dans des regex
        # dans _evenement) : on joint les spans, jamais la liste brute.
        artistes = (" + ".join(spans) if spans
                    else (groupes[0] if groupes else titre))
        genre_el = fiche.find(id="genreevt")
        genre = genre_el.get_text(" ", strip=True) if genre_el is not None else ""
        complement = f"Également à {' et '.join(seances[1:])}" if len(seances) > 1 else ""
        url_bil = ""
        a_bil = fiche.find("a", href=re.compile(r"digitick\.com|cutt\.ly", re.IGNORECASE))
        if a_bil and a_bil.get("href"):
            url_bil = urljoin(url_ev, a_bil["href"])
        evenements.append(_evenement(
            nom, cfg, titre, artistes, date_ev, seances[0],
            categorie=detecter_categorie(genre), genres=genre or "Musique",
            complement=complement, prix=_prix_fiche(fiche.get_text(" ")),
            image=_img_avant(titre_el, url_ev), url_evenement=url_ev,
            url_billetterie=url_bil))
    return evenements


@_avec_relais_si_vide
def scraper_eden(nom: str = "Eden Sausheim") -> list[dict]:
    """Eden Sausheim (nouveau site) : page d'accueil, une carte par affiche.
    L'image porte le titre dans son attribut alt et est suivie de la date
    ('sam. 12 déc. 2026'), de l'horaire ('20h') et du lien vers la page
    détail. La carte est découpée en petits éléments (jour / n° / mois /
    année, badge 'ANNULÉ') : on lit une FENÊTRE glissante de texte après
    l'image plutôt qu'un nœud isolé, et un badge 'annul' avant/après la date
    donne le statut."""
    cfg = SOURCES[nom]
    # 'or ""' : BeautifulSoup(None) plante avec un message vague ('NoneType
    # has no len()'), on veut rester sur une page vide sans traceback.
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"20\d\d") or "", "html.parser")
    evenements, vus = [], set()
    for img in soup.find_all("img"):
        titre = (img.get("alt") or "").strip()
        # alt = titre de l'événement ; on écarte les images d'interface.
        if not titre or len(titre) > 80 or titre.lower() in ("eden", "accueil", "logo", "menu"):
            continue
        # Fenêtre glissante de texte APRÈS l'image : le site découpe la carte
        # en petits éléments ('sam.' / '12' / 'déc.' / '2026', badge 'ANNULÉ',
        # heure '20h'...), un nœud isolé ne suffit plus à matcher la date.
        vue, node, essais = [], img.next_element, 0
        while node is not None and essais < 14:
            essais += 1
            if isinstance(node, NavigableString):
                morceau = re.sub(r"[\s_]+", " ", str(node)).strip()
            elif getattr(node, "name", None) == "img":
                node = node.next_element
                continue
            else:
                morceau = re.sub(r"[\s_]+", " ", node.get_text(" ", strip=True)).strip()
            if morceau:
                vue.append(morceau)
            node = node.next_element
        texte_vue = " ".join(vue)
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+"
                      r"([a-zéûôà]+)\.?\s*(\d{4})?", texte_vue, re.IGNORECASE)
        date_ev = None
        if m and (mois := mois_depuis(m.group(2))):
            jour = int(m.group(1))
            try:
                date_ev = date(int(m.group(3)) if m.group(3)
                               else annee_par_defaut(jour, mois), mois, jour)
            except ValueError:
                date_ev = None
        if date_ev is None:
            continue
        # Heure affichée sur la carte ('20h', '19h30', '17h'), juste après la
        # date dans la fenêtre ; badge 'ANNULÉ' avant ou après la date.
        heure = ""
        m_h = re.search(r"\b(\d{1,2})\s*h\s*(\d{2})?\b", texte_vue[m.end():])
        if m_h:
            heure = f"{int(m_h.group(1)):02d}:{m_h.group(2) or '00'}"
        avant = []
        prec = img.previous_element
        while prec is not None and len(avant) < 3:
            avant.append(str(prec) if isinstance(prec, NavigableString)
                         else prec.get_text(" ", strip=True))
            prec = prec.previous_element
        statut = "Annulé" if re.search(r"annul", texte_vue[:m.start()] + " " + " ".join(avant),
                                       re.IGNORECASE) else ""
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        a_lien = img.find_parent("a")
        if not (a_lien and a_lien.get("href")):
            # Carte sans <a> autour de l'image : on remonte jusqu'à 3 niveaux
            # et on prend le premier lien du conteneur (la fiche est souvent
            # liée depuis la carte, pas depuis l'affiche). Sans lien, la
            # fiche n'est jamais lue : ni description, ni prix, ni billetterie.
            conteneur = img
            for _ in range(3):
                conteneur = conteneur.parent
                if conteneur is None:
                    break
                a_lien = conteneur.find("a", href=True)
                if a_lien:
                    break
        url_ev = urljoin(cfg["url"], a_lien["href"]) if a_lien and a_lien.get("href") else ""
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, heure,
            statut=statut,
            image=_nettoyer_img(img, cfg["url"]), url_evenement=url_ev))
    # return indispensable : sans lui la fonction renvoie None, le relais
    # réessaie pour rien et len(None) fait planter la collecte.
    return evenements


def _ld_json(soup) -> dict:
    """Premier bloc JSON-LD exploitable d'une page, sous forme de dict. Les
    sites React/Next (Mapado...) l'embarquent côté serveur : fiable quelle
    que soit la langue du rendu. {} si absent ou illisible. Formes gérées :
    dict simple, liste de dicts, dict avec '@graph' (on y cherche l'Event)."""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        if isinstance(data, list):
            data = next((d for d in data if isinstance(d, dict)), {})
        if isinstance(data, dict) and isinstance(data.get("@graph"), list):
            data = next((d for d in data["@graph"] if isinstance(d, dict)
                         and "Event" in str(d.get("@type", ""))), {})
        if isinstance(data, dict) and data.get("@type"):
            return data
    return {}


@_avec_relais_si_vide
def scraper_tanzmatten(nom: str = "Tanzmatten") -> list[dict]:
    """Billetterie Mapado (tanzmatten-billetterie.mapado.com) : une carte par
    événement, <a href="/event/..."> portant <h3>titre</h3>. Les classes
    'sc-...' du site sont des hash CSS-in-JS instables : on se guide sur la
    structure (ancre, h3, img) et les classes stables 'mpd-*'. Date et heure
    VRAIES lues dans le JSON-LD de la fiche (startDate ISO) : le listing est
    rendu en français OU en anglais selon le serveur ('Mer. 17 févr. 2027 à
    20:30' / 'Wed, Feb 17, 2027 at 8:30 PM'), la date de carte n'est qu'un
    secours. Sur la fiche aussi : tarifs (blocs 'mpd-card', prix = TARIF
    NORMAL le moins cher), premières parties (<p><strong>OUTED</strong></p>)
    et statut 'Complet' quand TOUS les tarifs affichent 'Il ne reste plus de
    billet à ce tarif'. La catégorie n'est pas affichée sur le listing :
    elle est déduite du @type JSON-LD (theater, dance, comedy... écartés) ;
    'Concert' n'est PAS une catégorie : sans style identifié, la case reste
    vide."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"/event/\d+"), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (titre, artiste, 1re partie, date carte, heure carte, image, lien)
    for a_el in soup.find_all("a", href=re.compile(r"/(?:en/)?event/\d")):
        h3 = a_el.find(["h3", "h2", "h4"])
        if h3 is None:
            continue
        titre = h3.get_text(" ", strip=True)
        texte = a_el.get_text("\n", strip=True)
        # Date de CARTE en secours seulement ('Mer. 17 févr. 2027 à 20:30') :
        # en anglais ('Wed, Feb 17, 2027') elle ne matche pas, sans gravité :
        # la fiche (JSON-LD) fournit alors la date.
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+"
                      r"([a-zéûôà.]+)\.?\s+(\d{4})(?:\s+à\s+(\d{1,2}[:h]\d{2}))?",
                      texte, re.IGNORECASE)
        date_carte = heure_carte = None
        if m and (mois := mois_depuis(m.group(2))):
            try:
                date_carte = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                date_carte = None
            heure_carte = m.group(4) or ""
        # Première partie parfois annoncée sur la carte :
        # 'YSÉ (+ OUTED en 1ère partie)'.
        mp = re.search(r"\(\+\s*(.+?)\s+en\s+1[èe]re\s+partie\)",
                       titre, re.IGNORECASE)
        premiere = mp.group(1).strip() if mp else ""
        titre = re.sub(r"\s*\(\+.*$", "", titre).strip()
        # Artiste/groupe principal : partie du titre avant le tiret ou la
        # parenthèse ('NIGHT FEVER - A Tribute to the Bee Gees' ->
        # 'NIGHT FEVER'). Le titre complet est conservé comme titre.
        artiste = re.split(r"\s+-\s+|\s+\(", titre)[0].strip() or titre
        # Les relais rendent parfois la version /en/ : on force le français.
        lien = urljoin(cfg["url"], re.sub(r"^/en/", "/", a_el.get("href", "")))
        if not lien or lien in vus:
            continue
        vus.add(lien)
        image = ""
        if (img := a_el.find("img")) is not None:
            image = _nettoyer_img(img, cfg["url"])
        en_attente.append((titre, artiste, premiere, date_carte, heure_carte,
                           image, lien))
    # Fiches en parallèle : JSON-LD (date, @type), tarifs, 1re partie, Complet.
    fiches = _fiches_parallele([c[-1] for c in en_attente], motif=r"mpd-|ld\+json")
    for titre, artiste, premiere, date_carte, heure_carte, image, lien in en_attente:
        brut = fiches.get(lien, "")
        type_ld, prix, statut = "", "", ""
        date_ev, heure = date_carte, heure_carte
        if brut:
            fiche = BeautifulSoup(brut, "html.parser")
            ld = _ld_json(fiche)
            type_ld = str(ld.get("@type") or "")
            # Date/heure officielles : 'startDate' ISO ('2027-02-17T20:30'),
            # indépendant de la langue du rendu.
            m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?",
                              str(ld.get("startDate") or ""))
            if m_iso:
                try:
                    date_ev = date(int(m_iso.group(1)), int(m_iso.group(2)),
                                   int(m_iso.group(3)))
                    if m_iso.group(4):
                        heure = f"{m_iso.group(4)}:{m_iso.group(5)}"
                except ValueError:
                    pass
            # Tarifs : blocs 'mpd-card' contenant 'TARIF' ; prix = tarif
            # NORMAL le moins cher, sinon le tarif le moins cher affiché
            # ('TARIF ADULTE' 7 € de 'Poil de la Bête' était ignoré -> prix
            # vide) ; 'Complet' si TOUS affichent la mention 'Il ne reste
            # plus de billet à ce tarif' (liste d'attente).
            prix_val, prix_normal, complets, nb_tarifs = None, None, 0, 0
            for b in fiche.find_all("div", class_="mpd-card"):
                tb = b.get_text(" ", strip=True)
                if "TARIF" not in tb.upper():
                    continue
                nb_tarifs += 1
                if "plus de billet" in tb.lower():
                    complets += 1
                    continue
                mp2 = re.search(r"(\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)\s*€", tb)
                if not mp2:
                    continue
                v = float(mp2.group(1).replace("\u00a0", "").replace(" ", "")
                          .replace(",", "."))
                if "NORMAL" in tb.upper():
                    prix_normal = v if prix_normal is None else min(prix_normal, v)
                else:
                    prix_val = v if prix_val is None else min(prix_val, v)
            prix_val = prix_normal if prix_normal is not None else prix_val
            prix = f"{prix_val:g} €" if prix_val is not None else ""
            statut = "Complet" if nb_tarifs and complets == nb_tarifs else ""
            # Première partie annoncée sur la fiche par un <p> réduit à un
            # <strong> tout en majuscules ('OUTED') ; la baseline de la fiche
            # ('Une pop douce...') n'est pas en majuscules : écartée.
            if not premiere:
                for p_el in fiche.find_all("p"):
                    st = p_el.find("strong")
                    if st is None:
                        continue
                    txt = st.get_text(" ", strip=True)
                    if (txt and txt.upper() == txt and 2 < len(txt) <= 40
                            and txt.lower() not in titre.lower()):
                        premiere = txt
                        break
            if type_ld and re.search(r"theater|dance|comedy|exhibition|visualarts"
                                     r"|conference|movie", type_ld, re.IGNORECASE):
                continue  # TheaterEvent, DanceEvent... : pas un concert
        if date_ev is None:
            continue  # ni fiche lisible ni carte datée : on ne peut rien dire
        categorie = detecter_categorie(titre)
        if brut and not type_ld and not categorie:
            continue  # fiche lisible, aucun signal musical : pas un concert
        complement = f"Avec {premiere} en première partie" if premiere else ""
        artistes = f"{artiste} + {premiere}" if premiere else artiste
        evenements.append(_evenement(
            nom, cfg, titre, artistes, date_ev, heure, categorie=categorie,
            complement=complement, image=image, url_evenement=lien,
            statut=statut, prix=prix))
    return evenements


def _categorie_retenue(categorie: str, retenues: set[str]) -> bool:
    """Correspondance souple : 'Festi' comme 'Festival', 'Concerts' comme 'Concert'."""
    c = normaliser(categorie)
    return bool(c) and any(c == r or c.startswith(r) or r.startswith(c) for r in retenues)


def scraper_molodoi(nom: str = "Molodoï") -> list[dict]:
    """Carte : '04' / 'décembre' / '18:00' / catégorie / <h2>titre lié</h2> /
    résumé. Date et heure exactes dans l'URL du détail ('.../2026-12-04-18-00.html')."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    retenues = {normaliser(c) for c in cfg.get("categories", ["Concert", "Festival"])}
    titres = [t for t in soup.find_all("h2")
              if t.get_text(" ", strip=True) and len(t.get_text(" ", strip=True)) <= 140]
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie/prix lus après
    for i, t_el in enumerate(titres):
        titre = t_el.get_text(" ", strip=True)
        a = t_el.find("a", href=True)
        url_ev = urljoin(cfg["url"], a["href"]) if a else ""
        avant, apres = _textes_bornes(t_el, titres[i - 1] if i else None,
                                      titres[i + 1] if i + 1 < len(titres) else None,
                                      avant=5, apres=3)
        categorie = avant[0] if avant else ""
        if not _categorie_retenue(categorie, retenues):
            continue
        m_url = re.search(r"/(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})\.html", url_ev)
        if m_url:
            try:
                date_ev = date(int(m_url.group(1)), int(m_url.group(2)), int(m_url.group(3)))
            except ValueError:
                continue
            heure = f"{m_url.group(4)}:{m_url.group(5)}"
        else:
            idx_mois = next((i2 for i2, l in enumerate(avant) if mois_depuis(l)), None)
            if idx_mois is None or idx_mois + 1 >= len(avant):
                continue
            mois = mois_depuis(avant[idx_mois])
            try:
                jour = int(avant[idx_mois + 1])
            except ValueError:
                continue
            try:
                date_ev = date(annee_par_defaut(jour, mois), mois, jour)
            except ValueError:
                continue
            heure = next((l for l in avant[:idx_mois] if re.match(r"^\d{1,2}:\d{2}$", l)), "")
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        # Plateau : la 1re ligne sous le titre liste les groupes/DJ du soir
        # ('Loup garou géant + Mini jeux + Hubert Lamentin + Karaoké
        # Rakakao'). Le titre de carte est souvent le nom de la SOIRÉE
        # ('Paye ton Noël - Soirée d'anniversaire // Pelpass'), pas de
        # l'artiste : c'est le plateau qui nourrit les groupes.
        plateau = next((l for l in apres
                        if len(l) <= 250 and "http" not in l.lower()
                        and not re.match(r"^\d", l)
                        and l.lower() not in titre.lower()
                        and (" + " in l or "," not in l)), "")
        ev = _evenement(nom, cfg, titre, plateau or titre, date_ev, heure,
                        categorie=detecter_categorie(f"{categorie} {' '.join(apres)}"),
                        genres=categorie, url_evenement=url_ev,
                        description=" ".join(apres))
        if "fest" in categorie.lower():
            ev["type"] = "Festival"
        evenements.append(ev)
        en_attente.append((ev, url_ev))
    # Billetterie/prix : fiche événement (ancres type fnac/seetickets/
    # billetterie, tarifs 'Prévente : 8 €'), fiches récupérées en parallèle.
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        a_bil = fiche.find("a", href=re.compile(
            r"billetterie|billet|fnac|seetickets|shotgun|ticket", re.I))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(url_ev, a_bil["href"])
        ev["prix"] = _prix_fiche(fiche.get_text(" "))
    return evenements


def scraper_django(nom: str = "Espace Django") -> list[dict]:
    """Chaque carte est un lien <a href="/evenement/..."> : 'ven. 29 Jan. 2027 —
    20:30' (majuscules gérées) / type ('Concert'...) / titre. L'année a
    DISPARU des dates du listing (refonte) : déduite ('décembre' passé de
    peu -> année en cours, l'événement sera filtré comme déjà passé ;
    'janvier' -> année suivante). Ciné-concerts jeunes publics et
    rendez-vous non musicaux ignorés."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]

    def titre_de_carte(lignes_carte):
        """Première ligne après le type, hors type répété et mentions jeunes publics."""
        for l in lignes_carte[2:5]:
            if l.lower() != lignes_carte[1].lower() \
                    and not re.match(r"^(jeune public|à partir de)", l, re.IGNORECASE):
                return l
        return ""

    def parties_de_carte(lignes_carte, titre):
        """Lignes qui suivent le titre dans la carte : les premières parties
        ('La Chica' puis 'Niloha' -> 'La Chica + Niloha')."""
        parties, titre_vu = [], False
        for l in lignes_carte:
            if not titre_vu:
                titre_vu = l == titre
                continue
            if re.match(r"^(lun|mar|mer|jeu|ven|sam|dim)", l, re.I):
                break  # carte suivante
            if 0 < len(l) <= 60 and groupe_valide(l) \
                    and sans_accents(l).lower() != sans_accents(titre).lower() \
                    and not re.match(r"^(jeune public|à partir de)", l, re.I):
                parties.append(l)
            elif parties:
                break
        return parties

    cartes = {}  # (date, titre) -> (lien, image)
    for a_el in soup.find_all("a", href=re.compile(r"/evenement/", re.IGNORECASE)):
        lignes_carte = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes_carte) < 3:
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\.?"
                     r"(?:\s+(\d{4}))?", lignes_carte[0], re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        try:
            d = date(int(m.group(3) or 0) or annee_par_defaut(int(m.group(1)), mois),
                     mois, int(m.group(1)))
        except ValueError:
            continue
        img = a_el.find("img")
        titre_carte = titre_de_carte(lignes_carte)
        cartes[(d.isoformat(), normaliser(titre_carte))] = (
            urljoin(cfg["url"], a_el["href"]),
            _nettoyer_img(img, cfg["url"]) if img is not None else "",
            parties_de_carte(lignes_carte, titre_carte))
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        if "," in ligne:  # dates multiples ('LUN. 11, MAR. 12 & MER. 13') : ignorées
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\.?"
                     r"(?:\s+(\d{4}))?\s+—\s+(\d{1,2}h\d{2}|\d{2}:\d{2})\s*$", ligne, re.IGNORECASE)
        if not m or i + 2 >= len(lignes) or not (mois := mois_depuis(m.group(2))):
            continue
        type_ligne = lignes[i + 1]
        if "concert" not in type_ligne.lower() or "ciné" in type_ligne.lower():
            continue
        titre = titre_de_carte(lignes[i:i + 5])
        if not titre or len(titre) > 140:
            continue
        try:
            date_ev = date(int(m.group(3) or 0) or annee_par_defaut(int(m.group(1)), mois),
                           mois, int(m.group(1)))
        except ValueError:
            continue
        heure = m.group(4).replace("h", ":") if ":" in m.group(4) \
            else re.sub(r"^(\d{1,2})h(\d{2})$", r"\1:\2", m.group(4))
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        lien, image, parties = cartes.get((date_ev.isoformat(), normaliser(titre)), ("", "", []))
        evenements.append(_evenement(nom, cfg, titre, " + ".join([titre] + parties),
                                     date_ev, heure, genres=type_ligne, image=image,
                                     url_evenement=lien))
    return evenements


def scraper_noumatrouff(nom: str = "Noumatrouff") -> list[dict]:
    """Agenda en JavaScript : on passe par le sitemap.xml (pages événement).
    Chaque page statique donne : date dans <title> ('TITRE | 22 Mai 2027, Le
    Noumatrouff', majuscules gérées), affiche en og:image, artistes dans le
    <h1> (ou le titre), horaires parfois dans la description. Heure retenue,
    par priorité : créneau 'GROUPE : 20h20 - 20h50' -> 'débute à 19h30' ->
    'Ouverture des portes : 20h' + 30 min (règle affichée par le site).
    Titres de FESTIVALS_TITRES (festivals, un seul L) : type Festival et préfixe retiré des artistes.
    Catégorie 'Atelier/Formation' écartée."""
    cfg = SOURCES[nom]
    texte = http_get(cfg["url"])  # XML lu par regex : pas de warning, pas de lxml
    urls_ev = [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", texte)
               if re.search(r"/agenda/\d+", u)]
    evenements = []
    # Toutes les pages du sitemap sont récupérées en parallèle (I/O pur) ;
    # le sitemap liste aussi des événements passés, écartés à la lecture.
    for url_ev, brut in _fiches_parallele(urls_ev, max_workers=8).items():
        if not brut:
            continue
        page = BeautifulSoup(brut, "html.parser")
        for balise in page(["script", "style"]):
            balise.decompose()  # le JS embarqué polluerait textes et horaires
        titre_balise = page.title.get_text() if page.title else ""
        m = re.search(r"^(.*?)\s*\|\s*(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})",
                      titre_balise, re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(3))):
            continue
        try:
            date_ev = date(int(m.group(4)), mois, int(m.group(2)))
        except ValueError:
            continue
        if date_ev < date.today():
            continue  # événement passé encore listé dans le sitemap
        texte_page = page.get_text("\n")
        if re.search(r"atelier\s*/\s*formation", texte_page, re.IGNORECASE):
            continue
        titre = (page.h1.get_text(" ", strip=True) if page.h1 else m.group(1)).strip()
        if not titre:
            continue
        statut = "Annulé" if re.search(r"annul", texte_page, re.IGNORECASE) else ""
        heure = ""
        # Priorité 1 : créneau 'GROUPE : 20h20 - 20h50', premier de la soirée ;
        # 'Fermeture des portes' exclu explicitement.
        m_creneau = re.search(
            r"^(?![^\n]*fermeture)[^:\n]{2,60}:\s*(\d{1,2})h(\d{2})",
            texte_page, re.MULTILINE | re.IGNORECASE)
        m_debut = re.search(r"d[ée]but\w*\s+à\s+(\d{1,2})\s*h\s*(\d{2})?",
                            texte_page, re.IGNORECASE)
        m_portes = re.search(r"ouverture\s+des\s+portes\s*:?\s*(\d{1,2})\s*h\s*(\d{2})?",
                             texte_page, re.IGNORECASE)
        if m_creneau:
            heure = f"{int(m_creneau.group(1)):02d}:{m_creneau.group(2)}"
        elif m_debut:
            heure = f"{int(m_debut.group(1)):02d}:{m_debut.group(2) or '00'}"
        elif m_portes:
            # le site affiche : 'concerts débutent 30 minutes plus tard'
            h, mn = int(m_portes.group(1)), int(m_portes.group(2) or 0) + 30
            heure = f"{(h + mn // 60) % 24:02d}:{mn % 60:02d}"
        tags = " ".join(re.findall(r"#([\w-]{2,})", texte_page))
        meta = page.find("meta", attrs={"property": "og:image"})
        titre_artistes = titre
        for f in FESTIVALS_TITRES:
            if titre.lower().startswith(f):
                # 'XPRESSION DUB #4 BRAIN DAMAGE...' -> 'BRAIN DAMAGE...'
                titre_artistes = titre[len(f):].lstrip(" #:0123456789")
                break
        artistes = [g for g in (g.strip() for g in re.split(r"\s+\+\s+", titre_artistes) if g.strip())
                    if groupe_valide(g)]
        if not artistes:
            continue
        # Description : texte de la fiche, panneau cookies et titre en moins.
        brut = texte_page.split("Panneau de gestion des cookies")[0]
        lignes_desc = [l.strip() for l in brut.split("\n") if l.strip() and l.strip() != titre]
        description = " ".join(lignes_desc)[:1500]
        if len(description) < 40:
            description = ""  # trop court : c'est du navigation, pas une description
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            categorie=detecter_categorie(tags), genres=tags, statut=statut,
            image=meta["content"] if meta and meta.get("content") else "",
            url_evenement=url_ev, url_billetterie=url_ev,
            description=description))
    return evenements


def scraper_dominicains(nom: str = "Dominicains") -> list[dict]:
    """Carte : tag / <h2>titre</h2> / <h3>sous-titre</h3> / ligne de date.

    La liste est paginée en JavaScript : ?page=2, ?page=3... (au-delà de la
    dernière page le site répond 500 : fin de liste). Plages 'du ... au ...'
    (expositions, marchés) écartées ; seuls les tags reconnus comme genres
    donnent une catégorie. Style lu de préférence dans <div class="genre off">
    ('JAZZ IMPRESSIONNISTE') de la même carte."""
    cfg = SOURCES[nom]
    # Le site refuse parfois les IP de serveur (timeout TCP) : la page 1 passe
    # par _get_rendu, qui relance via le navigateur local ou un relais public.
    # Le motif n'existe pas dans une page vidée, jamais de faux positif.
    pages = []
    for numero in range(1, 30):
        url = cfg["url"] if numero == 1 else f"{cfg['url']}?page={numero}"
        try:
            page_html = (_get_rendu(url, r"spectacle|concert|agenda") if numero == 1
                         else http_get(url, essais=1))
        except requests.RequestException:
            break  # 500 = plus de pages
        if not page_html or len(page_html) < 500:
            break
        pages.append(BeautifulSoup(page_html, "html.parser"))
        time.sleep(0.2)
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie lue après
    for index_page, page in enumerate(pages):
        lignes = [l.strip() for l in page.get_text("\n").split("\n") if l.strip()]
        liens = {}
        for h2 in page.find_all("h2"):
            a = h2.find("a", href=True)
            if a:
                liens[normaliser(h2.get_text(" ", strip=True))] = urljoin(cfg["url"], a["href"])
        # Style : <div class="genre off">JAZZ IMPRESSIONNISTE</div> de la même
        # carte (<div class="item spectacle">), plus fiable que la position.
        genres_carte = {}
        for h2 in page.find_all("h2"):
            carte = h2.find_parent(class_=re.compile(r"\bitem\b"))
            g_el = carte.find(class_=re.compile(r"\bgenre\b")) if carte else None
            if g_el:
                genres_carte[normaliser(h2.get_text(" ", strip=True))] = g_el.get_text(" ", strip=True)
        for i, ligne in enumerate(lignes):
            m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+"
                         r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
            if not m or i < (3 if index_page == 0 else 0) or not (mois := mois_depuis(m.group(2))):
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            sous_titre, titre = lignes[i - 1], lignes[i - 2]
            if not titre or len(titre) > 120:
                continue
            tag = genres_carte.get(normaliser(titre), "")
            if not tag:  # sinon ancienne heuristique positionnelle
                tag = lignes[i - 3]
                if tag and (len(tag) > 40 or re.search(r"\d", tag) or mois_depuis(tag)):
                    tag = ""  # le tag doit être court, sans chiffre ni mois isolé
            cle = (date_ev.isoformat(), titre.lower())
            if cle in vus:
                continue
            vus.add(cle)
            url_ev = liens.get(normaliser(titre), "")
            ev = _evenement(
                nom, cfg, titre, titre, date_ev, "",
                categorie=detecter_categorie(tag), genres=tag,
                complement=sous_titre, url_evenement=url_ev)
            evenements.append(ev)
            en_attente.append((ev, url_ev))
    # Billetterie : bouton 'JE VEUX MA PLACE !' de la fiche (vers
    # hub-dha.shop.secutix.com). Pas de tarif affiché sur la fiche.
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        a_bil = fiche.find(
            "a", string=re.compile(r"JE VEUX MA PLACE", re.IGNORECASE))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(url_ev, a_bil["href"])
    return evenements


# ---------- sources avec API JSON (pas de HTML à décoder) ----------

def _get_json(url: str):
    """GET d'une API JSON, mêmes relances que http_get."""
    return json.loads(http_get(url))


def _premiere_date(motif: str, texte: str):
    """Première date d'un texte dont le mois est connu -> (jour, mois)."""
    for m in re.finditer(motif, texte, re.IGNORECASE):
        mois = mois_depuis(m.group(2))
        if mois:
            return int(m.group(1)), mois
    return None, None


def scraper_pointdeau(nom: str = "Point d'Eau") -> list[dict]:
    """API du plugin 'The Events Calendar' : dates ISO, catégories, affiche et
    billetterie incluses. On garde les événements dont une catégorie contient
    'Musique' (équivalent du filtre du site)."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://lepointdeau.com/wp-json/tribe/events/v1/events")
    evenements, page = [], 1
    en_attente = []  # (événement, url de fiche) : horaires/billetterie/prix après
    while page <= 10:
        data = _get_json(f"{base}?per_page=100&page={page}")
        for ev in data.get("events", []):
            cats = [c.get("name", "") for c in (ev.get("categories") or [])]
            if not any("musique" in sans_accents(c).lower() for c in cats):
                continue
            details = ev.get("start_date_details") or {}
            try:
                jour, mois, an = int(details["day"]), int(details["month"]), int(details["year"])
            except (KeyError, TypeError, ValueError):
                continue
            titre = (ev.get("title") or "").strip()
            statut = ""
            m = re.match(r"^[\[(]\s*annul[ée]e?\s*[\])]\s*(.+)$", titre, re.IGNORECASE)
            if m:
                statut, titre = "Annulé", m.group(1).strip()
            tete, complement = tete_affiche(titre)
            heure = ""
            if details.get("hour") is not None:
                heure = f"{int(details['hour']):02d}h{int(details.get('minutes') or 0):02d}"
            # Page détail : lue après coup en parallèle (horaires si absents
            # de l'API, lien billetterie 'billetterie.lepointdeau.com/...', prix).
            url_ev = ev.get("website") or ev.get("url") or ""
            image = (ev.get("image") or {}).get("url") or ""
            genres = ", ".join(c for c in cats if c and c != "Musique")
            even = _evenement(
                nom, cfg, tete, "", date(an, mois, jour), heure,
                categorie=detecter_categorie(genres), genres=genres, statut=statut,
                complement=complement, image=image, url_evenement=url_ev)
            evenements.append(even)
            en_attente.append((even, url_ev))
        if page >= int(data.get("total_pages") or 1):
            break
        page += 1
    fiches = _fiches_parallele([u for _, u in en_attente])
    for even, url_ev in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            continue
        fiche_pe = BeautifulSoup(brut, "html.parser")
        # Artistes : absents de l'API, ils sont dans le titre (h1) de la
        # fiche ('André Manoukian'). Sans cela, les groupes restent vides.
        if not even.get("artistes_brut"):
            h1_pe = fiche_pe.find("h1")
            if h1_pe:
                titre_f = nettoyer_html(h1_pe.get_text(" ", strip=True))
                if titre_f:
                    even["artistes_brut"] = titre_f
        if even["heure"] in ("", "00:00"):
            page_pe = fiche_pe.get_text("\n", strip=True)
            # 'DATE / HEURE : Dimanche 6 décembre 2026 dès 14h' : ligne
            # dédiée d'abord, minutes optionnelles ('dès 14h' -> 14:00).
            ligne_h = next((l for l in page_pe.split("\n")
                            if re.search(r"date\s*/\s*heure", l, re.IGNORECASE)), "")
            m_h = (re.search(r"(\d{1,2})\s*h\s*(\d{2})?", ligne_h, re.IGNORECASE)
                   or re.search(r"(\d{1,2})\s*h\s*(\d{2})?", page_pe))
            if m_h:
                even["heure"] = heure_normale(f"{m_h.group(1)}h{m_h.group(2) or '00'}")
        a_bil = fiche_pe.find("a", href=re.compile(r"billetterie\.lepointdeau\.com/agenda", re.I))
        if a_bil and a_bil.get("href"):
            even["url_billetterie"] = a_bil["href"]
        even["prix"] = _prix_fiche(fiche_pe.get_text(" "))
    return evenements


def scraper_zone51(nom: str = "Zone51") -> list[dict]:
    """Zone51 (association, Sélestat) : agenda rendu en JavaScript. La liste
    vient de l'API REST (type 'evenement') ; la page de chaque événement porte
    une ou plusieurs dates ('Vendredi 18 décembre :', 'Samedi 19 décembre
    2026 :') avec, dessous, les groupes et leur style sous la forme
    'RAKOON (electro dub)' -> une ligne par date. Ateliers et archives sans
    date future écartés."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://www.zone51.net/wp-json/wp/v2/evenement")
    data = _get_json(f"{base}?per_page=100")
    evenements, vus = [], set()
    # Pages des posts récupérées en parallèle (I/O pur).
    posts = [(nettoyer_html(((ev.get("title") or {}).get("rendered") or "")),
              ev.get("link") or "")
             for ev in (data if isinstance(data, list) else [])]
    # Anciennes éditions ('ROCK YOUR BRAIN FEST 2025', 'PORTES OUVERTES 2024')
    # : inutile de lire leurs pages, leur date sans année roulerait sur
    # l'année à venir.
    posts = [(t, l) for t, l in posts if t and l and "atelier" not in t.lower()
             and all(int(a) >= date.today().year
                     for a in re.findall(r"20\d\d", t))]
    pages_brutes = _fiches_parallele([l for _, l in posts], max_workers=6)
    for titre, lien in posts:
        brut = pages_brutes.get(lien, "")
        if not brut:
            continue
        page = BeautifulSoup(brut, "html.parser")
        texte = page.get_text("\n", strip=True)
        og = page.find("meta", attrs={"property": "og:image"})
        image = og["content"] if og and str(og.get("content", "")).startswith("http") else ""
        lignes = [l.strip() for l in texte.split("\n") if l.strip()]
        # Sections par date : de chaque ligne-date à la suivante.
        idx_dates = [k for k, l in enumerate(lignes)
                     if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b", l, re.IGNORECASE)
                     and re.search(r"\d{1,2}(?:er)?\s+[a-zéûôàî]+", l, re.IGNORECASE)]
        sections = []
        for n, k in enumerate(idx_dates):
            m = re.search(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+"
                          r"([a-zéûôàî]+)(?:\s+(\d{4}))?", lignes[k], re.IGNORECASE)
            if not m or not (mois := mois_depuis(m.group(3))):
                continue
            try:
                an = int(m.group(4)) if m.group(4) else annee_par_defaut(int(m.group(2)), mois)
                date_ev = date(an, mois, int(m.group(2)))
            except ValueError:
                continue
            fin = idx_dates[n + 1] if n + 1 < len(idx_dates) else len(lignes)
            sections.append((date_ev, lignes[k:fin]))
        if not sections:
            # Page sans section datée lisible : 1re date complète du texte.
            m = re.search(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+"
                          r"([a-zéûôàî]+)\s+(\d{4})", texte, re.IGNORECASE)
            if m and (mois := mois_depuis(m.group(3))):
                try:
                    sections = [(date(int(m.group(4)), mois, int(m.group(2))), lignes)]
                except ValueError:
                    sections = []
        for date_ev, bloc_lignes in sections:
            if date_ev < date.today():
                continue  # la REST renvoie aussi les archives ('SACEM', 2012...)
            # Année dans le titre ('FEST 2025', '... 2024') différente de la
            # date lue (sans année, roulée sur l'année à venir) : ancienne
            # édition, on écarte.
            if any(int(a) != date_ev.year for a in re.findall(r"20\d\d", titre)):
                continue
            artistes, styles, heure = [], [], ""
            for l in bloc_lignes:
                ma = re.match(r"^(.{2,60}?)\s*\(([^()]{3,40})\)\s*$", l)
                if ma and groupe_valide(ma.group(1).strip()):
                    artistes.append(ma.group(1).strip())   # 'RAKOON (electro dub)'
                    styles.append(ma.group(2).strip())
                elif not heure:
                    mh = re.search(r"\b(\d{1,2})\s*h\s*(\d{2})?\b", l)
                    if mh:
                        heure = f"{mh.group(1)}h{mh.group(2) or '00'}"
            cle = (date_ev.isoformat(), titre.lower())
            if cle in vus:
                continue
            vus.add(cle)
            # Prix : premier tarif du texte ('Prévente vendredi : 30 €...').
            # Pas de lien billetterie sur la page (souvent annoncé via posts).
            evenements.append(_evenement(
                nom, cfg, titre, " + ".join(artistes), date_ev, heure,
                genres=", ".join(dict.fromkeys(styles)), image=image,
                lieu=lieu_canonique(texte[:3000], cfg), url_evenement=lien,
                prix=_prix_fiche(texte)))
    return evenements


def scraper_marche_off(nom: str = "Marché Off") -> list[dict]:
    """Marché Off (Strasbourg) : posts de la catégorie 'Concerts' (id en
    config), date dans le titre ('23/12 – Justine chante Noël...').
    L'API posts ne change pas d'une année sur l'autre, contrairement à l'URL."""
    cfg = SOURCES[nom]
    api = cfg.get("api", "https://www.marcheoffstrasbourg.fr/wp-json/wp/v2/posts")
    data = _get_json(f"{api}?categories={cfg.get('categorie_wp', 222)}&per_page=100&_embed")
    evenements = []
    for ev in (data if isinstance(data, list) else []):
        # Entités décodées AVANT la lecture de la date : le titre de l'API
        # contient '&#8211;' et non '–' (cause de 0 événement détecté).
        brut = nettoyer_html(((ev.get("title") or {}).get("rendered") or ""))
        m = re.match(r"(\d{1,2})/(\d{1,2})\s*[–—-]\s*(.+)$", brut)
        if not m:
            continue
        jour, mois, titre = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        tete, complement = tete_affiche(titre)
        image = ""
        for media in ((ev.get("_embedded") or {}).get("wp:featuredmedia") or []):
            image = (media or {}).get("source_url") or ""
            if image:
                break
        evenements.append(_evenement(
            nom, cfg, tete, "", date(annee_par_defaut(jour, mois), mois, jour), "",
            complement=complement, image=image, url_evenement=ev.get("link") or "",
            description=re.sub(r"\s+", " ", nettoyer_html(
                re.sub(r"<[^>]+>", " ", ((ev.get("content") or {}).get("rendered") or "")))
            ).strip()[:1500]))
    return evenements


# ---------- sources HTML classiques (nouvelles) ----------

# Catégories du filtre theatre.colmar.fr (dump du site) : servent à
# reconnaître les lignes de catégories dans les cartes ET à écarter les
# cartes sans catégorie musicale (théâtre, humour... : non collectées).
CATEGORIES_COLMAR = {
    "alsacien", "ballet", "blues", "chanson", "cirque", "cirque musique",
    "classique", "clown", "comedie", "concert", "conference", "conte",
    "danse", "escape game", "film documentaire", "fusion danse marionnette",
    "gwoka", "hip hop", "humour", "improvisation rock", "jazz",
    "jeune public", "langue des signes", "lyrique", "magie", "marionnettes",
    "mentalisme", "mime", "musique", "musique live", "objet", "opera",
    "partenariat", "petite enfance", "poesie",
    "programmation du theatre municipal ou de la salle europe", "scolaire",
    "scolaire salle de spectacles europe", "scolaire theatre municipal",
    "soiree festive", "spectacle en accueil", "spectacle visuel", "theatre",
    "theatre musical", "tout public", "video", "world",
}
# Catégories considérées comme de la musique : les cartes qui n'en ont
# aucune sont écartées (non collectées, elles n'étaient que des
# 'Autre spectacle' à trier à la main).
MUSIQUE_COLMAR = {"blues", "chanson", "cirque musique", "classique",
                  "concert", "gwoka", "hip hop", "improvisation rock",
                  "jazz", "lyrique", "musique", "musique live", "opera",
                  "soiree festive", "theatre musical", "world"}


@_avec_relais_si_vide
def scraper_colmar(nom: str = "Salle Europe Colmar") -> list[dict]:
    """Théâtre Municipal + Salle Europe de Colmar (site Drupal, pagination
    '?page=N', 8 pages). La structure HTML change trop souvent : on lit le
    TEXTE rendu, une carte = un bloc entre deux DATES ancrées dans le DOM
    ('13' + 'décembre', ou '13décembre' collés). L'ancrage par boutons
    'Je réserve' a cassé quand la refonte a regroupé ces liens hors carte
    (0 événement silencieux). Par carte :
        13 / décembre / 14h00 / LES SONGES D'ANGELE / [Abonnement ...]
        Jeune public / Musique / Salle de spectacles Europe / GRATUIT
    Jour, mois, heure, titre, catégories (CATEGORIES_COLMAR), salle, tarif,
    affiche (<img> de la carte), lien 'Je réserve' du segment ; les fiches
    du MÊME domaine sont relues en parallèle pour la description et
    l'horaire manquants.
    Séances scolaires écartées ; cartes SANS catégorie musicale écartées
    aussi (théâtre, humour... : les 'Autre spectacle' ne devaient pas
    remonter du tout)."""
    cfg = SOURCES[nom]
    base = cfg["url"]
    domaine = re.sub(r"^https?://([^/]+).*", r"\1", base)
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche même domaine) : description après
    ancres_total = 0
    for page in range(8):
        url_page = base if page == 0 else f"{base}?page={page}"
        soup = BeautifulSoup(_get_rendu(url_page, r"Je r[ée]serve"), "html.parser")
        # ANCRAGE SUR LES DATES (invariant) : chaque carte porte un couple
        # jour + mois ('13' + 'décembre' sur deux noeuds texte, ou
        # '13décembre' collés). La carte = tout ce qui suit l'ancre jusqu'à
        # l'ancre suivante. L'ancienne segmentation par boutons 'Je réserve'
        # dépendait de la position DOM de ces liens (regroupés hors carte
        # par la refonte du site) : plus aucune date n'était trouvée et
        # TOUTES les cartes étaient rejetées (0 événement, silencieux).
        noeuds = [n for n in soup.descendants
                  if not isinstance(n, (Comment, Doctype))]
        ancres = []
        for k, n in enumerate(noeuds):
            if not isinstance(n, NavigableString):
                continue
            t = str(n).strip()
            if not t:
                continue
            # Jour '13' suivi du mois au noeud texte suivant, ou '13décembre'
            # collé dans un seul noeud.
            m_j = re.fullmatch(r"(\d{1,2})(?:er)?", t)
            if m_j:
                t_suiv = next((str(x).strip() for x in noeuds[k + 1:]
                               if isinstance(x, NavigableString)
                               and str(x).strip()), "")
                mo = mois_depuis(t_suiv)
                if mo:
                    ancres.append((k, int(m_j.group(1)), mo))
                    continue
            m_c = re.fullmatch(r"(\d{1,2})(?:er)?\s*([a-zéûôà]+)",
                               t, re.IGNORECASE)
            if m_c and (mo := mois_depuis(m_c.group(2))):
                ancres.append((k, int(m_c.group(1)), mo))
        ancres_total += len(ancres)
        for i, (k, jour, mois) in enumerate(ancres):
            fin_seg = ancres[i + 1][0] if i + 1 < len(ancres) else len(noeuds)
            lignes, image, lien = [], "", ""
            for el in noeuds[k + 1:fin_seg]:
                if isinstance(el, NavigableString):
                    t = str(el).strip()
                    if t:
                        lignes.append(t)
                elif getattr(el, "name", "") == "a" and not lien and el.get("href") \
                        and re.search(r"r[ée]serv", el.get_text(" ", strip=True), re.I):
                    lien = urljoin(url_page, el["href"])
                elif getattr(el, "name", "") == "img" and not image:
                    src = (el.get("src") or el.get("data-src")
                           or el.get("data-lazy-src") or "")
                    if (src and "logo" not in src.lower() and ".svg" not in src
                            and "/themes/" not in src and "data:image" not in src):
                        image = urljoin(url_page, src)
            if len(lignes) < 2:
                continue  # pas une carte (menu, navigation...)
            # Heure cherchée dans les premières lignes (la ligne 'décembre'
            # qui suit un jour non collé n'est pas une heure) ; sans heure,
            # la carte est quand même tentée.
            heure, idx = "", 0
            for k2 in range(min(4, len(lignes))):
                mh = re.fullmatch(r"(\d{1,2})\s*h\s*(\d{2})?", lignes[k2], re.I)
                if mh:
                    heure = f"{int(mh.group(1)):02d}:{mh.group(2) or '00'}"
                    idx = k2 + 1
                    break
            titre, genres, salle, prix = "", [], "", ""
            for l in lignes[idx:]:
                n = normaliser(l)
                if not n or n in ("je reserve", "reserver"):
                    continue
                if n in CATEGORIES_COLMAR:
                    genres.append(l)
                elif n.startswith("abonnement"):
                    continue
                elif n in ("salle de spectacles europe", "theatre municipal",
                           "theatre municipal de colmar"):
                    salle = l
                elif re.fullmatch(r"gratuit", n) or re.search(r"\d\s*€", l):
                    prix = l
                elif not titre and not mois_depuis(l):
                    # Le garde mois_depuis écarte un 'décembre' orphelin
                    # (fausse ancre dans le menu 'By date').
                    titre = l
            if not titre:
                continue
            if any("scolaire" in normaliser(g) for g in genres):
                continue  # séances scolaires : pas un événement public
            # Cartes sans catégorie musicale (théâtre, humour, danse...) :
            # hors périmètre, on ne les collecte PAS du tout.
            if genres and not any(normaliser(g) in MUSIQUE_COLMAR for g in genres):
                continue
            cle = (jour, mois, heure, normaliser(titre))
            if cle in vus:
                continue
            vus.add(cle)
            salle_d = {"lieu": salle or cfg["lieu"], "ville": cfg["ville"],
                       "departement": cfg.get("dept", "")}
            ev = _evenement(
                nom, cfg, titre, titre,
                date(annee_par_defaut(jour, mois), mois, jour), heure,
                categorie=detecter_categorie(" ".join(genres)),
                genres=", ".join(genres), prix=prix, lieu=salle_d,
                image=image,
                statut="Annulé" if re.search(r"\bannul", " ".join(lignes), re.I) else "")
            # Lien événement : la page de réservation du site fait fiche.
            ev["url_billetterie"] = lien
            evenements.append(ev)
            if (lien
                    and re.sub(r"^https?://([^/]+).*", r"\1", lien) == domaine):
                en_attente.append((ev, lien))
        if not ancres:
            break  # dernière page atteinte
    if ancres_total and not evenements:
        print(f" [colmar] {ancres_total} carte(s) datée(s) vues mais aucune "
              "retenue (filtres catégories ?) : tester via le workflow "
              "'Tests source'")
    # Fiches du même domaine (pages événement du site) : description,
    # horaire et affiche complémentaires (JSON-LD puis og:*).
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, href in en_attente:
        brut = fiches.get(href, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        if not ev.get("description"):
            ld = _ld_json(fiche)
            d = nettoyer_html(str(ld.get("description") or ""))
            if len(d) < 80:
                meta = (fiche.find("meta", attrs={"property": "og:description"})
                        or fiche.find("meta", attrs={"name": "description"}))
                d = nettoyer_html(meta.get("content") or "") if meta else ""
            if len(d) >= 80:
                ev["description"] = d
        if not ev.get("image"):
            im = fiche.find("meta", attrs={"property": "og:image"})
            if im and (im.get("content") or "").startswith(("http://", "https://")):
                ev["image"] = im["content"]
        if not ev.get("heure"):
            h_c, f_c = _horaires_fiche(fiche.get_text(" ", strip=True))
            if h_c:
                ev["heure"] = h_c
                if f_c:
                    ev["heure_fin"] = f_c
    return evenements
def scraper_illiade(nom: str = "Illiade") -> list[dict]:
    """L'Illiade (Illkirch) : page 'Musique' du calendrier. Pas de lien vers
    une page détail (les seuls liens sont les filtres de catégories) : les
    cartes se lisent autour du titre — sous-titre (artiste), 'vendredi 11
    décembre', '20 h 30', durée, description. Style lu dans <p class="professeur">
    ('Folk Blues'), non renseigné pour tous les concerts."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    titres = [t for t in soup.find_all(["h2", "h3"])
              if 0 < len(t.get_text(" ", strip=True)) <= 120]
    evenements, vus = [], set()
    for i, t_el in enumerate(titres):
        titre_txt = t_el.get_text(" ", strip=True)
        cle = normaliser(titre_txt)
        if not cle or cle in vus:
            continue
        vus.add(cle)
        _, apres = _textes_bornes(
            t_el, titres[i - 1] if i else None,
            titres[i + 1] if i + 1 < len(titres) else None, avant=2, apres=10)
        bloc = " ".join(apres)
        jour, mois = _premiere_date(
            r"(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+([a-zéûôàî]+)", bloc)
        if not mois:
            continue
        mh = re.search(r"(\d{1,2})\s*h\s*(\d{2})", bloc)
        # Première partie : ligne entre le titre et la date ('Djiben Sextet').
        artistes = titre_txt
        for l in apres:
            if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)", l, re.I):
                break
            if 0 < len(l) <= 60 and l.lower() != titre_txt.lower():
                artistes = f"{titre_txt} + {l}"
                break
        tete, complement = tete_affiche(titre_txt)
        # Style : <p class="professeur"> de la même carte (<article>).
        genre = url_bil = prix = ""
        statut = "Annulé" if re.search(r"annul", bloc, re.I) else ""
        article = t_el.find_parent("article")
        if article:
            p_prof = article.find("p", class_="professeur")
            if p_prof:
                genre = p_prof.get_text(" ", strip=True)
            # Billetterie : bouton de la carte (billetterie.illiade.com), page
            # distincte de la page d'info.
            a_bil = article.find("a", href=re.compile(r"billetterie\.illiade\.com"))
            if a_bil and a_bil.get("href"):
                url_bil = a_bil["href"]
            # Prix : ligne 'Tarif plein' du tableau de la carte.
            for tr in article.find_all("tr"):
                cellules = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if len(cellules) == 2 and "tarif plein" in cellules[0].lower():
                    prix = cellules[1]
            # Badge 'Bientôt complet' (sonic-badge) : rendu en JS, donc parfois
            # absent du HTML statique ; on le prend s'il est là.
            if ("bientôt complet" in bloc.lower()
                    or (article.find(class_=re.compile("sonic-badge"))
                        and "bientôt complet" in article.get_text(" ", strip=True).lower())):
                statut = "Bientôt complet"
        image, _ = _media_avant(t_el, cfg["url"])
        # Description : les longs paragraphes de la carte (date, heure, durée
        # et nom d'artiste exclus par la longueur).
        description = " ".join(l for l in apres if len(l) > 80)[:1500]
        evenements.append(_evenement(
            nom, cfg, tete, artistes, date(annee_par_defaut(jour, mois), mois, jour),
            f"{mh.group(1)}h{mh.group(2)}" if mh else "",
            categorie=detecter_categorie(genre), genres=genre,
            statut=statut,
            complement=complement, image=image, description=description,
            url_billetterie=url_bil, prix=prix))
    return evenements


def scraper_z7(nom: str = "Z7 Pratteln") -> list[dict]:
    """Z7 Konzertfabrik (Pratteln, CH) : calendrier en bas de la page d'accueil,
    une ancre /fr/event/... par événement, date 'sam 5. Déc' juste avant.
    Rendu navigateur en secours : le site renvoie parfois une coquille en
    direct (0 événement au run du 12/12/2026 alors que la page existe)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(
        _get_rendu(cfg["url"], motif=r"/fr/event/"), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : image/prix lus après
    for a in soup.find_all("a", href=re.compile(r"/fr/event/[^/?#]+/?$")):
        h = a.find(["h1", "h2", "h3", "h4"])
        titre_txt = (h or a).get_text(" ", strip=True)
        # Bouton 'Voir l'événement' ou lien sans titre : on ne CONSOMME pas
        # l'URL (elle est partagée avec la carte-titre qui suit) ; l'ancien
        # code l'ajoutait à 'vus' trop tôt et la carte-titre était sautée.
        if not titre_txt or titre_txt.lower().startswith("voir l"):
            continue
        href = urljoin(cfg["url"], a["href"])
        if href in vus:
            continue
        vus.add(href)
        # Date DANS LE BLOC de la carte : textes précédant l'ancre, arrêtés
        # à l'ancre /fr/event/ de la carte précédente. L'ancienne fenêtre
        # d'éléments (avant=8) débordait ou s'arrêtait trop tôt selon les
        # cartes : des événements étaient sautés (aucune date trouvée) et
        # d'autres héritaient de la date de la carte précédente (LaFee
        # '12. Jan' lue 19 décembre, 'Strange Kind Of Women' lue 3 juin).
        # 1re date du bloc = début de la carte ('ven 1. Oct – dim 3. Oct').
        morceaux: list[str] = []
        for el in a.previous_elements:
            if isinstance(el, Tag) and el.name == "a" \
                    and re.search(r"/fr/event/", el.get("href", "")):
                break  # ancre d'une autre carte : le bloc est complet
            if isinstance(el, NavigableString):
                morceaux.append(str(el))
        bloc = " ".join(reversed(morceaux))
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\s*(\d{1,2})\.\s*([a-zéûàôî]+)",
                      bloc, re.I)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        jour = int(m.group(1))
        # Titre + premières parties : 'Death Angel' + 'Vio-Lence · Xonor'
        # -> 'Death Angel + Vio-Lence + Xonor'.
        reste = a.get_text(" ", strip=True)
        if reste.lower().startswith(titre_txt.lower()):
            reste = reste[len(titre_txt):].strip(" ·•+")
        parties = [p.strip() for p in re.split(r"\s*[·•]\s*|\s*\+\s*", reste) if p.strip()]
        image = _img_avant(a, cfg["url"])
        tete, complement = tete_affiche(titre_txt)
        ev = _evenement(
            nom, cfg, tete, " + ".join([titre_txt] + parties),
            date(annee_par_defaut(jour, mois), mois, jour), "",
            complement=complement, image=image, url_evenement=href)
        evenements.append(ev)
        en_attente.append((ev, href))
    # Fiches en parallèle : visuel du groupe si absent de la carte, et prix
    # affiché sur la fiche en CHF ('CHF 39.50').
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, href in en_attente:
        brut = fiches.get(href, "")
        if not brut:
            continue
        m_og = (re.search(r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)', brut)
                or re.search(r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image', brut))
        if not ev["image"] and m_og:
            ev["image"] = m_og.group(1)
        m_chf = re.search(r"CHF\s*(\d+(?:[.,]\d{1,2})?)", brut)
        if m_chf:
            ev["prix"] = f"{m_chf.group(1)} CHF"
        else:
            # Tarif en euros des fiches ('52,97 €' dans un bdi WooCommerce).
            ev["prix"] = _prix_fiche(brut.replace("&nbsp;", " "))
    return evenements


def scraper_pmc(nom: str = "PMC Strasbourg") -> list[dict]:
    """Strasbourg Events (PMC + Parc Expo, site Drupal) : cartes 'Du JJ/MM/AA
    au JJ/MM/AA ### TITRE ...'. Le calendrier est PAGINÉ ('?page=N', 10
    cartes par page) : on suit les pages tant qu'elles révèlent de nouvelles
    fiches (Hubert-Félix Thiéfaine n'apparaissait que page 4, d'où son
    absence). Quelques productions tournent hors les murs : le lieu
    canonique reste le PMC."""
    cfg = SOURCES[nom]
    htmls, vus_url = [], set()
    for page in range(12):
        url_page = cfg["url"] if page == 0 else f"{cfg['url']}?page={page}"
        try:
            html_page = http_get(url_page)
        except requests.RequestException:
            break
        if len(html_page) < 2000:
            break
        htmls.append(html_page)
        slugs = set(re.findall(r"/fr/spectacles-concerts/[^/?#\"]+", html_page))
        if not (slugs - vus_url):
            break  # page déjà vue : fin de pagination
        vus_url |= slugs
    soup = BeautifulSoup("".join(htmls), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : billetterie lue après
    for a in soup.find_all("a", href=re.compile(r"/fr/spectacles-concerts/[^/?#]+$")):
        href = urljoin(cfg["url"], a["href"])
        if href in vus:
            continue
        vus.add(href)
        texte = a.get_text(" ", strip=True)
        md = re.search(r"Du\s+(\d{1,2})/(\d{1,2})/(\d{2,4})", texte)
        if not md:
            continue
        jour, mois, an = int(md.group(1)), int(md.group(2)), int(md.group(3))
        if an < 100:
            an += 2000
        h = a.find(["h2", "h3", "h4"])
        titre_txt = h.get_text(" ", strip=True) if h else re.sub(
            r"^Du\s+\d{1,2}/\d{1,2}/\d{2,4}\s+au\s+\d{1,2}/\d{1,2}/\d{2,4}\s*", "", texte)
        # 'HUBERT FELIX THIEFAINE - Des adieux.../' : l'artiste joue SON
        # concert, dont la tournée s'appelle 'Des adieux...'. Le découpage
        # Artiste / tournée est désormais fait par tete_affiche GÉNÉRALISÉE
        # (normalize) pour toutes les sources : plus de regex locale.
        # Le '/' final est un artefact du site.
        titre_txt = titre_txt.strip().rstrip("/")
        tete, complement = tete_affiche(titre_txt)
        statut = "Annulé" if re.search(r"annul", texte, re.I) else ""
        # 'Du 05/02/27 au 06/02/27' (Thiéfaine, 2 soirs) : UNE date PAR JOUR.
        dates_ev = [date(an, mois, jour)]
        md2 = re.search(r"au\s+(\d{1,2})/(\d{1,2})/(\d{2,4})", texte)
        if md2:
            j2, m2, a2 = int(md2.group(1)), int(md2.group(2)), int(md2.group(3))
            if a2 < 100:
                a2 += 2000
            try:
                fin = date(a2, m2, j2)
                if fin > dates_ev[0]:
                    n_jours = min((fin - dates_ev[0]).days, 13) + 1
                    dates_ev = [date.fromordinal(dates_ev[0].toordinal() + k)
                                for k in range(n_jours)]
            except ValueError:
                pass
        for d_ev in dates_ev:
            ev = _evenement(
                nom, cfg, tete, "", d_ev, "",
                statut=statut, complement=complement,
                url_evenement=href)
            evenements.append(ev)
            en_attente.append((ev, href))
    # Billetterie : ancre 'BILLETTERIE' de la fiche (ticketmaster, GDP...).
    # Image : PAS celle du listing (c'est le logo du site) ; on lit
    # l'affiche réelle de la fiche (<img src="/sites/default/files/...">,
    # ex. 'uploads/Bernard Lavilliers/...'), sinon enrichir la cherchera.
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, href in en_attente:
        brut = fiches.get(href, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        if not ev.get("image"):
            im_fiche = fiche.find("img", src=re.compile(r"/sites/default/files/"))
            if (im_fiche and im_fiche.get("src")
                    and "logo" not in im_fiche["src"].lower()):
                ev["image"] = urljoin(href, im_fiche["src"])
        a_bil = fiche.find(
            "a", string=re.compile(r"billet", re.IGNORECASE)) or fiche.find(
            "a", href=re.compile(r"ticketmaster|gdp\.fr|fnac|billetterie", re.IGNORECASE))
        if a_bil and a_bil.get("href"):
            ev["url_billetterie"] = urljoin(href, a_bil["href"])
        # One Woman/Man Show, stand-up : pas des concerts, on écarte avant
        # l'écriture au tableau. Marqueur : type 'ComedyEvent' du JSON-LD de
        # la fiche, ou mention explicite ('One Woman Show', 'stand-up').
        texte_fiche_early = fiche.get_text(" ", strip=True)
        if (re.search(r"comedy", str(_ld_json(fiche).get("@type") or ""), re.I)
                or re.search(r"one\s+(?:wo)?man\s+show|stand[- ]?up\b",
                             texte_fiche_early, re.I)):
            ev["_ecarter"] = True
            continue
        # Lieu exact porté par la BILLETTERIE du PMC :
        # '<i class="bi bi-geo-alt-fill..."> PALAIS DES CONGRES - SALLE
        # CASSIN</div>' -> lieu canonique ('PMC') + précision
        # ('Salle Cassin') pour la colonne '🟢 Précision lieu'.
        if a_bil and a_bil.get("href") and not ev.get("salle"):
            try:
                brut_bil = http_get(urljoin(href, a_bil["href"]), essais=1)
            except requests.RequestException:
                brut_bil = ""
            m_geo = re.search(r"bi-geo-alt-fill[^>]*>\s*([^<]+)", brut_bil or "")
            if m_geo:
                parties = re.split(r"\s+[-–—]\s+", m_geo.group(1).strip(), maxsplit=1)
                ou_bil = lieu_canonique(parties[0], cfg)
                if ou_bil["lieu"]:
                    ev["lieu"] = ou_bil["lieu"]
                    ev["ville"] = ou_bil["ville"]
                    ev["departement"] = ou_bil["departement"]
                if len(parties) > 1:
                    ev["salle"] = parties[1].title()
        # Description : JSON-LD de la fiche, puis og:description (le teaser
        # du listing est tronqué, la fiche porte le texte complet).
        if not ev.get("description"):
            ld = _ld_json(fiche)
            d = nettoyer_html(str(ld.get("description") or ""))
            if len(d) < 80:
                meta = (fiche.find("meta", attrs={"property": "og:description"})
                        or fiche.find("meta", attrs={"name": "description"}))
                d = nettoyer_html(meta.get("content") or "") if meta else ""
            if len(d) >= 80:
                ev["description"] = d
        texte_fiche = fiche.get_text(" ", strip=True)
        # Horaire ('20h30') : les téléphones (03 88 ...) n'emploient pas de 'h'.
        if not ev.get("heure"):
            mh = re.search(r"\b(\d{1,2})\s*h\s*(\d{2})\b", texte_fiche)
            if mh and int(mh.group(1)) < 24:
                ev["heure"] = f"{int(mh.group(1)):02d}:{mh.group(2)}"
        # Précision de salle ('Salle Erasme', 'Salle Schweitzer') quand la
        # fiche la mentionne ; sinon la ligne reste au lieu canonique PMC.
        if not ev.get("salle"):
            m_s = re.search(r"salle\s+(erasme|schweitzer)", texte_fiche, re.I)
            if m_s:
                ev["salle"] = f"Salle {m_s.group(1).capitalize()}"
    # One Woman/Man Show et stand-up écartés (marqués à la lecture de la fiche).
    return [ev for ev in evenements if not ev.pop("_ecarter", False)]


def scraper_grenze(nom: str = "La Grenze") -> list[dict]:
    """La Grenze (Strasbourg) : tout est sur la page d'accueil ; les fiches
    détail '/concerts/<slug>/' existent mais ne sont plus liées depuis
    l'accueil, leurs URL sont construites depuis les titres des popups.
    Le DOM répète la page (liste + popups) : d'où les doublons,
    on dédoublonne donc par (date, titre). Blocs 'Samedi 12 décembre /
    18h-20h / Concert / Gratos? / Titre / desc' — la ligne de tarif ('Gratos',
    'Carte blanche') est optionnelle, le titre est repéré dans les popups
    ('<h2>Vendredi 18 décembre - Titre</h2>'). Seule la catégorie 'Concert'
    est retenue (le filtre du site ne change pas l'URL)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    texte = soup.get_text("\n", strip=True)
    i = texte.lower().find("calendrier")
    if i >= 0:
        texte = texte[i:]
    lignes = [l.strip() for l in texte.split("\n") if l.strip()]
    # Popups '<h2>Vendredi 18 décembre - Titre</h2>' : titres exacts (et date
    # du popup, qui peut porter deux jours 'Samedi 12 / Dimanche 13').
    titres_popup = {}
    for h in soup.find_all(["h2", "h3"]):
        t = h.get_text(" ", strip=True)
        avant, sep, apres = t.partition(" - ")
        if not sep:
            continue
        for m in re.finditer(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})\s+"
                             r"([a-zéûôàî]+)", avant, re.IGNORECASE):
            mois = mois_depuis(m.group(3))
            if mois:
                titres_popup.setdefault((mois, int(m.group(2))), [])
                if apres.strip() not in titres_popup[(mois, int(m.group(2)))]:
                    titres_popup[(mois, int(m.group(2)))].append(apres.strip())
    TARIFS = {"gratos", "prix libre", "entrée libre", "carte blanche",
              "plein tarif", "sur inscription", "sur réservation"}
    cartes, courant = [], None
    for l in lignes:
        m = re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})\s+([a-zéûôàî]+)\s*$",
                     l, re.IGNORECASE)
        if m:
            if courant:
                cartes.append(courant)
            courant = {"jour": int(m.group(2)), "mois": mois_depuis(m.group(3)), "champs": []}
        elif courant is not None:
            courant["champs"].append(l)
    if courant:
        cartes.append(courant)
    evenements, vus = [], set()
    for c in cartes:
        if not c["mois"]:
            continue
        champs = c["champs"]
        i_t = next((k for k, ch in enumerate(champs)
                    if re.match(r"^\d{1,2}h(?:\d{2})?(?:\s*-\s*\d{1,2}h(?:\d{2})?)?$", ch)), None)
        if i_t is None or len(champs) <= i_t + 1 or champs[i_t + 1] != "Concert":
            continue
        cle = (c["mois"], c["jour"])
        # Titre : celui d'un popup de la même date (sinon 1re ligne hors tarif).
        titre = next((t for t in titres_popup.get(cle, [])
                      if t in champs[i_t + 2:] or
                      any(champs[k] == t for k in range(i_t + 2, len(champs)))), "")
        if not titre:
            reste = [ch for ch in champs[i_t + 2:] if ch.lower() not in TARIFS]
            titre = reste[0] if reste else ""
        if not titre:
            continue
        description = " ".join(ch for ch in champs[i_t + 2:] if ch != titre)
        # Groupes : '... avec Spectr + Lynx IRL + Dakor' ou 'X invite Y au ...'.
        artistes = titre
        m_avec = re.split(r"\savec\s+", description, maxsplit=1, flags=re.IGNORECASE)
        if len(m_avec) == 2 and len(m_avec[0].split()) >= 2 and len(m_avec[1]) <= 90:
            artistes = m_avec[1].rstrip(".!? ")
        else:
            m_inv = re.match(r"(.+?)\s+invite\s+(.+?)\s+(?:au|à la|aux|à)\s+", titre, re.IGNORECASE)
            if m_inv:
                artistes = f"{m_inv.group(1)} + {m_inv.group(2)}"
        tete, _ = tete_affiche(titre)
        # Styles : parenthèses 'Nom (Style / Ville)' de la case du concert
        # ('Dakor (Hip Hop / FR)', 'Lynx IRL (Rap Electro / Lille)') -> la
        # partie avant ' / ' est le style, après c'est la ville/pays.
        styles = re.findall(r"\(([^()/]{2,40}?)\s*/\s*[^()]{1,40}?\)",
                            f"{artistes} {description}")
        genres = ", ".join(dict.fromkeys(s.strip() for s in styles))
        # Prix : lignes de tarif de la case ('Gratos', 'Prix libre', '12€'...).
        tarifs = [ch for ch in champs[i_t + 2:]
                  if ch.lower() in TARIFS or re.search(r"\d+\s*[€£]", ch)]
        prix = ", ".join(dict.fromkeys(tarifs))
        cle_ev = (date(annee_par_defaut(c["jour"], c["mois"]), c["mois"], c["jour"]).isoformat(),
                  titre.lower())
        if cle_ev in vus:
            continue  # la page répète la liste (popups) : pas de doublon
        vus.add(cle_ev)
        evenements.append(_evenement(
            nom, cfg, tete, artistes,
            date(annee_par_defaut(c["jour"], c["mois"]), c["mois"], c["jour"]),
            champs[i_t].split("-")[0].strip(), genres=genres, prix=prix,
            description=description))

    # Pages détail '/concerts/<slug>/' : groupes en gras ('Nom (Style /
    # Ville)'), horaire précis ('20h30-23h59'), image, billetterie (bouton
    # 'Réserver' -> shotgun) et prix du bouton. L'accueil ne LIE plus ces
    # fiches (aucun <a> vers elles) : on CONSTRUIT donc les URL depuis les
    # titres des popups ('Dimanche 13 décembre - La Fanfare Kalory au
    # Marché de Noël de La Grenze' -> /concerts/la-fanfare-kalory-au-marche-
    # de-noel-de-la-grenze/) ; les liens réellement présents dans la page,
    # s'il y en a, restent aussi candidats (slug officiel).
    def _slug(t: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", sans_accents(t).lower()).strip("-")

    urls_fiche = {urljoin(cfg["url"], a["href"]) for a in soup.find_all("a", href=True)
                  if re.search(r"/concerts?/.+", a["href"])}
    for titres_jour in titres_popup.values():
        for t in titres_jour:
            urls_fiche.add(urljoin(cfg["url"], f"/concerts/{_slug(t)}/"))
    if urls_fiche:
        fiches = _fiches_parallele(sorted(urls_fiche), motif=r"(?i)grenze")
        for ev in evenements:
            mots_slug = [m for m in _slug(ev["titre"]).split("-") if len(m) > 3][:4]
            if not mots_slug:
                continue
            brut, url_fiche, score = "", "", 0
            for u, h in fiches.items():
                s = sum(1 for m in mots_slug if m in u)
                if s > score:
                    brut, url_fiche, score = h, u, s
            if not brut or score < min(2, len(mots_slug)):
                continue
            fiche = BeautifulSoup(brut, "html.parser")
            # La page doit ressembler à la fiche de CET événement : les URL
            # construites qui n'existent pas renvoient la page 404 du site
            # (qui porte des liens de pied de page et ne doit devenir ni le
            # 'Lien événement' ni la source des autres champs).
            t_h1 = next((h.get_text(" ", strip=True)
                         for h in fiche.find_all("h1") if h.get_text(strip=True)), "")
            if not any(m in _slug(t_h1) for m in mots_slug) and not re.search(
                    r"volet_article|article-?content|post-content", str(fiche), re.I):
                continue
            ev["url_evenement"] = url_fiche
            # Groupes : une ligne en gras par groupe ('Mickle Muckle (Punk
            # minutieux / Caen)') -> artistes ' ; ' séparés à l'écriture.
            groupes = [s.get_text(" ", strip=True) for s in fiche.find_all("strong")]
            groupes = [g for g in groupes if g and len(g) <= 90
                       and not re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)",
                                        g, re.I)]
            if groupes:
                ev["artistes_brut"] = " + ".join(groupes)
                styles = re.findall(r"\(([^()/]{2,40}?)\s*/\s*[^()]{1,40}?\)",
                                    " ".join(groupes))
                ev["genres"] = ", ".join(dict.fromkeys(x.strip() for x in styles)) or ev["genres"]
            # Horaire précis : '20h30-23h59' dans un titre de bloc de la fiche.
            h_horaire = next((h for h in fiche.find_all(["h2", "h3", "h4"])
                              if re.search(r"\d{1,2}h\d{2}", h.get_text(" ", strip=True))), None)
            if h_horaire:
                m_h = re.search(r"(\d{1,2})h(\d{2})", h_horaire.get_text(" ", strip=True))
                ev["heure"] = f"{int(m_h.group(1)):02d}:{m_h.group(2)}"
            # Image, billetterie ('Réserver') et prix du bouton.
            div_img = fiche.find("div", class_=re.compile("volet_article_img"))
            img = (div_img or fiche).find("img")
            if img and img.get("src"):
                ev["image"] = urljoin(cfg["url"], img["src"])
            a_bil = next((a for a in fiche.find_all("a", class_=re.compile("wp-block-button__link"))
                          if a.get("href")), None) \
                or next((a for a in fiche.find_all("a", href=True)
                         if re.search(r"shotgun\.live|billetterie|/tickets?", a["href"], re.I)), None)
            if a_bil:
                ev["url_billetterie"] = urljoin(cfg["url"], a_bil["href"])
                m_p = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*€", a_bil.get_text(" ", strip=True))
                if m_p:
                    ev["prix"] = f"{m_p.group(1)} €"
            if not ev["prix"] and re.search(r"(?i)gratuit|gratos", fiche.get_text(" ", strip=True)):
                ev["prix"] = "Gratuit"
    return evenements


def scraper_chouc(nom: str = "Choucrouterie") -> list[dict]:
    """Théâtre de la Choucrouterie : page saison, cartes 'TITRE' + date en
    majuscules ('VENDREDI 05 MARS - 20H30', 'LES 21 ET 22 AVRIL - 20H30',
    'DU 21 AU 23 MAI') + lien Réserver vers la billetterie. On ne garde que
    les blocs où 'concert' figure dans le titre ou le sous-titre."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    ancres = soup.find_all("a", href=re.compile(
        r"billetterie\.theatredelachouc\.com/spectacle\?id_spectacle=\d+"))
    mois_re = "|".join(m.upper() for m in MOIS_FR)
    evenements, vus = [], set()
    for a in ancres:
        lien = a.get("href") or ""
        if not lien or lien in vus:
            continue
        vus.add(lien)
        # Titre : heading le plus proche avant le lien, sans franchir la carte précédente.
        titre_node, titre_txt = None, ""
        node = a.previous_element
        while node is not None:
            nom_el = getattr(node, "name", "")
            if nom_el in ("h1", "h2", "h3", "h4") and node.get_text(strip=True):
                titre_node, titre_txt = node, node.get_text(" ", strip=True)
                break
            if nom_el == "a" and node is not a and "id_spectacle" in (node.get("href") or ""):
                break
            node = node.previous_element
        if not titre_txt:
            continue
        avant, _ = _textes_bornes(a, borne_avant=titre_node, avant=12)
        bloc = sans_accents(" ".join(reversed(avant))).upper()
        md = re.search(rf"(\d{{1,2}})(?:\s+(?:ET|AU)\s+\d{{1,2}})?\s+({mois_re})"
                       rf"(?:\s*-\s*(\d{{1,2}})\s*H\s*(\d{{2}}))?", bloc)
        if not md:
            continue
        if "concert" not in f"{titre_txt} {bloc}".lower():
            continue
        jour, mois = int(md.group(1)), MOIS_FR[md.group(2).lower()]
        tete, complement = tete_affiche(re.sub(r"^CONCERT\s*:\s*", "", titre_txt))
        evenements.append(_evenement(
            nom, cfg, tete, "", date(annee_par_defaut(jour, mois), mois, jour),
            f"{md.group(3)}h{md.group(4)}" if md.group(3) else "",
            statut="Annulé" if "ANNUL" in bloc else "",
            complement=complement, url_billetterie=lien))
    return evenements


@_avec_relais_si_vide
def scraper_autrecanal(nom: str = "Autre Canal") -> list[dict]:
    """L'Autre Canal (Nancy), thème Drupal 'sonic'. Cartes = <a class=
    mosaique-evt-item href=/agenda/<slug>> portant tout : spans evt-date-num
    ('12') + evt-date-mois ('/12', PAS d'année -> déduite), titre
    h3.mosaique-evt-titre, 2e artiste .mosaique-evt-sous-titre, styles
    .evt-tags-item ('Concert' écarté, 'Metal' gardé), images lazy
    (data-srcset/noscript). Heure sur la fiche ('Ouverture des portes... à
    20h') : les fiches sont relues (h2.node-artiste-titre = artistes)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"mosaique-evt-item|evt-date-num"),
                         "html.parser")
    cartes = [a for a in soup.find_all("a", href=re.compile(r"/agenda/.+"))
              if a.find(class_="evt-date-num") is not None]
    # Fiches : artistes (h2.node-artiste-titre) et heure ('... à 20h').
    fiches = _fiches_parallele([urljoin(cfg["url"], a["href"]) for a in cartes],
                               motif=r"node-artiste-titre")
    evenements, vus = [], set()
    for carte in cartes:
        lien = urljoin(cfg["url"], carte["href"])
        num = carte.find("span", class_="evt-date-num")
        moisc = carte.find("span", class_="evt-date-mois")
        if num is None or moisc is None:
            continue
        m = re.search(r"(\d{1,2})", moisc.get_text())
        if not m or not num.get_text(strip=True).isdigit():
            continue
        mois, jour = int(m.group(1)), int(num.get_text(strip=True))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        t_el = carte.find("h3", class_="mosaique-evt-titre")
        titre = t_el.get_text(" ", strip=True) if t_el is not None \
            else carte.get_text(" ", strip=True)[:80]
        if not titre:
            continue
        sous = carte.find(class_="mosaique-evt-sous-titre")
        sous_titre = sous.get_text(" ", strip=True) if sous is not None else ""
        artistes = " + ".join(x for x in (titre, sous_titre) if x)
        tags = [t.get_text(" ", strip=True) for t in carte.find_all(class_="evt-tags-item")]
        # L'agenda liste TOUT (marchés, ateliers, scolaires, masterclass) : on
        # ne garde que les cartes taggées 'Concert' ; les autres tags sont les
        # styles ('Metal'...).
        if not any(t.lower() == "concert" for t in tags):
            continue
        genres = " ".join(t for t in tags if t.lower() != "concert")
        complement = sous_titre
        statut_el = carte.find(class_="statut-places")
        if statut_el is not None:
            txt_statut = statut_el.get_text(" ", strip=True)
            if "place" in txt_statut.lower():
                complement = f"{sous_titre} · {txt_statut}".strip(" ·")
        image = _choisir_image(carte, cfg["url"])
        if not image:
            # Image lazy en data-srcset ('url 350w, url 800w') : 1re URL.
            srcset_el = carte.find("img", attrs={"data-srcset": True})
            if srcset_el is not None:
                image = srcset_el["data-srcset"].split(",")[0].strip().split(" ")[0]
        artistes_fiche, heure, heure_fin = "", "", ""
        brut = fiches.get(lien, "")
        if brut:
            fiche = BeautifulSoup(brut, "html.parser")
            noms = [h2.get_text(" ", strip=True) for h2 in
                    fiche.find_all("h2", class_="node-artiste-titre")]
            if noms:
                artistes_fiche = " + ".join(noms)
            heure, heure_fin = _horaires_fiche(fiche.get_text(" "))
        cle = (date_ev.isoformat(), normaliser(artistes))
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, artistes_fiche or artistes, date_ev, heure,
            heure_fin=heure_fin,
            categorie=detecter_categorie(genres), genres=genres,
            complement=complement, image=image, url_evenement=lien))
    return evenements


# Genres affichés par le site du Gueulard Plus (taxonomy du filtre, déjà
# normalisés) : ces lignes-là sont des styles, jamais des titres.
GENRES_GUEULARD = {
    "afro punk", "afrobeat", "alternatif", "ambient", "atelier",
    "avant garde", "bassistes", "black", "black metal", "bluegrass",
    "blues", "celtic", "chanson", "chanson poetique", "concert",
    "concert tout public", "country", "curieux ses", "dark pop", "darkwave",
    "death metal", "defrichage", "dimanche en famille", "doom", "doom metal",
    "dream pop", "clair party", "electro", "eleves musiciens nes",
    "ethio jazz", "familial", "festif", "folk", "formation",
    "formation atelier", "french jazz touch", "funk", "g live", "gratuit",
    "gratuit carte g", "gratuit sur reservation", "grindcore", "grunge",
    "hard", "hardcore", "hip hop", "hyperpop", "jazz", "jeune public",
    "les eclairantes", "math rock", "metal", "metalcore", "musiciens nes",
    "musique concrete", "musiques dites du monde", "navette", "neo nordic",
    "neo latino", "noise", "nouvelle generation", "nu jazz",
    "offres speciales adherents g", "pop", "post hardcore", "post harcore",
    "post punk", "professeurs de musique", "punk", "ragga dancehall", "rap",
    "reggae", "rencontre", "rock", "rock psyche", "shoegaze", "ska",
    "sludge", "sludge metal", "sortie d album", "spoken word", "streaming",
    "surf", "synth pop", "synthwave", "tango", "tarif univlorraine", "velo",
    "world music",
}


def _prix_sonic(html_fiche: str, base: str) -> str:
    """Prix prévente des fiches du Gueulard Plus (plateforme Sonic) : le
    composant <sonic-price-select dataprovider='sessions/ID?...prices...'>
    charge les tarifs en JSON depuis l'API du site, ils ne sont PAS dans le
    HTML de la fiche (le listing n'affiche que 'gratuit' ou '1 €'). On relit
    ce JSON ; on préfère le tarif 'prévente'/'normal', sinon le moins cher
    affiché ('à partir de' quand plusieurs tarifs cohabitent)."""
    m = re.search(r"<sonic-price-select[^>]*\bdataprovider=\"([^\"]+)\"", html_fiche)
    if not m:
        return ""
    try:
        data = json.loads(http_get(urljoin(base, html.unescape(m.group(1))), essais=1))
    except (requests.RequestException, ValueError):
        return ""
    tarifs: list[tuple[str, float]] = []

    def fouille(noeud):
        if isinstance(noeud, dict):
            valeur = noeud.get("price", noeud.get("prix", noeud.get("amount")))
            if isinstance(valeur, (int, float)) and 0 < valeur < 1000:
                nom = str(noeud.get("name") or noeud.get("label")
                          or noeud.get("title") or "")
                tarifs.append((normaliser(nom), float(valeur)))
            for v in noeud.values():
                fouille(v)
        elif isinstance(noeud, list):
            for v in noeud:
                fouille(v)

    fouille(data)
    if not tarifs:
        return ""
    precises = [v for n, v in tarifs if "prevent" in n or "normal" in n]
    choisies = precises or [v for _, v in tarifs]
    if len(set(choisies)) > 1:
        return f"à partir de {min(choisies):g} €"
    return f"{min(choisies):g} €"


@_avec_relais_si_vide
def scraper_gueulard(nom: str = "Le Gueulard Plus") -> list[dict]:
    """Le Gueulard Plus (Nilvange), site refait (Supersoniks) : cartes
    <a href=/agenda/<slug>> dont le texte enchaîne jour ('Jeu.'), numéro
    ('10'), mois ('décembre'), mois abrégé ('Déc.'), année, heure ('20:00'),
    type ('Concert'), genres, puis les artistes (un nom puis '+ Floèmee', ou
    'Sarāb + La Flemme' sur une ligne), des mentions de production
    ('En accord avec...', 'présentent') et un tarif éventuel. On saute les
    lignes de genres (GENRES_GUEULARD) et de production ; 1re ligne
    restante = titre, lignes '+ X' = suite des artistes."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"20:\d\d|/agenda/[a-z0-9-]+"),
                         "html.parser")
    evenements, vus = [], set()
    for carte in soup.find_all("a", href=re.compile(r"/agenda/[a-z0-9-]+")):
        lignes = [l.strip() for l in carte.get_text("\n", strip=True).split("\n")
                  if l.strip()]
        if not lignes:
            continue
        tete_lignes = " ".join(lignes[:12])
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\w*\.?\s+(\d{1,2})\s+"
                      r"([a-zéûôà]+)\.?\s+(?:[a-zéûôà]+\.?\s+)?(20\d\d)\s+"
                      r"(\d{1,2}):(\d{2})", tete_lignes, re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        heure = f"{int(m.group(4)):02d}:{m.group(5)}"
        titre, suite = "", []
        for l in lignes:
            n = normaliser(l)
            if (not n or n in GENRES_GUEULARD
                    or n in {"janvier", "fevrier", "mars", "avril", "mai",
                             "juin", "juillet", "aout", "septembre",
                             "octobre", "novembre", "decembre", "janv",
                             "fevr", "avr", "juil", "sept", "oct", "nov",
                             "dec"}
                    or re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)", n)
                    or re.fullmatch(r"[\d.:]+|20\d\d", l)
                    or re.search(r"report du\b|^\[", l)
                    or re.search(r"en accord avec|en coproduction"
                                 r"|pr[ée]sentent|pr[ée]sente\b", l, re.I)
                    or re.fullmatch(r"\+?\s*premi[èe]re partie", l, re.I)):
                continue
            if l.startswith("+"):
                if "première partie" not in l.lower():
                    suite.append(l.lstrip("+ ").strip())
                continue
            if not titre:
                titre = l
            else:
                break  # tarif / mention 'Vente sur place...' : c'est fini
        if not titre:
            continue
        artistes_brut = titre if not suite else f"{titre} + {' + '.join(suite)}"
        cle = (date_ev.isoformat(), normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        image = _choisir_image(carte, cfg["url"])
        statut = "Reporté" if re.search(r"\breport", carte.get_text(" ", strip=True),
                                        re.I) else ""
        evenements.append(_evenement(
            nom, cfg, titre, artistes_brut, date_ev, heure,
            # pas de genres exploitables sur ce site : lignes de styles
            # écartées plus haut, la catégorie se déduit du titre dans
            # _evenement.
            genres="", statut=statut,
            image=image, url_evenement=urljoin(cfg["url"], carte["href"])))
    # Prix + description depuis les fiches : le listing n'affiche que
    # 'gratuit'/'1 €' (le vrai tarif vit dans l'API Sonic, voir
    # _prix_sonic) et la vraie description est dans le bloc Drupal
    # 'field--name-field-texte' de la fiche (l'og:description est générique).
    if evenements:
        fiches = _fiches_parallele([ev["url_evenement"] for ev in evenements])
        for ev in evenements:
            brut = fiches.get(ev["url_evenement"], "")
            if not brut:
                continue
            ev["prix"] = _prix_sonic(brut, cfg["url"]) or ev["prix"]
            if not ev.get("description"):
                bloc = BeautifulSoup(brut, "html.parser").find(
                    class_=re.compile(r"field--name-field-texte"))
                if bloc is not None and len(bloc.get_text(" ", strip=True)) > 120:
                    ev["description"] = bloc.get_text(" ", strip=True)[:1000]
    return evenements


# Catégories MEC de See You Soon considérées comme de la musique (sans
# accents, minuscules). Humour, Stand-up, Spectacle, Emission : écartés.
CATEGORIES_MUSIQUE_SY = {
    "concert", "rap", "metal", "rock", "pop", "electro", "reggae", "reggaeton",
    "rnb", "folk", "soul", "world", "dancehall", "festival",
}

# Grandes salles gardées pour See You Soon : (mots à retrouver dans la fin du
# slug, salle canonique, ville, département). Le slug REST se termine par
# 'salle-ville' ('ultra-vomit-1er-octobre-2027-edn-sausheim').
SALLES_SEE_YOU_SOON = [
    ("zenith europe", "Zénith de Strasbourg Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    ("zenith strasbourg", "Zénith de Strasbourg Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    ("zenith grand nancy", "Zénith de Nancy", "Maxéville, France", "54 – Meurthe-et-Moselle"),
    ("zenith nancy", "Zénith de Nancy", "Maxéville, France", "54 – Meurthe-et-Moselle"),
    ("maison bleue", "La Maison Bleue", "Strasbourg, France", "67 – Bas-Rhin"),
    ("pmc strasbourg", "PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    ("palais des congres strasbourg", "PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    ("point d eau", "Le Point d'Eau", "Ostwald, France", "67 – Bas-Rhin"),
    ("point deau", "Le Point d'Eau", "Ostwald, France", "67 – Bas-Rhin"),
    ("dome mutzig", "Le Dôme", "Mutzig, France", "67 – Bas-Rhin"),
    ("galaxie amneville", "Le Galaxie Amnéville", "Amnéville, France", "57 – Moselle"),
    ("autre canal", "L'Autre Canal", "Nancy, France", "54 – Meurthe-et-Moselle"),
    ("poirel", "Salle Poirel", "Nancy, France", "54 – Meurthe-et-Moselle"),
    ("espace grun", "Espace Grün", "Cernay, France", "68 – Haut-Rhin"),
    ("edn sausheim", "Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    ("dolfus noack", "Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    ("eden sausheim", "Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    ("parc des expositions colmar", "Parc des Expositions", "Colmar, France", "68 – Haut-Rhin"),
    ("sinne mulhouse", "Théâtre de la Sinne", "Mulhouse, France", "68 – Haut-Rhin"),
    ("pierre messmer", "Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 – Moselle"),
    ("pierre messner", "Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 – Moselle"),
    ("salamandre", "La Salamandre", "Strasbourg, France", "67 – Bas-Rhin"),
    ("noumatrouff", "Le Noumatrouff", "Mulhouse, France", "68 – Haut-Rhin"),
    ("arenes metz", "Les Arènes de Metz", "Metz, France", "57 – Moselle"),
    ("laiterie", "La Laiterie Strasbourg", "Strasbourg, France", "67 – Bas-Rhin"),
]

MOIS_SLUG = {"janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
             "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
             "decembre": 12}


def scraper_seeyousoon(nom: str = "See You Soon") -> list[dict]:
    """See You Soon (producteur strasbourgeois) : API REST WordPress (type
    d'événements MEC), plus robuste que la page rendue et son bouton
    'Afficher plus' (ici, pagination JSON). Chaque item porte le titre, la
    description HTML (content.rendered), les catégories (Concert, Rap,
    Humour...), les artistes (mec_speaker) et un slug
    'artiste-14-avril-2027-salle-ville' qui donne la date et la salle.
    Seules les grandes salles listées (SALLES_SEE_YOU_SOON) sont gardées ;
    horaire, prix, billetterie et visuel sont lus sur la fiche par
    l'enrichissement."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://seeyousoon.info/wp-json/wp/v2/mec-events")
    # Catégories MEC : ids -> noms (1 seule page : moins de 30 catégories).
    cats = {}
    try:
        for c in _get_json("https://seeyousoon.info/wp-json/wp/v2/mec_category?per_page=100"):
            if isinstance(c, dict) and c.get("id") is not None:
                cats[c["id"]] = c.get("name", "")
    except Exception:
        pass  # pas de filtre par catégorie si l'API refuse : le filtre salles reste
    noms_speakers = {}
    evenements, vus = [], set()
    for page in (1, 2, 3, 4, 5, 6):
        try:
            items = _get_json(f"{base}?per_page=50&page={page}")
        except requests.RequestException:
            # L'API WordPress renvoie une 400 au-delà de la dernière page :
            # c'est simplement la fin du listing, on arrête proprement.
            break
        if not isinstance(items, list) or not items:
            break
        for item in items:
            slug = item.get("slug") or ""
            m = re.search(r"(?:^|-)(\d{1,2}|1er)-(" + "|".join(MOIS_SLUG) + r")-(20\d\d)-(.+)$", slug)
            if not m:
                continue  # pages d'artistes, événements sans date dans le slug
            jour = 1 if m.group(1) == "1er" else int(m.group(1))
            try:
                date_ev = date(int(m.group(3)), MOIS_SLUG[m.group(2)], jour)
            except ValueError:
                continue
            fin = re.sub(r"[^a-z0-9]+", " ", sans_accents(m.group(4))).strip()
            # 'all(... in fin.split())' : chaque mot de la salle doit être
            # présent ('parc des expositions colmar' -> 'parc ... colmar').
            salle_trouvee = next((s for s in SALLES_SEE_YOU_SOON
                                  if all(mot in fin.split() for mot in s[0].split())), None)
            if salle_trouvee is None:
                continue  # salle hors périmètre
            _, salle, ville, dept = salle_trouvee
            titre = nettoyer_html((item.get("title") or {}).get("rendered") or "")
            if not titre or not re.search(r"[a-zà-ÿ]", titre, re.IGNORECASE):
                continue
            cle = (date_ev.isoformat(), normaliser(titre), normaliser(salle))
            if cle in vus:
                continue
            vus.add(cle)
            # Catégories MEC : ids -> noms ; on ne garde que la musique.
            noms_cats = [cats.get(c, c) if isinstance(c, str) else cats.get(c, "")
                         for c in (item.get("mec_category") or [])]
            noms_cats = [c for c in noms_cats if c]
            if noms_cats and not any(sans_accents(c).lower() in CATEGORIES_MUSIQUE_SY
                                     for c in noms_cats):
                print(f" [seeyousoon] écarté (hors musique : {', '.join(noms_cats)}) : {titre}")
                continue
            genres = ", ".join(dict.fromkeys(noms_cats))
            # Description : le content REST est le vrai texte de présentation.
            description = re.sub(r"<[^>]+>", " ",
                                 (item.get("content") or {}).get("rendered") or "")
            description = nettoyer_html(re.sub(r"\s+", " ", description)).strip()
            # Groupes : les artistes du MEC (mec_speaker), par leur nom.
            artistes = []
            for sid in (item.get("mec_speaker") or []):
                if sid not in noms_speakers:
                    try:
                        sp = _get_json(f"https://seeyousoon.info/wp-json/wp/v2/mec_speaker/{sid}")
                        noms_speakers[sid] = nettoyer_html((sp.get("title") or {}).get("rendered") or "")
                    except Exception:
                        noms_speakers[sid] = ""
                nom_sp = noms_speakers[sid]
                if nom_sp and nom_sp.lower() not in titre.lower():
                    artistes.append(nom_sp)
            artistes_brut = " + ".join(dict.fromkeys(artistes)) if artistes else titre
            evenements.append(_evenement(
                nom, cfg, titre, artistes_brut, date_ev, "",
                categorie=detecter_categorie(genres), genres=genres,
                description=description,
                lieu={"lieu": salle, "ville": ville, "departement": dept},
                url_evenement=item.get("link") or ""))
    return evenements


# Fiabilité des sources pour arbitrer les doublons inter-sources (la 1re est
# la plus fiable) : les sites de salles d'abord (info venue de la salle elle-
# même), les producteurs multi-salles ensuite (fiches parfois moins à jour).
FIABILITE = [
    "Laiterie", "Zénith Strasbourg", "Zénith Nancy", "Galaxie Amnéville",
    "Arènes de Metz", "Grillen", "Point d'Eau", "Maison Bleue", "Molodoï",
    "Halle Verrière", "Noumatrouff", "Dominicains", "Tanzmatten", "La Grenze",
    "Choucrouterie", "Z7 Pratteln", "Marché Off", "Zone51",
    "Espace Django", "Salle Europe Colmar", "Illiade", "L'Autre Canal",
    "Le Gueulard Plus", "Eden Sausheim", "Headbang", "PMC Strasbourg",
    "See You Soon", "Label LN",
    # Producteurs / institutions : les sites de salles priment sur eux.
    "Jazzdor", "BNU", "Unistra",
]


def rang_source(nom: str) -> int:
    """Position dans l'ordre de fiabilité (hors liste : la moins fiable)."""
    return FIABILITE.index(nom) if nom in FIABILITE else len(FIABILITE)


# Départements des villes suivies sur les tournées Label LN (lieu = la ville,
# la salle exacte n'étant pas structurellement identifiable).
DEPTS_LABEL_LN = {
    "strasbourg": "67 – Bas-Rhin", "mutzig": "67 – Bas-Rhin",
    "colmar": "68 – Haut-Rhin", "sausheim": "68 – Haut-Rhin",
    "nancy": "54 – Meurthe-et-Moselle", "ludres": "54 – Meurthe-et-Moselle",
    "metz": "57 – Moselle", "amnéville": "57 – Moselle",
    "thionville": "57 – Moselle",
}


@_avec_relais_si_vide
def scraper_labelln(nom: str = "Label LN") -> list[dict]:
    """Label LN (producteur multi-villes) : la page 'Concert' liste des liens
    /spectacle,<id>,<slug>.html dont le TEXTE porte les dates de chaque étape
    ('06/02 Strasbourg ven. 6 février 2027', salle en gras derrière). On ne
    garde que les étapes dans les villes suivies (villes_gardees de la config)
    ; le titre vient du slug de l'URL ('garou-solo' -> 'Garou Solo'). Une
    étape = un événement (même lien répété) ; le rendu navigateur est
    nécessaire, l'enrichissement lit les fiches pour description/prix."""
    cfg = SOURCES[nom]
    villes = [v.lower() for v in cfg.get("villes_gardees", DEPTS_LABEL_LN)]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"spectacle,\d+,"), "html.parser")
    evenements, vus = [], set()
    for a in soup.find_all("a", href=re.compile(r"spectacle,\d+,")):
        slug = re.search(r"spectacle,\d+,([^./]+)", a["href"])
        if slug is None:
            continue
        titre = " ".join(w.capitalize() if w.islower() else w
                         for w in re.split(r"[-_]+", slug.group(1)) if w)
        if not titre:
            continue
        url_ev = urljoin(cfg["url"], a["href"])
        # Nouveau format : chaque étape = '09/12 Théâtre de Champagne Troyes
        # Mer 09 Décembre 2026 Théâtre de Champagne Troyes' (nom complet de la
        # salle AVANT le jour de semaine). On cherche les dates dans le texte
        # du lien et on prend la salle juste devant le jour.
        texte = a.get_text(" ")
        for m in re.finditer(r"\b(?:lun|mar|mer|jeu|ven|sam|dim)\w*\.?\s+(\d{1,2})\s+"
                             r"([a-zéûôà]+)\s+(20\d\d)\b", texte, re.IGNORECASE):
            mois = mois_depuis(m.group(2))
            if not mois:
                continue
            avant = texte[max(0, m.start() - 80):m.start()]
            m_etc = re.search(r"\d{1,2}/\d{1,2}\s+(.+?)\s*$", avant, re.IGNORECASE)
            lieu_txt = m_etc.group(1).strip() if m_etc else ""
            ville_txt = next((v for v in villes if v in lieu_txt.lower()), "")
            if not ville_txt:
                continue  # ville non suivie
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            cle = (url_ev, date_ev.isoformat(), ville_txt)
            if cle in vus:
                continue
            vus.add(cle)
            evenements.append(_evenement(
                nom, cfg, titre, titre, date_ev, "",
                lieu={"lieu": lieu_txt.title(),
                      "ville": f"{ville_txt.title()}, France",
                      "departement": DEPTS_LABEL_LN.get(ville_txt, cfg.get("dept", ""))},
                url_evenement=url_ev,
                # Billetterie = la fiche spécifique du concert sur le site du
                # producteur ; JAMAIS la page générique /billetterie.html que
                # l'enrichissement trouvait dans le menu et écrasait le lien.
                url_billetterie=url_ev))
    return evenements


@_avec_relais_si_vide
@_avec_relais_si_vide
@_avec_relais_si_vide
def scraper_jazzdor(nom: str = "Jazzdor") -> list[dict]:
    """Jazzdor (association jazz, concerts répartis dans plusieurs salles de
    Strasbourg) : les classes de la mosaïque ne sont pas stables -> lecture
    du TEXTE rendu (comme Colmar). Une carte commence par une date sur
    3 lignes ('mer.' / '16' / 'déc.'), puis l'heure ('20H00', parfois
    absente), le terme 'La saison !', la salle ('BNU', 'Fossé des
    Treize',...), éventuellement 'Gratuit' (prix), puis le titre (artistes
    puis nom du spectacle, entre guillemets ou sur les lignes suivantes) et
    le lien 'tickets'. Une carte peut porter PLUSIEURS dates ('lun. 19
    avril / mar. 20 avril', souvent sans heure) : un événement par date.
     Une carte se termine à la 1re ancre dont le segment contient 'La
    saison !' (les ancres précédentes n'étaient que des dates de plus de la
    même carte). Les entêtes de mois ('janvier'...) du listing servent de
    bornes. Les liens 'tickets' sont rattachés aux cartes dans l'ordre ;
    le Lien événement est la fiche jazzdor.com du titre (description,
    image, prix et horaire lus par l'enrichissement sur cette fiche)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"tickets|La saison"),
                         "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]

    def est_ancre(l1, l2, l3):
        return (bool(re.fullmatch(r"(?:lun|mar|mer|jeu|ven|sam|dim)\.",
                                  l1 or "", re.I))
                and bool(re.fullmatch(r"\d{1,2}", l2 or ""))
                and bool(mois_depuis(l3 or "")))

    est_mois = lambda l: (bool(re.fullmatch(r"[a-zéûôà]{3,}", l or ""))
                          and bool(mois_depuis(l)))
    ancres = [i for i in range(len(lignes) - 2)
              if est_ancre(lignes[i], lignes[i + 1], lignes[i + 2])]
    # Bornes de cartes : une carte va de sa 1re date à la fin du segment de
    # l'ancre dont le bloc contient 'La saison !' (les segments d'ancres
    # sans 'La saison !' ne sont que des dates supplémentaires).
    cartes, deb = [], None
    for k, i in enumerate(ancres):
        fin = ancres[k + 1] if k + 1 < len(ancres) else len(lignes)
        if deb is None:
            deb = i
        if any(l == "La saison !" for l in lignes[i:fin]):
            cartes.append((deb, fin))
            deb = None
    if deb is not None:
        cartes.append((deb, len(lignes)))
    # Liens 'tickets' dans l'ordre du document : billetterie par carte.
    billetteries = [urljoin(cfg["url"], a["href"])
                    for a in soup.find_all("a", href=True)
                    if normaliser(a.get_text(" ", strip=True)) == "tickets"]
    # Fiches événement jazzdor.com : les titres (h2/h3) du listing sont des
    # liens vers des pages d'événement ('Papanosh "Yes I Are"' ->
    # /fr/papanosh-yes-i-are, révélé par le dump HTML). Ces fiches portent
    # la description, l'image, le prix et l'HORAIRE (absent des cartes
    # multi-dates) ; l'enrichissement générique les lit dès que
    # url_evenement pointe dessus (jazzdor.com n'est pas un domaine de
    # billetterie).
    fiches_titre = {}
    for h in soup.find_all(["h2", "h3", "h4"]):
        a_t = h.find("a", href=True) or h.find_parent("a", href=True)
        if a_t is None:
            continue
        href = urljoin(cfg["url"], a_t["href"])
        # Pages d'événement '/fr/<slug>' : pas les rubriques du menu
        # ('/fr/agenda', '/fr/pratique'...), pas la billetterie.
        if not re.search(r"/(?:fr|en|de)/[a-z0-9-]+/?$", href, re.I) \
                or "billetterie" in href:
            continue
        t_cle = normaliser(h.get_text(" ", strip=True))
        if t_cle and t_cle not in fiches_titre:
            fiches_titre[t_cle] = href
    evenements, vus = [], set()
    nb_tickets = 0  # liens 'tickets' consommés, dans l'ordre
    for deb_c, fin_c in cartes:
        seg = lignes[deb_c:fin_c]
        # Dates de la carte : toutes les ancres AVANT 'La saison !'.
        dates_ev, j = [], 0
        while j < len(seg):
            if est_ancre(seg[j], seg[j + 1] if j + 1 < len(seg) else None,
                         seg[j + 2] if j + 2 < len(seg) else None):
                dates_ev.append((int(seg[j + 1]), mois_depuis(seg[j + 2])))
                j += 3
                continue
            if seg[j] == "La saison !":
                break
            j += 1
        # Heure ('20H00') cherchée avant 'La saison !'.
        heure = ""
        for l in seg[:j]:
            mh = re.fullmatch(r"(\d{1,2})\s*[Hh]\s*(\d{2})", l)
            if mh:
                heure = f"{int(mh.group(1)):02d}:{mh.group(2)}"
                break
        # Après 'La saison !' : la salle, éventuellement 'Gratuit' avant,
        # puis le titre (jusqu'au lien 'tickets', à un entête de mois ou au
        # pied de page).
        idx_s = next((x for x, l in enumerate(seg) if l == "La saison !"), None)
        salle, prix, titre_lignes, a_tickets = "", "", [], False
        if idx_s is not None:
            reste = seg[idx_s + 1:]
            if reste and reste[0] == "Gratuit":
                prix, reste = "Gratuit", reste[1:]
            if reste:
                salle = reste[0]
                for l in reste[1:]:
                    if normaliser(l) == "tickets":
                        a_tickets = True
                        break
                    if re.match(r"^(Jazzdor|sc[eè]ne de musiques|Tel [+\d]"
                                r"|Newsletter|Politique|Conditions|Plan du"
                                r" site|Mentions|En indiquant|S'inscrire"
                                r"|rue de Bitche)", l, re.I):
                        break
                    if est_mois(l):
                        break  # entête de mois du listing
                    titre_lignes.append(l)
        titre = " ".join(titre_lignes).strip()
        if not (dates_ev and salle and titre):
            continue  # segment menu ou pied de page, pas une carte
        # Titre : artistes + spectacle (lignes suivantes, ou guillemets
        # dans une seule ligne : 'Papanosh "Yes I Are"').
        if len(titre_lignes) >= 2:
            artistes_txt = titre_lignes[0].strip(" \"« »")
            spectacle = " ".join(titre_lignes[1:]).strip(" \"« »")
        else:
            artistes_txt, spectacle = titre, ""
            m_g = re.search(r"[«\"]([^»\"]{2,})[»\"]", titre)
            if m_g:
                spectacle = m_g.group(1).strip()
                artistes_txt = titre[:m_g.start()].strip(" \"« »-–—,.")
        artistes_txt = artistes_txt or spectacle
        if not artistes_txt:
            continue
        tete, complement = tete_affiche(artistes_txt)
        if spectacle:
            complement = f"{spectacle} ({complement})" if complement else spectacle
        ou = lieu_canonique(salle, {"lieu": "", "ville": "", "dept": ""})
        if not ou["lieu"]:
            ou = {"lieu": salle, "ville": cfg["ville"],
                  "departement": cfg.get("dept", "")}
        url_bil = ""
        if a_tickets and nb_tickets < len(billetteries):
            url_bil = billetteries[nb_tickets]
            nb_tickets += 1
        # Lien événement : la fiche jazzdor.com du titre (exact, puis par
        # contenance). Sans fiche ni 'tickets', pas de lien du tout.
        t_ev = normaliser(titre)
        url_fiche = fiches_titre.get(t_ev) or next(
            (u for k, u in fiches_titre.items()
             if len(k) >= 5 and len(t_ev) >= 5 and (k in t_ev or t_ev in k)), "")
        for jour, mois in dates_ev:
            if not 1 <= jour <= 31:
                continue
            cle = (jour, mois, normaliser(tete))
            if cle in vus:
                continue
            vus.add(cle)
            try:
                date_ev = date(annee_par_defaut(jour, mois), mois, jour)
            except ValueError:
                continue
            evenements.append(_evenement(
                nom, cfg, tete, artistes_txt, date_ev, heure,
                complement=complement, genres="Jazz", prix=prix,
                lieu=ou, url_evenement=url_fiche, url_billetterie=url_bil))
    return evenements


@_avec_relais_si_vide
def _paris(ts: float) -> tuple[date, str]:
    """(date, 'HH:MM') d'un timestamp unix, heure de Paris (Europe/Paris ;
    repli : décalage +1/+2 selon la règle européenne de changement d'heure,
    si la base tzdata manque sur le runner)."""
    from datetime import datetime, timedelta, timezone
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Paris")
    except Exception:
        tz = timezone(timedelta(hours=2 if _ete_europeenne(ts) else 1))
    dt = datetime.fromtimestamp(int(ts), tz)
    return dt.date(), f"{dt.hour:02d}:{dt.minute:02d}"


def _ete_europeenne(ts: float) -> bool:
    """Vrai si le timestamp est dans l'heure d'été européenne (dernier
    dimanche de mars 01:00 UTC -> dernier dimanche d'octobre 01:00 UTC)."""
    from datetime import datetime, timedelta, timezone
    dt = datetime.fromtimestamp(int(ts), timezone.utc)

    def dernier_dimanche(annee: int, mois: int) -> date:
        d = (date(annee + 1, 1, 1) if mois == 12 else date(annee, mois + 1, 1)) \
            - timedelta(days=1)
        return d - timedelta(days=(d.weekday() + 1) % 7)  # dimanche = 6
    if dt.month in (1, 2, 11, 12):
        return False
    if dt.month in (4, 5, 6, 7, 8, 9):
        return True
    borne = dernier_dimanche(dt.year, dt.month)
    bascule = datetime(borne.year, borne.month, borne.day, 1, tzinfo=timezone.utc)
    return dt >= bascule if dt.month == 3 else dt < bascule


def scraper_bnu(nom: str = "BNU") -> list[dict]:
    """Billetterie de la BNU (Université de Strasbourg, plateforme Sonic) :
    rendu 100 % côté navigateur (composants <sonic-*>), le HTML rendu ne
    contient AUCUN événement. Le parseur interroge donc directement l'API
    JSON de la plateforme (révélée par l'onglet Réseau, F12) :
    /api/v2/shows?offset=N&limit=15&next=1&ids_agenda=0&ids_category=5
    (ids_category=5 = 'Concert', l'id de l'URL d'agenda ?id_categ=5). Chaque
    'show' porte start_date (timestamp unix), edito.title/body (titre,
    description HTML), picture.url, location.title, room.title ('Auditorium'
    -> précision), duration (minutes) et public_link
    ('https://billetterie.bnu.fr/agenda/<slug>?session=<id>'). Un show
    multisessions produit UNE ligne par séance. Co-productions Jazzdor
    comprises. L'API exige les en-têtes du navigateur (HAR du 13/12/2026) :
    sans eux elle répond 401 Unauthorized ; aucun cookie ni Authorization
    n'est nécessaire, seulement Referer, Accept-Language, la clé statique
    X-Cache-Control-Key et l'en-tête Sonic-Tickets-App-Home."""
    cfg = SOURCES[nom]
    base = re.sub(r"/agenda\??.*$", "", cfg["url"])
    api = f"{base}/api/v2/shows"
    # En-têtes relevés dans le HAR des requêtes API réussies du navigateur.
    # 'sonic-tickets-app-home' vaut littéralement '[object Object]' (bug JS
    # du site reproduit tel quel).
    en_tetes = {
        **HEADERS,
        "Referer": cfg["url"],
        "Accept-Language": "fr",
        "Sonic-Tickets-App-Home": "[object Object]",
        # Clé statique par site : surchargée par 'cle_cache' de la config
        # (à re-extraire d'un nouveau HAR F12 après un redéploiement du
        # site, sinon l'API répond 401 Unauthorized).
        "X-Cache-Control-Key": (cfg.get("cle_cache")
                                or "a2f64126abbab14e7d0c26122e46bda1bcaabd66"
                                   "fbb2972b7c092eece17ae150"),
    }
    evenements, vus = [], set()
    for page in range(20):  # 20 pages x 15 séances = 300 événements max
        try:
            reponse = requests.get(
                f"{api}?offset={page * 15}&limit=15&next=1&ids_agenda=0"
                f"&ids_category=5", headers=en_tetes, timeout=30)
            reponse.raise_for_status()
            brut = reponse.text
        except requests.RequestException as erreur:
            if page == 0:
                print(f"[bnu] API injoignable ({erreur.__class__.__name__} : "
                      f"{erreur}) : 0 événement, à vérifier via Tests source.")
            break
        try:
            donnees = json.loads(brut)
        except ValueError:
            if page == 0:
                # Réponse non JSON : probablement une page de protection
                # (anti-robot, mur de cookies) renvoyée en HTTP 200.
                apercu = re.sub(r"\s+", " ", brut[:200])
                print(f"[bnu] réponse NON JSON : {apercu!r} "
                      ": à vérifier via Tests source.")
            break
        shows = (donnees.get("data") if isinstance(donnees, dict) else None) \
            or (donnees.get("shows") if isinstance(donnees, dict) else None) \
            or (donnees if isinstance(donnees, list) else [])
        if not shows:
            if page == 0:
                print("[bnu] API joignable mais 0 show retourné "
                      "(paramètres ids_category/next changés ?).")
            break
        for show in shows:
            for sess in (show.get("sessions") or [show]):
                ts = sess.get("start_date") or show.get("start_date")
                if not ts:
                    continue
                date_ev, heure = _paris(ts)
                edito = (sess.get("edito") or show.get("edito") or {})
                titre_txt = edito.get("title") or sess.get("label") or ""
                if not titre_txt:
                    continue
                # '« Soul Song »' : le nom du spectacle part en Commentaires.
                titre_txt = titre_txt.replace("«", "\"").replace("»", "\"")
                m_sp = re.search(r"\"([^\"]{2,})\"", titre_txt)
                spectacle = ""
                if m_sp:
                    spectacle = m_sp.group(1).strip()
                    titre_txt = (titre_txt[:m_sp.start()]
                                 + titre_txt[m_sp.end():]).strip(" \"-–—,.")
                tete, complement = tete_affiche(titre_txt)
                if spectacle:
                    complement = f"{spectacle} ({complement})" if complement else spectacle
                cle = (date_ev.isoformat(), normaliser(titre_txt))
                if cle in vus:
                    continue
                vus.add(cle)
                description = nettoyer_html(edito.get("body") or "").strip()
                image = ((show.get("picture") or {}).get("url")
                         or (sess.get("picture") or {}).get("url") or "")
                loc = show.get("location") or sess.get("location") or {}
                ou = lieu_canonique(
                    f"{loc.get('title', '')} {loc.get('city', '')}",
                    {"lieu": cfg["lieu"], "ville": cfg["ville"],
                     "dept": cfg.get("dept", "")})
                room = show.get("room") or sess.get("room") or {}
                salle = room.get("title") or ""
                if salle and normaliser(salle) == normaliser(ou["lieu"]):
                    salle = ""  # la 'précision' répète le lieu
                show_id = sess.get("event_id") or sess.get("id") or show.get("id")
                url_ev = (sess.get("public_link")
                          or (sess.get("routes") or {}).get("store", {}).get("url")
                          or (f"{base}/evenement/{show_id}" if show_id else ""))
                # Durée : heure de FIN calculée (le site l'affiche 'Durée : 1h15').
                duree = sess.get("duration") or show.get("duration") or 0
                heure_fin = ""
                if heure and duree:
                    m_tot = int(heure[:2]) * 60 + int(heure[3:5]) + int(duree)
                    heure_fin = f"{(m_tot // 60) % 24:02d}:{m_tot % 60:02d}"
                # Statut : publication 'closed' = séance fermée à la vente.
                dispo = (sess.get("infos_status") or show.get("infos_status") or {})
                statut = "Complet" if dispo.get("publication") == "closed" else ""
                evenements.append(_evenement(
                    nom, cfg, tete, tete, date_ev, heure,
                    heure_fin=heure_fin, complement=complement, genres="Jazz",
                    salle=salle, lieu=ou, description=description[:1000],
                    image=image, url_evenement=url_ev, url_billetterie=url_ev,
                    statut=statut))
    return evenements


@_avec_relais_si_vide
def scraper_unistra(nom: str = "Unistra") -> list[dict]:
    """Agenda de l'Université de Strasbourg (Drupal, filtre 'Concert') :
    les cartes sont un WEB COMPONENT <unistra-event-card> (pas un
    div.event-card ni un article, d'où l'ancien 0 événement sur un rendu
    pourtant correct). <time class="event-card__date"
    datetime="2026-12-13T16:30:00+0100"> porte la date ET l'heure de début ;
    replis : time.event-card__time ('Début : 16h30') et
    time.event-card__duration ('Fin : 18h00', datetime ou texte) ; le lien
    a.event-card__link mène à la fiche. Le bloc 'Moments forts' épinglé
    au-dessus du listing ignore le filtre 'Concert' de l'URL : on ne garde
    que les cartes étiquetées 'Concert' (unistra-tag). Description et image
    sont déjà sur la carte ; la fiche n'est relue que pour le lieu
    (<strong> 'Eglise Saint-Pierre le vieux - Espace Nootoos' -> canonisé
    'Nootoos - Église Saint-Pierre le Vieux')."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"event-card"), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (événement, url de fiche) : lieu relu après
    for t_date in soup.find_all("time", class_="event-card__date"):
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})",
                     t_date.get("datetime") or "")
        if not m:
            continue
        carte = t_date.find_parent("unistra-event-card")
        if carte is None:
            continue
        etiquettes = [t.get_text(" ", strip=True).lower()
                      for t in carte.find_all("unistra-tag")]
        if etiquettes and not any("concert" in e for e in etiquettes):
            continue
        a = carte.find("a", class_="event-card__link") or carte.find("a", href=True)
        titre_el = carte.find(["h2", "h3", "h4"]) or a
        titre = nettoyer_html(titre_el.get_text(" ", strip=True)) \
            if titre_el is not None else ""
        if not titre:
            continue
        url_ev = urljoin(cfg["url"], a.get("href", "")) if a is not None else ""
        heure = f"{m.group(4)}:{m.group(5)}"
        fin = ""
        t_fin = carte.find("time", class_="event-card__duration")
        if t_fin is not None:
            mf = re.search(r"T(\d{2}):(\d{2})", t_fin.get("datetime") or "")
            if mf:
                fin = f"{mf.group(1)}:{mf.group(2)}"
            else:
                # Repli : texte de la balise ('Fin : 18h00'), le datetime
                # est absent sur certaines cartes.
                mft = re.search(r"(\d{1,2})\s*h\s*(\d{2})?",
                                t_fin.get_text(" ", strip=True))
                if mft:
                    fin = f"{int(mft.group(1)):02d}:{mft.group(2) or '00'}"
        # Heure de début : le datetime de la date ne porte pas toujours
        # d'horaire fiable -> repli sur time.event-card__time
        # ('Début : 16h30').
        if heure in ("", "00:00"):
            t_deb = carte.find("time", class_="event-card__time")
            if t_deb is not None:
                mdt = re.search(r"(\d{1,2})\s*h\s*(\d{2})?",
                                t_deb.get_text(" ", strip=True))
                if mdt:
                    heure = f"{int(mdt.group(1)):02d}:{mdt.group(2) or '00'}"
        try:
            date_ev = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        cle = (date_ev.isoformat(), heure, normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        # Description (div de l'inner) et image (img data-src, l'original
        # ; src n'est qu'un proxy redimensionné) : déjà sur la carte.
        description, image = "", ""
        inner = carte.find(class_="event-card__inner")
        if inner is not None and (div_desc := inner.find("div")) is not None:
            description = nettoyer_html(div_desc.get_text(" ", strip=True))[:1000]
        img = carte.find("img")
        if img is not None:
            src_img = img.get("data-src") or img.get("src") or ""
            image = urljoin(cfg["url"], src_img) if src_img \
                else _nettoyer_img(img, cfg["url"])
        tete, complement = tete_affiche(titre)
        ev = _evenement(
            nom, cfg, tete, tete, date_ev, heure, heure_fin=fin,
            categorie=detecter_categorie("concert"), complement=complement,
            description=description, image=image,
            url_evenement=url_ev, url_billetterie=url_ev,
            statut="Annulé" if re.search(r"\bannul", carte.get_text(" ", strip=True),
                                         re.I) else "")
        evenements.append(ev)
        if url_ev:
            en_attente.append((ev, url_ev))
    # Fiches : le lieu ('Eglise Saint-Pierre le vieux - Espace Nootoos' dans
    # un <strong>) + description (og:description, relue aussi par enrichir).
    fiches = _fiches_parallele([u for _, u in en_attente])
    for ev, href in en_attente:
        brut = fiches.get(href, "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        for st in fiche.find_all("strong"):
            t = nettoyer_html(st.get_text(" ", strip=True))
            if (t and len(t) <= 100
                    and re.search(r"eglise|salle|amphi|auditorium|nootoos|espace"
                                  r"|pavillon|jardin|hotel|abbaye|cit[ée]|palais"
                                  r"|temple|maison", t, re.I)):
                ou = lieu_canonique(t, {"lieu": "", "ville": "", "dept": ""})
                ev["lieu"] = ou["lieu"] or t
                ev["ville"] = ou["ville"] or "Strasbourg, France"
                ev["departement"] = ou["departement"] or "67 – Bas-Rhin"
                break
        if not ev.get("description"):
            meta = (fiche.find("meta", attrs={"property": "og:description"})
                    or fiche.find("meta", attrs={"name": "description"}))
            if meta and len(meta.get("content", "").strip()) > 40:
                ev["description"] = meta["content"].strip()[:1000]
    return evenements


# ---------------------------------------------------------------------------
# Sources ajoutées en décembre 2026 : Eurométropole (agenda concerts de la
# ville), Péniche Mécanique (réactivée), Phare Citadelle, Maillon, Musée
# Würth, Kalt, Les Savons d'Hélène et Miro Festival.
# ---------------------------------------------------------------------------

# Phare Citadelle (plugin type The Events Calendar) écrit ses dates en
# anglais ('Nov 27 2026') : table locale, complémentaire de MOIS_FR.
MOIS_EN = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Filtre des cartes Maillon : le paramètre ?cat=7 du site est ignoré, on ne
# garde que ce qui ressemble à un concert / DJ set.
MOTIF_MUSICAL = re.compile(
    r"concert|dj\s?set|\bdj\b|musique|electro|électro|jazz|hip.?hop|rock"
    r"|techno|clubbing|\blive\b|chanson|\bpop\b|\bfolk\b|metal|\brap\b"
    r"|soul|funk|r&b|reggae|fusion|club", re.I)


def _texte_autour(el, limite: int = 10) -> tuple[list[str], list[str]]:
    """Lignes de texte autour d'un élément (précédentes puis suivantes).

    Les cartes server-rendered (Eurométropole, Péniche, Maillon) ne sont pas
    toujours des conteneurs HTML propres : on lit les frères voisins jusqu'à
    la limite, en s'arrêtant aux titres (frontières de cartes)."""
    avant, frere = [], el.previous_sibling
    while frere is not None and len(avant) < limite:
        if isinstance(frere, Tag) and frere.name in ("h1", "h2", "h3", "h4"):
            break
        t = frere.get_text(" ", strip=True) if isinstance(frere, Tag) \
            else str(frere).strip()
        if t:
            avant.insert(0, t)
        frere = frere.previous_sibling
    apres, frere = [], el.next_sibling
    while frere is not None and len(apres) < limite:
        if isinstance(frere, Tag) and frere.name in ("h1", "h2", "h3", "h4"):
            break
        t = frere.get_text(" ", strip=True) if isinstance(frere, Tag) \
            else str(frere).strip()
        if t:
            apres.append(t)
        frere = frere.next_sibling
    return avant, apres


def _strasbourg_api_headers(cfg: dict) -> dict:
    """En-têtes de l'API strasbourg.eu : Authorization Basic encodé depuis le
    compte utilisateur (api_utilisateur / api_mot_de_passe dans la config),
    cf. documentation https://strasbourgeurometropole.github.io/slate/."""
    brut = f"{cfg.get('api_utilisateur', '')}:{cfg.get('api_mot_de_passe', '')}"
    return {**HEADERS, "Authorization": "Basic " + base64.b64encode(brut.encode()).decode()}


def _agenda_strasbourg_api(url: str, cfg: dict):
    """GET authentifié d'un endpoint JSON de l'API strasbourg.eu.
    L'API répond parfois 200 avec {'error': 'not authorized'} au lieu d'une
    liste : on lève l'erreur avec le corps de la réponse pour qu'il apparaisse
    dans les logs du run (sinon le repli HTML masque la vraie cause)."""
    reponse = requests.get(url, headers=_strasbourg_api_headers(cfg), timeout=60)
    if reponse.status_code != 200:
        raise requests.RequestException(
            f"HTTP {reponse.status_code} sur {url} : {reponse.text[:200]}")
    donnees = reponse.json()
    if not isinstance(donnees, list):
        raise requests.RequestException(
            f"réponse inattendue de {url} : {str(donnees)[:200]}")
    return donnees


def _heures_strasbourg(detail: str) -> tuple[str, str]:
    """'De 20h00 à 22h00', 'De 16 à 18h', 'À 20h30', '20h' -> ('20:00',
    '22:00') / ('16:00', '18:00') / ('20:30', '') / ('20:00', '')."""
    detail = (detail or "").strip()
    m = re.search(r"(\d{1,2})(?:\s*[h:]\s*(\d{2}))?\s*(?:à|a)\s*"
                  r"(\d{1,2})\s*[h:]\s*(\d{2})?", detail, re.I)
    if m:
        return (f"{int(m.group(1)):02d}:{m.group(2) or '00'}",
                f"{int(m.group(3)):02d}:{m.group(4) or '00'}")
    m = re.search(r"(\d{1,2})\s*[h:]\s*(\d{2})?", detail)
    if m:
        return (f"{int(m.group(1)):02d}:{m.group(2) or '00'}", "")
    return "", ""


def _fiche_strasbourg_billetterie_tarifs(brut: str, url_fiche: str) -> tuple[str, str]:
    """(billetterie, tarifs) lus sur la fiche HTML d'un événement
    strasbourg.eu : lien a.btn-billeterie (themisweb...) et bloc
    div.text-styles 'Tarifs' ('De 6€ à 62€'). L'API officielle ne fournit
    ni l'un ni l'autre : on relit donc la fiche (mode hybride)."""
    url_bil, prix = "", ""
    if not brut:
        return url_bil, prix
    fiche = BeautifulSoup(brut, "html.parser")
    a_bil = fiche.select_one("a.btn-billeterie[href]")
    if a_bil is not None:
        url_bil = urljoin(url_fiche, a_bil["href"])
    for bloc in fiche.select("div.text-styles"):
        h3_b = bloc.find("h3")
        if h3_b is not None and normaliser(h3_b.get_text()) == "tarifs":
            p_b = _prix_fiche(bloc.get_text(" ", strip=True))
            if p_b:
                prix = p_b
            break
    return url_bil, prix


def scraper_strasbourg(nom: str = "Eurométropole") -> list[dict]:
    """Agenda concerts de la ville et de l'Eurométropole de Strasbourg via
    l'API OFFICIELLE strasbourg.eu (https://strasbourgeurometropole.github.io/
    slate/) : get-events renvoie le JSON complet de l'agenda (titres,
    descriptions, périodes avec horaires détaillés, lieux, prix, images),
    authentification Basic par compte utilisateur strasbourg.eu gratuit
    (api_utilisateur / api_mot_de_passe dans la config). Plus de 17 pages
    HTML à parser ni de fiches à relire.
    Filtre concerts/musique : l'API renvoie TOUS les événements de
    l'Eurométropole (théâtre, expositions...) et ses types/thèmes sont des
    identifiants numériques. On charge donc une seule fois get-types et
    get-themes, on garde les libellés musicaux, et sinon la détection de
    catégorie sur le titre/description décide.
    Une période par séance : periods[] donne startDate (ISO) et timeDetail
    ('De 20h00 à 22h00') -> heure de début ET de fin, UNE LIGNE PAR SÉANCE.
    Le prix vient de freeEntry ('Gratuit') ou du champ price (passé à
    _prix_fiche). Le crédit photo arrive dans imageCopyright, séparé de la
    description : plus de symboles moches.
    Repli : si l'API échoue (authentification, indisponibilité), l'ancien
    parseur HTML (_scraper_strasbourg_html) prend le relais."""
    cfg = SOURCES[nom]
    base_api = "https://www.strasbourg.eu/api/jsonws/agenda.event"
    try:
        evenements_bruts = _agenda_strasbourg_api(f"{base_api}/get-events", cfg)
        types_api = _agenda_strasbourg_api(f"{base_api}/get-types", cfg)
        themes_api = _agenda_strasbourg_api(f"{base_api}/get-themes", cfg)
    except Exception as e:  # noqa: BLE001 : n'importe quelle erreur -> repli
        print(f"[{nom}] API strasbourg.eu indisponible ({e}) : repli HTML")
        return _scraper_strasbourg_html(nom)
    ids_musique = {str(c.get("id")) for c in list(types_api) + list(themes_api)
                   if re.search(r"musique|concert|jazz|chanson|op[ée]ra|rock|"
                                r"rap|[ée]lectro|pop|metal|festival",
                                ((c.get("name") or {}).get("fr_FR") or ""), re.I)}
    cartes = []
    for ev in evenements_bruts:
        titre = nettoyer_html((ev.get("title") or {}).get("fr_FR", ""))
        if not titre:
            continue
        description = nettoyer_html(
            (ev.get("description") or {}).get("fr_FR", ""))[:1000]
        types_ev = {str(t) for t in ev.get("types") or []} | {
            str(t) for t in ev.get("themes") or []}
        categorie = detecter_categorie(f"{titre} {description}")
        if not (types_ev & ids_musique or categorie):
            continue  # théâtre, exposition, marché... : pas un concert
        lieu_p = ev.get("place") or {}
        ville = nettoyer_html(lieu_p.get("city", "") or "")
        lieu = {"lieu": nettoyer_html((lieu_p.get("name") or {}).get("fr_FR", "")),
                "ville": (f"{ville}, France" if ville else cfg.get("ville", "")),
                "dept": cfg.get("dept", "")}
        prix = ("Gratuit" if ev.get("freeEntry") in (1, "1", True)
                else _prix_fiche(nettoyer_html(
                    (ev.get("price") or {}).get("fr_FR", ""))))
        url_ev = ev.get("eventURL") or ""
        image = ev.get("imageURL") or ""
        statut = _statut_fiche(f"{titre} {description}")
        sessions = []
        for p_ in ev.get("periods") or []:
            try:
                d_s = date.fromisoformat((p_.get("startDate") or "")[:10])
            except ValueError:
                continue
            h_s, hf_s = _heures_strasbourg(
                (p_.get("timeDetail") or {}).get("fr_FR", ""))
            sessions.append((d_s, h_s, hf_s))
        cartes.append({"titre": titre, "sessions": sessions, "prix": prix,
                       "categorie": categorie, "description": description,
                       "image": image, "statut": statut, "lieu": lieu,
                       "url": url_ev})
    # Mode hybride : l'API ne donne ni billetterie ni bloc tarifs, la fiche
    # HTML est relue pour ces deux champs seulement (a.btn-billeterie et
    # div.text-styles 'Tarifs').
    fiches = _fiches_parallele([c["url"] for c in cartes if c["url"]])
    vus = set()
    evenements = []
    for c in cartes:
        url_bil, prix_fiche = _fiche_strasbourg_billetterie_tarifs(
            fiches.get(c["url"], ""), c["url"])
        prix = prix_fiche or c["prix"]
        for d_s, h_s, hf_s in c["sessions"]:
            cle = (d_s.isoformat(), h_s, normaliser(c["titre"]))
            if cle in vus:
                continue
            vus.add(cle)
            evenements.append(_evenement(
                nom, cfg, c["titre"], c["titre"], d_s, h_s,
                categorie=c["categorie"], heure_fin=hf_s, prix=prix,
                description=c["description"], image=c["image"],
                statut=c["statut"], lieu=c["lieu"], url_evenement=c["url"],
                url_billetterie=url_bil or c["url"]))
    return evenements


def scraper_schiltigheim(nom: str = "Schiltigheim") -> list[dict]:
    """Billetterie municipale de Schiltigheim (Cheval Blanc...), via son API
    JSON officielle (révélée par le HAR du 14/12) :
    /api/v2/shows?offset=N&limit=10&next=1&ids_agenda=0&ids_category=31
    (31 = Musique), pagination par offset jusqu'à une page vide.
    Chaque show : edito.title = artiste, edito.sub_title (Solo...),
    sessions[] avec start_date (timestamp unix, Europe/Paris),
    location.title/city, picture.url, categories (sous-genres 'Chanson
    française'...), infos_status.additionnals ('Bientôt complet !').
    Lien public : https://billetterie.ville-schiltigheim.fr/agenda/{slug}
    (aussi la billetterie). Pas de prix dans le listing (session.prices vide) :
    laissé vide. Une ligne par séance."""
    cfg = SOURCES[nom]
    base = cfg["url"].rstrip("/")
    paris = ZoneInfo("Europe/Paris")
    # L'API Sonic exige les en-têtes du navigateur (HAR du 14/12/2026) :
    # sans eux elle répond 401 Unauthorized. 'sonic-tickets-app-home' vaut
    # littéralement '[object Object]' (bug JS du site reproduit tel quel),
    # la clé X-Cache-Control-Key est statique par site (dans la config,
    # à re-extraire d'un nouveau HAR F12 si le site est redéployé).
    en_tetes = {
        **HEADERS,
        "Referer": f"{base}/agenda?id_categ=31",
        "Accept-Language": "fr",
        "Sonic-Tickets-App-Home": "[object Object]",
        "X-Cache-Control-Key": cfg.get("cle_cache", ""),
    }
    evenements, vus = [], set()
    offset = 0
    while offset < 300:  # garde-fou : 30 pages de 10
        url = (f"{base}/api/v2/shows?offset={offset}&limit=10"
               f"&next=1&ids_agenda=0&ids_category=31")
        try:
            reponse = requests.get(url, headers=en_tetes, timeout=30)
            reponse.raise_for_status()
            shows = json.loads(reponse.text).get("data") or []
        except Exception as e:  # noqa: BLE001 : source muette mais journalisée
            print(f"[{nom}] API inaccessible à l'offset {offset} : {e}")
            break
        if not shows:
            break
        offset += len(shows)
        for show in shows:
            titre = nettoyer_html((show.get("edito") or {}).get("title", ""))
            if not titre:
                continue
            sous_titre = nettoyer_html(
                (show.get("edito") or {}).get("sub_title") or "")
            loc = show.get("location") or {}
            slug = show.get("slug") or ""
            url_ev = f"{base}/agenda/{slug}" if slug else base
            image = (show.get("picture") or {}).get("url", "") or ""
            cats = " ".join(c.get("category_name", "")
                            for c in show.get("categories") or [])
            statut = ""
            for a_ in ((show.get("infos_status") or {}).get("additionnals")
                       or []):
                if a_.get("key") == "almost_full":
                    statut = "Bientôt complet"
            for sess in show.get("sessions") or []:
                ts = sess.get("start_date") or 0
                if not ts:
                    continue
                d_paris = datetime.fromtimestamp(ts, paris)
                d_ev = d_paris.date()
                heure = d_paris.strftime("%H:%M")
                cle = (d_ev.isoformat(), heure, normaliser(titre))
                if cle in vus:
                    continue  # séance déjà créée par une autre carte
                vus.add(cle)
                evenements.append(_evenement(
                    nom, cfg, titre, titre, d_ev, heure,
                    categorie=detecter_categorie(f"{titre} {cats}"),
                    prix="", image=image, statut=statut,
                    description=sous_titre,
                    lieu={"lieu": nettoyer_html(loc.get("title", "")),
                          "ville": (f"{nettoyer_html(loc.get('city', ''))}, "
                                    f"France" if loc.get("city") else
                                    cfg.get("ville", "")),
                          "dept": cfg.get("dept", "")},
                    url_evenement=url_ev, url_billetterie=url_ev))
    return evenements


@_avec_relais_si_vide
def scraper_shotgun(nom: str = "Shotgun") -> list[dict]:
    """Plateforme de billetterie shotgun.live (Le Rafiot, Studio Saglio,
    Aedaen Speakeasy, festivals et tournées alsaciens).
    PAS d'API JSON exploitable : le site est du Next.js et la liste des
    événements est DÉJÀ dans le HTML du GET direct, sous forme de flux
    « RSC flight » (JSON échappé, révélé par les HAR du 14/12). Chaque
    carte d'événement commence par {"href":"/events/<slug>","prefetch" ;
    à l'intérieur : titre ('line-clamp-2 ... font-bold","children":...'),
    salle ('text-ellipsis whitespace-nowrap","children":...' ou la ville
    'Strasbourg, France 🇫🇷' quand la carte n'a pas de salle), date ISO UTC
    ('time",null,{"dateTime":...') = début (2e dateTime = fin des
    festivals pluridays), prix ('"price":6.61') et sous-genres (pastilles
    uppercase 'Techno', 'Hard Techno'...). Pagination ?page=N : on arrête
    dès qu'une page n'apporte plus aucun événement nouveau. Un même slug
    apparaît plusieurs fois dans le flux (HTML + chunks) : dédoublonné.
    Le lien public / billetterie se déduit du slug :
    https://shotgun.live/fr/events/{slug}."""
    cfg = SOURCES[nom]
    base = cfg["url"].rstrip("/")
    paris = ZoneInfo("Europe/Paris")
    evenements, vus = [], set()
    vus_slugs = set()
    max_pages = int(cfg.get("max_pages", 8))
    for page in range(1, max_pages + 1):
        url = base if page == 1 else f"{base}?page={page}"
        try:
            page_html = http_get(url)
        except Exception as e:  # noqa: BLE001 : source muette mais journalisée
            # 429 = limite de requêtes du site (vu au run du 15/12) : on
            # attend et on retente une fois avant d'abandonner.
            if "429" in str(e):
                print(f"[{nom}] page {page} : limite de requêtes (429), "
                      f"nouvel essai dans 30 s.")
                time.sleep(30)
                try:
                    page_html = http_get(url)
                except Exception as e2:  # noqa: BLE001
                    print(f"[{nom}] page {page} toujours inaccessible : "
                          f"{e2}")
                    break
            else:
                print(f"[{nom}] page {page} inaccessible : {e}")
                break
        # Le flux RSC est embarqué dans le HTML avec les guillemets échappés
        # (\" au lieu de ") : on déséchappe pour réutiliser un seul jeu de
        # motifs, identiques à ceux du flux .rsc brut.
        cru = page_html.replace('\\"', '"')
        # Gardes-fous : un GET direct vidé (mur de cookies, redirection)
        # ne contient aucune carte -> on s'arrête proprement.
        slugs = re.findall(r'\{"href":"/events/([a-z0-9-]+)","prefetch"', cru)
        slugs = [s for s in slugs if s not in vus_slugs]
        if not slugs:
            break
        nouveaux = 0
        # Découpage : entre occurrences COMPLÈTES du motif de carte. Le
        # motif nu '{"href":"/events/' traîne ailleurs dans le flux
        # (liens internes) et couperait les cartes en deux.
        matches = list(re.finditer(
            r'\{"href":"/events/([a-z0-9-]+)","prefetch"', cru))
        for i, m in enumerate(matches):
            slug = m.group(1)
            if slug in vus_slugs:
                continue
            vus_slugs.add(slug)
            fin = matches[i + 1].start() if i + 1 < len(matches) \
                else min(m.start() + 5000, len(cru))
            morceau = cru[m.start():fin]
            m_titre = re.search(
                r'line-clamp-2 text-lg leading-tight font-bold",'
                r'"children":"([^"]+)"', morceau)
            m_date = re.search(r'time",null,\{"dateTime":"([^"]+)"', morceau)
            if not (m_titre and m_date):
                continue  # carte tronquée ou sans date
            titre = nettoyer_html(m_titre.group(1))
            try:
                d_utc = datetime.fromisoformat(
                    m_date.group(1).replace("Z", "+00:00"))
                d_paris = d_utc.astimezone(paris)
            except ValueError:
                continue
            d_ev, heure = d_paris.date(), d_paris.strftime("%H:%M")
            cle = (d_ev.isoformat(), heure, normaliser(titre))
            if cle in vus:
                continue
            vus.add(cle)
            nouveaux += 1
            # Salle : le premier 'whitespace-nowrap' APRÈS le titre ; sur la
            # page ville il vaut parfois 'Strasbourg, France 🇫🇷' (pas de
            # salle) -> lieu par défaut de la config.
            m_salle = re.search(
                r'text-ellipsis whitespace-nowrap","children":"([^"]+)"',
                morceau)
            salle = nettoyer_html(m_salle.group(1)) if m_salle else ""
            if ", France" in salle:  # affichage ville, pas de salle
                salle = ""
            # Sous-genres : pastilles uppercase de la carte.
            genres = " ".join(re.findall(
                r'text-2xs h-6","children":"([^"]+)"', morceau))
            # Prix : '"price":6.61' (EUR implicite) -> via _prix_fiche pour
            # la mise en forme ('6,61 €', 'Gratuit' si 0).
            m_prix = re.search(r'"price":([0-9.]+)', morceau)
            prix = _prix_fiche(f"{m_prix.group(1)} €") if m_prix else ""
            url_ev = f"https://shotgun.live/fr/events/{slug}"
            evenements.append(_evenement(
                nom, cfg, titre, titre, d_ev, heure,
                categorie=detecter_categorie(f"{titre} {genres}"),
                prix=prix,
                statut="",
                lieu={"lieu": salle, "ville": cfg.get("ville", ""),
                      "dept": cfg.get("dept", "")},
                url_evenement=url_ev, url_billetterie=url_ev))
        if not nouveaux:
            break  # page déjà connue : plus rien de nouveau au-delà
    return evenements


def _scraper_strasbourg_html(nom: str = "Eurométropole") -> list[dict]:
    """REPLI HTML (si l'API strasbourg.eu n'est pas autorisée ou en panne).
    Agenda concerts de la ville et de l'Eurométropole de Strasbourg
    (https://culture.strasbourg.eu/agenda/concerts/) : WordPress
    server-rendered, 30 cartes par page, 17 pages (~505 événements).
    Pagination /page/N/ (le paramètre ?page=N est ignoré par le site).
    Beaucoup de doublons avec les autres sources : c'est voulu, le pipeline
    les fusionne. Le listing ne donne que le minimum ('Le 13 décembre',
    'À 16h00' optionnel, titre h3, 'Lieu - Ville', 'Gratuit') : CHAQUE fiche
    est relue pour le reste, dont les symboles moches venaient de la lecture
    générique : sessions 'Dates et horaires' (li.item-row : 'vendredi 16
    avril 2027' + 'de 20h00 à 22h00', UNE LIGNE PAR SÉANCE), tarifs (bloc
    div.text-styles 'Tarifs' : 'De 6€ à 62€'), billetterie (a.btn-billeterie,
    themisweb.fr), description (paragraphes des autres blocs div.text-styles,
    sans le crédit photo), image (og:image), statut (Annulé/Reporté...)."""
    cfg = SOURCES[nom]
    base = "https://culture.strasbourg.eu/agenda/concerts/"
    cartes = []
    vus = set()
    for page in range(1, 18):
        url = base if page == 1 else f"{base}page/{page}/"
        soup = BeautifulSoup(http_get(url), "html.parser")
        titres = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
        if page == 1 and not titres:  # repli si le direct est filtré
            soup = BeautifulSoup(_get_rendu(url, r"concert"), "html.parser")
            titres = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
        for h3 in titres:
            titre = nettoyer_html(h3.get_text(" ", strip=True))
            if not titre:
                continue
            avant, apres = _texte_autour(h3)
            texte_avant, texte_apres = " ".join(avant), " ".join(apres)
            m = re.search(r"Le\s+(\d{1,2})(?:er)?\s+([A-Za-zéûà]+)",
                          texte_avant)
            mois = mois_depuis(m.group(2)) if m else None
            if not mois:
                continue
            jour = int(m.group(1))
            try:
                date_ev = date(annee_par_defaut(jour, mois), mois, jour)
            except ValueError:
                continue
            heure = ""
            mh = re.search(r"À\s+(\d{1,2})\s*h\s*(\d{2})?", texte_avant)
            if mh:
                heure = f"{int(mh.group(1)):02d}:{mh.group(2) or '00'}"
            # 'Église Saint Aloyse - Strasbourg' (parfois
            # 'Lieu - Strasbourg - Strasbourg') : première ligne suivante
            # contenant ' - '.
            lieu, ville = "", ""
            for ligne in apres:
                mm = re.search(r"(.+?)\s+-\s+(.+)", ligne)
                if mm and not re.search(r"gratuit|€|horaire", ligne, re.I):
                    parts = [p.strip() for p in ligne.split(" - ") if p.strip()]
                    lieu = parts[0]
                    ville = parts[-1] if len(parts) > 1 else ""
                    break
            prix = "Gratuit" if re.search(r"gratuit", texte_apres, re.I) else ""
            # Catégorie : la carte liste ses étiquettes ('Concert',
            # 'Musique', 'Jazz, blues'...) AVANT la date.
            cat_txt = ""
            for ligne in avant:
                if len(ligne) <= 40 and detecter_categorie(ligne):
                    cat_txt = ligne
                    break
            a = h3.find("a", href=True)
            if a is None:
                carte = h3.find_parent(["article", "li"]) or h3.parent
                a = carte.find("a", href=True) if isinstance(carte, Tag) else None
            url_ev = urljoin(url, a.get("href")) if a is not None else ""
            cle = (date_ev.isoformat(), heure, normaliser(titre))
            if cle in vus:
                continue
            vus.add(cle)
            cartes.append({"date": date_ev, "heure": heure, "titre": titre,
                           "lieu": lieu, "ville": ville, "prix": prix,
                           "cat": cat_txt, "url": url_ev})
    # Fiches : tarifs, billetterie, sessions multiples, description.
    fiches = _fiches_parallele([c["url"] for c in cartes if c["url"]])
    evenements = []
    for c in cartes:
        sessions = [(c["date"], c["heure"], "")]
        description, image, prix, url_bil, statut = "", "", c["prix"], "", ""
        brut = fiches.get(c["url"], "")
        if brut:
            fiche = BeautifulSoup(brut, "html.parser")
            # Sessions 'Dates et horaires' : 'vendredi 16 avril 2027' +
            # 'de 20h00 à 22h00' (par séance : une ligne chacune).
            lignes_sess = []
            for li in fiche.select("li.item-row"):
                lab = li.select_one("span.item-row__label")
                val = li.select_one("span.item-row__value")
                if lab is None or val is None:
                    continue
                ms = re.search(r"(\d{1,2})\s+([a-zéû]+)\s+20(\d\d)",
                               lab.get_text(" ", strip=True), re.I)
                if not ms:
                    continue
                mois_s = mois_depuis(ms.group(2))
                if not mois_s:
                    continue
                try:
                    d_s = date(int(ms.group(3)), mois_s, int(ms.group(1)))
                except ValueError:
                    continue
                h_s, hf_s = "", ""
                mv = re.search(r"(?:de\s*)?(\d{1,2})\s*h\s*(\d{2})?"
                               r"(?:\s*à\s*(\d{1,2})\s*h\s*(\d{2})?)?",
                               val.get_text(" ", strip=True), re.I)
                if mv:
                    h_s = f"{int(mv.group(1)):02d}:{mv.group(2) or '00'}"
                    if mv.group(3):
                        hf_s = f"{int(mv.group(3)):02d}:{mv.group(4) or '00'}"
                lignes_sess.append((d_s, h_s, hf_s))
            if lignes_sess:
                sessions = lignes_sess
            # Blocs div.text-styles : 'Tarifs' (prix), les autres donnent la
            # description par paragraphes (crédit photo exclu, il est dans
            # un button.credits__btn, pas dans le texte des <p>).
            paras = []
            for bloc in fiche.select("div.text-styles"):
                h3_b = bloc.find("h3")
                t_b = normaliser(h3_b.get_text()) if h3_b is not None else ""
                if t_b == "tarifs":
                    p_b = _prix_fiche(bloc.get_text(" ", strip=True))
                    if p_b:
                        prix = p_b
                    continue
                for p_b in bloc.find_all("p"):
                    t_p = nettoyer_html(p_b.get_text(" ", strip=True))
                    if len(t_p) > 20:
                        paras.append(t_p)
            if paras:
                description = " ".join(paras)[:1000]
            a_bil = fiche.select_one("a.btn-billeterie[href]")
            if a_bil is not None:
                url_bil = urljoin(c["url"], a_bil["href"])
            meta = fiche.find("meta", attrs={"property": "og:image"})
            if meta and meta.get("content"):
                image = urljoin(c["url"], meta["content"])
            statut = _statut_fiche(fiche.get_text(" ", strip=True))
        for date_ev, heure_ev, heure_fin_ev in sessions:
            cle = (date_ev.isoformat(), heure_ev, normaliser(c["titre"]))
            if cle in vus and len(sessions) > 1:
                continue  # séance déjà créée par une autre carte
            vus.add(cle)
            evenements.append(_evenement(
                nom, cfg, c["titre"], c["titre"], date_ev, heure_ev,
                categorie=detecter_categorie(c["cat"]),
                heure_fin=heure_fin_ev, prix=prix,
                description=description, image=image, statut=statut,
                lieu={"lieu": c["lieu"], "ville": c["ville"],
                      "dept": cfg.get("dept", "")},
                url_evenement=c["url"], url_billetterie=url_bil or c["url"]))
    return evenements


def scraper_peniche(nom: str = "Péniche Mécanique") -> list[dict]:
    """La Péniche Mécanique (https://penichemecanique.com/evenements/),
    réactivée : la page est désormais server-rendered et exploitable.
    Carte : 'BIENTÔT' + date 'jeu. 17 déc. 2026' + heure '20:00' (séparés
    depuis le 15/12 ; l'ancien format collé '202611:00' reste accepté via
    la recherche d'heure après la date), type+prix ('LiveCaisse du soir',
    'DJ 6€ / 8€', 'Gratuit > Réservation obligatoire'), titre (h3), liens
    'Billets' / 'Réserver' (billetterie) et 'Détails' (fiche événement).
    On lit le texte complet de la carte (parent article/li du h3) : tout
    est AVANT le titre. Seuls les types musicaux (DJ, Live, Concert, Club)
    sont gardés."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    h3s = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
    if not h3s:
        soup = BeautifulSoup(_get_rendu(cfg["url"], r"evenement|DJ|Live"),
                             "html.parser")
        h3s = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
    if not h3s:
        # Diagnostic : le site annonce des concerts (vérifié le 15/12), si
        # on n'en voit aucun c'est que la structure de la page a changé.
        print(f"[{nom}] aucune carte h3 trouvée (direct + navigateur) : "
              f"structure du site changée, à relire.")
    evenements, vus = [], set()
    for h3 in h3s:
        titre = nettoyer_html(h3.get_text(" ", strip=True))
        if not titre:
            continue
        # On ne dépend plus de _texte_autour (fenêtre de nœuds voisins, qui
        # rate la date avec la structure du 15/12) : on lit le texte COMPLET
        # de la carte. Date, heure, type et prix sont TOUJOURS placés AVANT
        # le titre dans la carte, on borne donc la recherche au texte qui
        # précède le titre (i_titre).
        carte = h3.find_parent(["article", "li"]) or h3.parent
        if not isinstance(carte, Tag):
            continue
        texte_carte = re.sub(r"\s+", " ", carte.get_text(" ", strip=True))
        i_titre = texte_carte.lower().find(titre.lower())
        zone_avant = texte_carte[:i_titre] if i_titre > 0 else texte_carte
        # Date 'jeu. 17 déc. 2026' (nouveau format, éléments séparés) :
        # l'heure, séparée ou collée, est recherchée juste après la date.
        m = re.search(r"(lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+"
                      r"([a-zéûôà]+)\.?\s+20(\d\d)",
                      sans_accents(zone_avant), re.I)
        if not m:
            continue
        mois = mois_depuis(m.group(3))
        if not mois:
            continue
        try:
            date_ev = date(2000 + int(m.group(4)), mois, int(m.group(2)))
        except ValueError:
            continue
        mh = re.search(r"(\d{1,2}):(\d{2})", zone_avant[m.end():])
        heure = f"{int(mh.group(1)):02d}:{mh.group(2)}" if mh else ""
        # Type + prix ('LiveCaisse du soir', 'DJ 6€ / 8€',
        # 'Humour8€/12€', 'Gratuit > Réservation obligatoire').
        mt = re.search(r"(DJ|Live|Humour|Concert|Club|Cin[ée]|Brunch|Atelier"
                       r"|Expo|Th[ée][âa]tre|Rencontre)", zone_avant)
        type_ev = mt.group(1) if mt else ""
        if type_ev and type_ev not in ("DJ", "Live", "Concert", "Club"):
            continue  # Humour, Expo... : hors périmètre musical
        prix = ""
        if mt:
            reste = zone_avant[mt.end():].strip()
            if re.search(r"€|gratuit|caisse|libre", reste, re.I):
                prix = reste[:40]
        url_ev, url_bil = "", ""
        if isinstance(carte, Tag):
            for a in carte.find_all("a", href=True):
                t = a.get_text(" ", strip=True).lower()
                if t.startswith("billets") or t.startswith("réserver") \
                        or t.startswith("reserver"):
                    url_bil = urljoin(cfg["url"], a.get("href"))
                elif t.startswith("détails") or t.startswith("details"):
                    url_ev = urljoin(cfg["url"], a.get("href"))
        cle = (date_ev.isoformat(), normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, heure,
            categorie=detecter_categorie(
                "electro" if type_ev == "DJ" else "concert"),
            prix=prix, url_evenement=url_ev, url_billetterie=url_bil))
    if not evenements and h3s:
        # Des cartes existent mais aucune n'a donné d'événement : on affiche
        # le texte autour de la première h3 pour voir ce qui a changé.
        exemple = h3s[0].find_parent(["article", "li"]) or h3s[0].parent
        extrait = exemple.get_text(" ", strip=True)[:200] \
            if isinstance(exemple, Tag) else "(pas de parent)"
        print(f"[{nom}] {len(h3s)} carte(s) h3 mais 0 événement extrait. "
              f"Extrait : {extrait}")
    return evenements


def scraper_phare_citadelle(nom: str = "Phare Citadelle") -> list[dict]:
    """Tiers-lieu Phare Citadelle (WordPress + plugin type The Events
    Calendar, page ?page_id=29). Aucun événement programmé au moment de
    l'ajout de la source : le parseur est prêt pour la remontée (liens
    /event/<slug>, datetime des <time> en priorité, dates 'Nov 27 2026'
    en MOIS_EN en repli). Il renvoie [] tant qu'il n'y a rien."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    for a in soup.find_all("a", href=re.compile(r"/event/[a-z0-9-]+/?")):
        carte = a.find_parent(["article", "li"]) or a.parent
        titre = nettoyer_html(a.get_text(" ", strip=True))
        if not titre:
            continue
        zone = carte.get_text(" ", strip=True) if isinstance(carte, Tag) \
            else ""
        date_ev, heure = None, ""
        t = carte.find("time") if isinstance(carte, Tag) else None
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?",
                      t.get("datetime") or "") if t is not None else None
        if m is None:
            m = re.search(
                r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                r"[a-z]*\.?\s+(\d{1,2}),?\s+(20\d\d)",
                sans_accents(zone), re.I)
            if m:
                date_ev = date(int(m.group(3)), MOIS_EN[m.group(1).lower()],
                               int(m.group(2)))
        else:
            date_ev = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if m.group(4):
                heure = f"{m.group(4)}:{m.group(5)}"
        if date_ev is None:
            continue
        cle = (date_ev.isoformat(), normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, heure,
            url_evenement=urljoin(cfg["url"], a.get("href"))))
    return evenements


def scraper_maillon(nom: str = "Maillon") -> list[dict]:
    """Maillon - Théâtre de l'Europe (https://maillon.eu/saison?cat=7) :
    listing server-rendered, lignes de dates multi-jours ('ve 18 + sa 19 +
    di 20 sept') puis titre (h3) puis sous-titre. Saison 26/27 : les mois
    sept-déc appartiennent à 2026, janv-juin à 2027 (calcul relatif à la
    saison en cours). Le paramètre cat=7 est ignoré par le site : on ne
    garde que les cartes à motif musical (concert, DJ set, jazz...). Peu
    de concerts finissent au Spot, mais on garde l'œil."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    h3s = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
    if not h3s:  # listing parfois chargé en JS : relais si le direct est vide
        soup = BeautifulSoup(_get_rendu(cfg["url"], r"saison|spectacle"),
                             "html.parser")
        h3s = [h for h in soup.find_all("h3") if h.get_text(strip=True)]
    aujourd_hui = date.today()
    saison = aujourd_hui.year if aujourd_hui.month >= 9 \
        else aujourd_hui.year - 1
    evenements, vus = [], set()
    for h3 in h3s:
        titre = nettoyer_html(h3.get_text(" ", strip=True))
        avant, apres = _texte_autour(h3)
        # Sous-titre : première ligne suivante non vide qui n'est pas un
        # lieu/horaire ('DJ Set', 'concert'...).
        sous_titre = apres[0] if apres else ""
        if not MOTIF_MUSICAL.search(f"{titre} {sous_titre}"):
            continue
        ligne_dates = ""
        for ligne in reversed(avant):
            if re.fullmatch(r"(?:[a-zéû\.]{2,4}\s*\d{1,2}\s*\+?\s*)+"
                            r"[a-zéû]+\.?", ligne.strip(), re.I):
                ligne_dates = ligne.strip()
                break
        if not ligne_dates:
            continue
        mois_txt = re.split(r"[\d\s+]+", ligne_dates)
        mois_txt = [m for m in mois_txt if m and not m.strip(". ").isdigit()]
        mois = mois_depuis(mois_txt[-1] if mois_txt else "")
        if not mois:
            continue
        annee = saison if mois >= 8 else saison + 1
        pairs = re.findall(r"[a-zéû]{2,3}\.?\s*(\d{1,2})", ligne_dates, re.I)
        for jour_txt in pairs:
            try:
                date_ev = date(annee, mois, int(jour_txt))
            except ValueError:
                continue
            cle = (date_ev.isoformat(), normaliser(titre))
            if cle in vus:
                continue
            vus.add(cle)
            a = h3.find("a", href=True) or h3.find_next("a", href=True)
            url_ev = urljoin(cfg["url"], a.get("href")) if a else ""
            evenements.append(_evenement(
                nom, cfg, titre, titre, date_ev, "",
                complement=sous_titre[:200], url_evenement=url_ev))
    return evenements


def scraper_musee_wurth(nom: str = "Musée Würth") -> list[dict]:
    """Musée Würth France Erstein (activités et événements) : site bloquant
    l'accès automatisé direct, on passe par le rendu navigateur/relais.
    Parseur écrit 'à l'aveugle' sur un gabarit WordPress générique (titres
    h2/h3, dates '12 mars' ou '12.03.2027') : à valider par un run
    'Tests source'. Les concerts portent la précision 'Auditorium' : on ne
    garde que les cartes contenant 'concert' ou 'auditorium'."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(
        _get_rendu(cfg["url"], r"concert|auditorium|evenement"), "html.parser")
    evenements, vus = [], set()
    for h in soup.find_all(["h2", "h3"]):
        titre = nettoyer_html(h.get_text(" ", strip=True))
        if not titre or len(titre) < 3:
            continue
        carte = h.find_parent(["article", "li"]) or h.parent
        texte = sans_accents(
            carte.get_text(" ", strip=True)) if isinstance(carte, Tag) else ""
        if not re.search(r"concert|auditorium", texte, re.I):
            continue
        date_ev, heure = None, ""
        m = re.search(r"(\d{1,2})\s+(janvier|fevrier|mars|avril|mai|juin"
                      r"|juillet|aout|septembre|octobre|novembre|decembre)"
                      r"\.?(?:\s+20(\d\d))?", texte, re.I)
        if m:
            jour, mois = int(m.group(1)), MOIS_FR[m.group(2).lower()]
            annee = 2000 + int(m.group(3)) if m.group(3) \
                else annee_par_defaut(jour, mois)
            date_ev = date(annee, mois, jour)
        else:
            m2 = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b", texte)
            if not m2:
                continue
            annee = int(m2.group(3))
            if annee < 100:
                annee += 2000
            date_ev = date(annee, int(m2.group(2)), int(m2.group(1)))
        mh = re.search(r"\b(\d{1,2})\s*h\s*(\d{2})?", texte)
        if mh:
            heure = f"{int(mh.group(1)):02d}:{mh.group(2) or '00'}"
        cle = (date_ev.isoformat(), normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        a = carte.find("a", href=True) if isinstance(carte, Tag) else None
        url_ev = a.get("href") if a is not None else ""
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, heure,
            salle="Auditorium",
            url_evenement=urljoin(cfg["url"], url_ev) if url_ev else ""))
    return evenements


def scraper_kalt(nom: str = "Kalt") -> list[dict]:
    """Le Kalt, club électro/techno strasbourgeois
    (https://www.k-alt.com/events, Wix) : cartes 'JJ.MM' + '1st floor'
    (artistes 'A | B | C') + '2nd floor' (artistes) + lien 'En savoir +'.
    Pas d'heure annoncée (ouverture 23h-7h) : heure vide. Le rendu
    duplique les cartes (carrousel) : déduplication par (date, titre),
    le lien 'En savoir +' est pris sur la première occurrence."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    texte = sans_accents(soup.get_text("\n", strip=True))
    blocs = re.findall(r"(\d{1,2}\.\d{1,2})\b(.*?)(?=\d{1,2}\.\d{1,2}\b|\Z)",
                       texte, re.S)
    liens = [a for a in soup.find_all("a", string=re.compile("savoir", re.I))]
    evenements, vus = [], set()
    occ = {}  # (date, titre) -> nb d'occurrences vues, pour le lien
    for numero, contenu in blocs:
        mfloor = re.search(r"1st floor(.*?)(?:2nd floor(.*?))?(?:En savoir|$)",
                           contenu, re.S)
        if not mfloor:
            continue
        def artistes(bloc: str) -> str:
            lignes = [l.strip(" |") for l in bloc.strip().splitlines()]
            return " | ".join(l for l in lignes
                              if l and not re.search(r"en savoir", l, re.I))
        f1, f2 = artistes(mfloor.group(1)), artistes(mfloor.group(2) or "")
        if not f1:
            continue
        titre = f"{f1} + {f2}" if f2 else f1
        mj = re.match(r"(\d{1,2})\.(\d{1,2})", numero)
        try:
            date_ev = date(annee_par_defaut(int(mj.group(1)),
                                            int(mj.group(2))),
                           int(mj.group(2)), int(mj.group(1)))
        except ValueError:
            continue
        cle = (date_ev.isoformat(), normaliser(titre))
        idx = occ.get(cle, 0)
        occ[cle] = idx + 1
        url_ev = ""
        if idx < len(liens) and liens[idx].get("href"):
            url_ev = urljoin(cfg["url"], liens[idx].get("href"))
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, "", categorie="Neon",
            prix="18 €",  # entrée toujours 18 € sauf mention contraire
            url_evenement=url_ev))
    # Fiches /event/JJ-MM : vraie liste d'artistes (h1 class 'heading-8',
    # un par artiste) et descriptions (p class 'paragraph') : le titre du
    # listing ('1st floor'/'2nd floor') n'est qu'un appercu.
    fiches = _fiches_parallele([ev["url_evenement"] for ev in evenements
                                if ev.get("url_evenement")])
    for ev in evenements:
        brut = fiches.get(ev.get("url_evenement") or "", "")
        if not brut:
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        noms = [nettoyer_html(h.get_text(" ", strip=True))
                for h in fiche.find_all("h1", class_=re.compile("heading-8"))]
        noms = [n for n in noms if n]
        if noms:
            ev["titre"] = noms[0]
            ev["artistes_brut"] = " + ".join(dict.fromkeys(noms))
        paras = [p.get_text(" ", strip=True)
                 for p in fiche.find_all("p", class_="paragraph")]
        paras = [p for p in paras if len(p) > 40]
        if paras and not ev.get("description"):
            ev["description"] = " ".join(paras)[:1000]
    return evenements


def scraper_savons_helene(nom: str = "Les Savons d'Hélène") -> list[dict]:
    """Bar à concerts strasbourgeois (site Wix). Les concerts ne sont pas
    annoncés sur le site : source minimale enregistrée, parseur vide pour
    l'instant (l'enregistrement garde la source dans la base et les
    contrôles de workflow)."""
    return []


def scraper_miro(nom: str = "Miro Festival") -> list[dict]:
    """Miro Festival d'Ostwald (Wix, dernière édition prévue en juin 2027).
    Pas encore de programmation ('Plus d'infos arrivent prochainement') :
    stub qui lira la section '#programmation' (titres + dates) dès qu'elle
    sera remplie ; renvoie [] aujourd'hui."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    ancre = soup.find(id=re.compile("programmation", re.I))
    zone = ancre if ancre is not None else soup
    for h in zone.find_all(["h2", "h3"]):
        titre = nettoyer_html(h.get_text(" ", strip=True))
        if not titre or len(titre) < 3:
            continue
        carte = h.find_parent(["article", "li", "div"]) or h.parent
        texte = sans_accents(
            carte.get_text(" ", strip=True)) if isinstance(carte, Tag) else ""
        m = re.search(r"(\d{1,2})\s+(janvier|fevrier|mars|avril|mai|juin"
                      r"|juillet|aout|septembre|octobre|novembre|decembre)"
                      r"\.?(?:\s+20(\d\d))?", texte, re.I)
        if not m:
            continue
        jour, mois = int(m.group(1)), MOIS_FR[m.group(2).lower()]
        annee = 2000 + int(m.group(3)) if m.group(3) \
            else annee_par_defaut(jour, mois)
        try:
            date_ev = date(annee, mois, jour)
        except ValueError:
            continue
        cle = (date_ev.isoformat(), normaliser(titre))
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, ""))
    return evenements


def collecter_toutes_sources() -> list[dict]:
    PARSEURS = {
        "laiterie": scraper_laiterie, "zenith": scraper_zenith,
        "grillen": scraper_grillen, "headbang": scraper_headbang,
        "maison_bleue": scraper_maison_bleue, "halle_verriere": scraper_halle_verriere,
        "eden": scraper_eden, "tanzmatten": scraper_tanzmatten,
        "molodoi": scraper_molodoi, "django": scraper_django,
        "noumatrouff": scraper_noumatrouff, "dominicains": scraper_dominicains,
        "pointdeau": scraper_pointdeau, "zone51": scraper_zone51,
        "marche_off": scraper_marche_off, "colmar": scraper_colmar,
        "illiade": scraper_illiade, "z7": scraper_z7,
        "pmc": scraper_pmc, "grenze": scraper_grenze, "chouc": scraper_chouc,
        "autrecanal": scraper_autrecanal, "gueulard": scraper_gueulard,
        "seeyousoon": scraper_seeyousoon, "labelln": scraper_labelln,
        "jazzdor": scraper_jazzdor, "bnu": scraper_bnu, "unistra": scraper_unistra,
        "strasbourg": scraper_strasbourg, "peniche": scraper_peniche,
        "phare": scraper_phare_citadelle, "maillon": scraper_maillon,
        "wurth": scraper_musee_wurth, "kalt": scraper_kalt,
        "savons": scraper_savons_helene, "miro": scraper_miro,
        "schiltigheim": scraper_schiltigheim, "shotgun": scraper_shotgun,
    }
    evenements = []
    # 6 sources en parallèle (le scraping est de la pure I/O) : la collecte
    # complète passe de ~13 min séquentielles à ~2-3 min. Au-delà de 6, on
    # risque des blocages côté sites (et leurs robots.txt).
    with ThreadPoolExecutor(max_workers=6) as pool:
        emplois = {}
        # Sites lourds D'ABORD (rendu navigateur + relais + fiches en série) :
        # ils démarrent pendant que les 6 threads sont libres ; les sites
        # rapides tournent derrière et rattrapent les lents en fin de course.
        lourds = {"Tanzmatten", "La Grenze", "Autre Canal", "Maison Bleue",
                  "See You Soon", "Headbang", "Eden Sausheim",
                  "Le Gueulard Plus", "Salle Europe Colmar",
                  # Nouvelles sources à rendu incertain ou bloqué :
                  "Maillon", "Le Kalt", "Musée Würth", "Phare Citadelle"}
        for nom_cfg in sorted(SOURCES, key=lambda n: n not in lourds):
            cfg = SOURCES[nom_cfg]
            parseur = PARSEURS.get(cfg.get("parseur", ""))
            if parseur:
                emplois[nom_cfg] = pool.submit(parseur, nom_cfg)
        for nom_cfg, emploi in emplois.items():
            try:
                trouves = emploi.result() or []  # None (parseur bugué) -> []
                print(f"[collecte] {nom_cfg} : {len(trouves)} événement(s).")
                if not trouves:
                    print(f"           ↳ 0 événement : site changé ou robot bloqué. "
                          f"Tester via le workflow 'Tests source'.")
                evenements += trouves
            except Exception as erreur:  # une salle en échec ne bloque pas les autres
                print(f"[collecte] {nom_cfg} : ÉCHEC ({erreur})")
                # Trace complète : sans elle, un message vague ('NoneType has
                # no len()') ne dit pas LA ligne en cause.
                traceback.print_exc()
    return evenements
