"""Parseurs des sites de salles. Chaque parseur renvoie une liste d'ÃvÃ©nements."""
import html
import json
import os
import queue
import re
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date

import requests
from bs4 import BeautifulSoup, NavigableString
from urllib.parse import quote, urljoin

from config import FESTIVELS_TITRES, LIEUX_CANONIQUES, SOURCES
from normalize import detecter_categorie, groupe_valide, normaliser, sans_accents, tete_affiche

MOIS_FR = {
    "janvier": 1, "janv": 1, "fevrier": 2, "fevr": 2, "mars": 3,
    "avril": 4, "avr": 4, "mai": 5, "juin": 6, "juillet": 7, "juil": 7,
    "aout": 8, "septembre": 9, "sept": 9, "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11, "decembre": 12, "dec": 12,
}

# User-Agent de navigateur : plusieurs salles filtrent les robots par UA et
# renvoient alors une page 200 sans contenu (0 Ã©vÃ©nement, sans erreur).
# 'From' garde une trace polie du robot pour les webmasters.
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "fr-FR,fr;q=0.9",
    "From": "lespot.musique@gmail.com",
}


def http_get(url: str, essais: int = 2) -> str:
    """GET avec relance (1s) : un timeout isolÃ© ne tue plus la source.
    Timeout court : 30 s sur chaque fiche injoignable faisaient durer
    l'enrichissement des 300+ fiches plus de 10 minutes. Plafond de 10 Mo :
    une rÃ©ponse gÃ©ante (relais en crise, fichier dÃ©tournÃ©...) est tronquÃ©e
    au lieu de saturer la mÃ©moire du runner et tuer toute la collecte."""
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
                    raise requests.RequestException(f"rÃ©ponse > 10 Mo : {url}")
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
    """Mois dans un fragment de date, majuscules et point tolÃ©rÃ©s ('DÃ©c', 'Avril')."""
    return MOIS_FR.get(sans_accents(texte or "").rstrip(".").lower())


def nettoyer_html(texte: str) -> str:
    """DÃ©code les entitÃ©s HTML ('&rsquo;' -> apostrophe, '&#8211;' -> tiret),
    retire les balises et resserre les espaces (les titres multi-artistes de
    certains sites arrivent avec des dizaines d'espaces par sÃ©parateur)."""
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
    """(lignes avant, lignes aprÃ¨s) l'Ã©lÃ©ment, les plus proches d'abord.

    Les bornes (Ã©lÃ©ments) empÃªchent d'empiÃ©ter sur la carte voisine : sans
    elles, un statut 'AnnulÃ©' migrait vers les Ã©vÃ©nements suivants (ZÃ©nith).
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
    """URL propre d'une image ('' pour icÃ´nes, logos, data:...)."""
    src = img.get("src") or img.get("data-src") or ""
    if not src or src.startswith(("data:", "blob:")) or src.endswith(".svg"):
        return ""
    if any(mot in src.lower() for mot in ("logo", "icone", "icon-", "banner", "avatar", "pixel")):
        return ""
    src = urljoin(url_page, src.strip())
    # '-350x524.jpg' -> '.jpg' : le nom nettoyÃ© porte les dimensions d'origine.
    return re.sub(r"-\d{2,4}x\d{2,4}(\.[a-z0-9]+)(?:\?.*)?$", r"\1", src, flags=re.IGNORECASE)


def mots_image(cfg: dict) -> set:
    """Mots repÃ¨res (ville, salle) pour repÃ©rer l'affiche de la date LOCALE
    dans les noms de fichiers ('...GCM_2027_Strasbourg-350x524.jpg')."""
    bases = {normaliser(cfg.get("ville", "").split(",")[0]), normaliser(cfg.get("lieu", ""))}
    return {m for m in bases | {w for p in bases for w in p.split()} if len(m) > 3}


def _img_preferee(candidates: list[str], mots=()) -> str:
    """Affiche de l'Ã©vÃ©nement local si son nom le laisse voir (ville/salle),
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
    """(image, lien) de la carte qui prÃ©cÃ¨de l'Ã©lÃ©ment titre."""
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
    """AnnÃ©e d'une date sans annÃ©e : cette annÃ©e si Ã  venir, sinon la suivante."""
    aujourdhui = date.today()
    return aujourdhui.year if (mois, jour) >= (aujourdhui.month, aujourdhui.day) else aujourdhui.year + 1


def lieu_canonique(texte: str, defaut: dict) -> dict:
    """Salle connue (config.LIEUX_CANONIQUES) dans un texte, sinon le dÃ©faut."""
    cle = sans_accents(texte or "").lower()
    for alias, (salle, ville, dept) in LIEUX_CANONIQUES.items():
        if sans_accents(alias).lower() in cle:
            return {"lieu": salle, "ville": ville, "departement": dept}
    return {"lieu": defaut.get("lieu", ""), "ville": defaut.get("ville", ""),
            "departement": defaut.get("dept", "")}


def _sans_concert_de(titre: str) -> str:
    """'Concert de Machin', "Concert d'Autre", 'Concert du Trio', 'Concert
    des Soeurs' -> 'Machin', 'Autre', ... Le prÃ©fixe ne dit rien sur
    l'affiche et polluait Groupes, l'empreinte de fusion et les pages
    artiste (MarchÃ© Off titre tous ses concerts ainsi) : gÃ©nÃ©ralisÃ© Ã 
    toutes les sources. 'Concert' seul n'est pas touchÃ© (jetÃ© ailleurs)."""
    m = re.match(r"^concert\s+(?:de|d'|du|des)\s+(.{2,})$", (titre or "").strip(), re.I)
    return m.group(1).strip() if m else titre


def _evenement(nom_source: str, cfg: dict, titre: str, artistes_brut: str, date_ev,
               heure: str, categorie: str = "", genres: str = "", statut: str = "",
               complement: str = "", image: str = "", lieu: dict | None = None,
               url_billetterie: str = "", type_ev: str = "", prix: str = "",
               description: str = "", url_evenement: str = "",
               salle: str = "", heure_fin: str = "") -> dict:
    """Dictionnaire ÃvÃ©nement standard ; Festival si 'festi' dans le titre.
    Nettoyage global : entitÃ©s HTML dÃ©codÃ©es, heure normalisÃ©e ('19h30' ->
    '19:30'), catÃ©gorie dÃ©duite des genres/description si le site n'en donne pas."""
    ou = lieu or {"lieu": cfg["lieu"], "ville": cfg["ville"], "departement": cfg.get("dept", "")}
    # Canonisation GLOBALE des lieux : 'ZÃ©nith Europe' (See You Soon),
    # 'Zenith Strasbourg' (Label LN) et 'ZÃ©nith de Strasbourg Europe' (ZÃ©nith)
    # doivent donner la MÃME salle, sinon les doublons inter-sources ne se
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
    salle = nettoyer_html(salle)  # prÃ©cision du lieu ('AmphithÃ©Ã¢tre de Plein Air'...)
    heure = heure_normale(heure)
    # Heure de FIN quand le site la donne ('20:30 - 23:00') : colonne
    # sÃ©parÃ©e pour rÃ©utilisation des donnÃ©es. '23:59' d'une fin de soirÃ©e
    # n'est crÃ©dible que distincte du dÃ©but.
    heure_fin = heure_normale(heure_fin)
    if heure_fin and heure_fin == heure:
        heure_fin = ""
    # Prix : une seule Ã©criture pour la gratuitÃ© ('Gratos', 'EntrÃ©e Libre',
    # '0 â¬', 'Prix libre'... -> 'Gratuit'), quelle que soit la source.
    if prix and re.search(r"gratuit|gratos|entr[Ã©e]e\s+libre|prix\s+libre", prix, re.I):
        prix = "Gratuit"
    elif prix and re.fullmatch(r"0(?:[,.]0{1,2})?\s*â¬?", prix.strip()):
        prix = "Gratuit"
    if not categorie:
        categorie = detecter_categorie(f"{genres} {complement} {description}")
    if not type_ev:
        # 'fest' couvre 'festival', 'festi', 'FEST'... dans le titre OU les artistes.
        type_ev = "Festival" if "fest" in f"{titre} {artistes_brut}".lower() else "Concert"
    if type_ev != "Festival" and (any(f in titre.lower() for f in FESTIVELS_TITRES)
                                  or re.search(r"\bfests?\b|\bfestiv", titre, re.I)):
        type_ev = "Festival"  # 'Rock Your Brain Fest', '... Festival' mÃªme abrÃ©gÃ©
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
    """Premier tarif d'un texte de fiche ('Tarif plein 39 â¬', 'PrÃ©-ventes :
    25â¬', '24,5 â¬'...) -> '24,5 â¬'. Variantes de gratuitÃ© ('gratuit',
    'gratos', 'entrÃ©e libre', '0 â¬'...) -> 'Gratuit'. Sinon ''."""
    m_grat = re.search(r"gratuit|gratos|entr[Ã©e]e\s+libre|prix\s+libre", texte, re.I)
    m = (re.search(r"tarif[^\d\n]{0,30}(\d+(?:[.,]\d{1,2})?)\s*â¬", texte, re.I)
         or re.search(r"pr[Ã©e]-?vente\w*[^\d\n]{0,25}?(\d+(?:[.,]\d{1,2})?)\s*â¬", texte, re.I)
         or re.search(r"\b(\d+(?:[.,]\d{1,2})?)\s*â¬", texte))
    if m and m.group(1).replace(",", ".").rstrip("0").rstrip(".") in ("", "0"):
        return "Gratuit"  # '0 â¬'
    if m and (not m_grat or m.start() < m_grat.start()):
        return f"{m.group(1)} â¬"
    return "Gratuit" if m_grat else ""


# --- Rendu local (Playwright) -------------------------------------------------
# Un vrai navigateur Chromium tourne DANS le runner GitHub Actions (gratuit,
# open source, aucune API ni service externe) : il rend le JavaScript des
# sites qui vident leur GET direct. L'API Playwright ne se partage pas entre
# threads : un unique thread Â« rendeur Â» possÃ¨de le navigateur et traite une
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
                # Les agendas chargent leurs cartes en Ajax aprÃ¨s la page :
                # on lui laisse un petit dÃ©lai.
                page.wait_for_timeout(attente_ms)
                if cliques:
                    # Bouton 'En savoir plus' / 'Load more' qui charge la suite
                    # du listing en Ajax SANS changer d'URL : on clique jusqu'Ã 
                    # disparition (12 fois au plus, par sÃ©curitÃ©).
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
    (ordi perso sans Chromium) ou en Ã©chec : les relais prennent alors le
    relais. Avec `cliques` (expression rÃ©guliÃ¨re), on clique les boutons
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


_domaines_sans_relais: set[str] = set()  # secours Ã©chouÃ© 3 fois de suite : on ne rÃ©essaie plus
# 'seeyousoon.info' prÃ©-seedÃ© : fiches = coquille JavaScript en GET direct,
# l'enrichissement doit passer d'emblÃ©e par le navigateur.
_domaines_navigateur: set[str] = {"seeyousoon.info"}  # GET direct dÃ©jÃ  Ã©chouÃ© : pages suivantes -> navigateur/relais directement
# Domaines oÃ¹ le GET direct ne rend JAMAIS le contenu (agenda en JavaScript,
# rendu selon la langue du serveur) : navigateur direct, dÃ¨s le 1er appel.
# Le navigateur Playwright rend en fr-FR : Mapado ne mÃ©lange plus de pages
# anglaises (dates 'Wed, Feb 17, 2027') au listing franÃ§ais.
_DOMAINES_NAVIGATEUR_FORCE: set[str] = {"tanzmatten-billetterie.mapado.com"}
_echecs_secours: dict[str, int] = {}  # domaine -> Ã©checs totaux consÃ©cutifs
_dernier_relais = 0.0
_etat_fetch = threading.local()  # par thread : sauter le GET direct (2e essai)


def _rendu_secours(url: str, cliques: str = "") -> str:
    """HTML d'une page quand le GET direct est vidÃ© (mur de consentement,
    agenda en JavaScript, filtrage des robots). Voies essayÃ©es dans l'ordre :
    navigateur Chromium local (rend le JavaScript, gratuit, sans service
    externe), puis relais publics allorigins et codetabs (HTML brut, autres
    adresses IP). Chaque tentative est affichÃ©e pour diagnostiquer dans le
    log GitHub."""
    domaine = re.search(r"https?://([^/]+)/", url)
    if domaine and domaine.group(1) in _domaines_sans_relais:
        return ""
    # 1 : navigateur local, le seul qui rend le JavaScript.
    html_nav = _rendu_playwright(url, cliques=cliques)
    if html_nav and "<" in html_nav and len(html_nav) > 500:
        if domaine:
            # Le GET direct a Ã©chouÃ© sur ce domaine : les pages suivantes
            # iront directement au navigateur (gain de temps, moins de
            # requÃªtes inutiles aux sites qui ralentissent les robots).
            _domaines_navigateur.add(domaine.group(1))
            _echecs_secours[domaine.group(1)] = 0
        print(f" [fetch] navigateur a rendu {url}")
        return html_nav
    # Diagnostic : le navigateur a Ã©chouÃ© (timeout, page blanche) ou a rendu
    # une page trop courte ; on le dit dans le log avant de passer aux relais.
    if html_nav:
        print(f" [fetch] navigateur : rendu trop court pour {url} ({len(html_nav)} car.)")
    else:
        print(f" [fetch] navigateur : Ã©chec de rendu pour {url}")
    # 2 : relais HTTP publics, HTML brut. Ils dÃ©bloquent les murs de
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
        # Blacklist molle : 3 Ã©checs TOTAUX consÃ©cutifs pour un domaine,
        # pas un seul (un fiche lente ne doit pas couper tout un site).
        cle = domaine.group(1)
        _echecs_secours[cle] = _echecs_secours.get(cle, 0) + 1
        if _echecs_secours[cle] >= 3:
            _domaines_sans_relais.add(cle)
            print(f" [fetch] aucun secours n'a rÃ©ussi 3 fois de suite pour {cle} : "
                  "les autres pages de ce site ne rÃ©essaieront pas.")
    return ""


def _get_rendu(url: str, motif: str = "", cliques: str = "") -> str:
    """HTML d'une page : GET direct, puis navigateur local / relais publics si
    le contenu direct ne contient pas le motif attendu (page vide, mur,
    robot). Sans motif, le contenu direct n'est jamais suffisant (utilisÃ© par
    --dump). `cliques` : boutons 'En savoir plus' Ã  cliquer dans le
    navigateur (listings qui chargent la suite en Ajax)."""
    domaine = re.search(r"https?://([^/]+)/", url)
    if (getattr(_etat_fetch, "sans_direct", False)
            or (domaine and domaine.group(1) in (_domaines_navigateur
                                                 | _DOMAINES_NAVIGATEUR_FORCE))):
        return _rendu_secours(url, cliques)  # 2e essai ou domaine dÃ©jÃ  vu en Ã©chec : secours uniquement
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
    """Si un parseur ne trouve RIEN au premier passage (page directe vidÃ©e dont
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
        print(f" [fetch] {nom} : 0 Ã©vÃ©nement, nouvel essai complet via relais...")
        _etat_fetch.sans_direct = True
        try:
            return parseur(nom)
        finally:
            _etat_fetch.sans_direct = False
    return wrapper


def _fiches_parallele(urls: list[str], max_workers: int = 6, motif: str = "") -> dict[str, str]:
    """RÃ©cupÃ¨re plusieurs pages en parallÃ¨le (I/O pur) -> {url: html}, '' en
    Ã©chec. Six connexions par site au plus : chaque source tourne dÃ©jÃ  dans
    son propre thread, on ne dÃ©passe donc pas 6 requÃªtes simultanÃ©es par site.
    Avec un motif, chaque page est vÃ©rifiÃ©e et rendue par le navigateur local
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


# --- Enrichissement gÃ©nÃ©rique --------------------------------------------------
# Presque tous les sites dÃ©posent une description, une image et parfois les
# tarifs dans les mÃ©tadonnÃ©es OpenGraph de leur fiche d'Ã©vÃ©nement : on les lit
# quand le listing ne donne pas l'info. Les liens vers les plateformes de
# billetterie sont reconnus par domaine ou par texte du lien.

DOMAINES_BILLETTERIE = (
    "shotgun.live", "mapado.com", "billetweb", "weezevent.com", "digitick.com",
    "ticketmaster", "fnacspectacles", "billetreduc", "dice.fm", "seetickets",
    "uidlik", "helloasso", "billetlibre", "guichet.com",
)


def _liens_billetterie(soup, base: str) -> str:
    """Premier lien de billetterie d'une fiche (domaine connu, ou texte du
    lien du style 'RÃ©server' / 'Billetterie')."""
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        texte = a.get_text(" ", strip=True)
        if any(d in href for d in DOMAINES_BILLETTERIE):
            return href
        if re.search(r"billetterie|r[Ã©e]server|acheter|buy tickets|billet\b", texte, re.I):
            # Page billetterie GÃNÃRIQUE du site (le lien 'Billetterie' du
            # menu, ex. Label LN -> /billetterie.html) : elle ne porte aucune
            # info du concert, on ne la retient jamais.
            if re.search(r"/billetterie(\.html?)?/?$", re.sub(r"[?#].*$", "", href)):
                continue
            return href
    return ""


def _statut_fiche(texte: str) -> str:
    """Statut annoncÃ© sur une fiche : 'AnnulÃ©', 'ReportÃ©' ou 'Complet'.
    'Complet' n'est retenu qu'Ã  proximitÃ© de billets/places, pour Ã©viter les
    faux positifs ('programme complet')."""
    if re.search(r"\bannul[Ã©e]e?s?\b", texte, re.I):
        return "AnnulÃ©"
    # 'BientÃ´t complet' AVANT le test 'Complet' : sinon le mot 'complet'
    # tout court l'emportait (The Ocean au Grillen notÃ© Complet Ã  tort).
    if re.search(r"bient[Ã´o]t\s+complet", texte, re.I):
        return "BientÃ´t complet"
    # 'reportÃ©' avec accent obligatoire : 'Information report : les billets
    # du 10 novembre restent valables' (Label LN) n'est PAS un report.
    if re.search(r"\breport[Ã©e](?:e?s)?\b", texte, re.I):
        return "ReportÃ©"
    if re.search(r"((billet|place|ticket|entr[Ã©e]e)s?[^.]{0,60}\bcomplet|\bcomplet\b[^.]{0,60}(billet|place|ticket|entr[Ã©e]e)|[Ã©e]puis[Ã©e]e?|sold out)", texte, re.I):
        return "Complet"
    return ""


def _horaires_fiche(texte: str) -> tuple[str, str]:
    """(heure de dÃ©but, heure de fin) d'une fiche : '20h30', '20:30',
    '20 h 30', '20 : 00' (composants web sÃ©parÃ©s en spans). Ordre de
    prioritÃ© pour le DÃBUT : horaire prÃ¨s de 'dÃ©but/concert/spectacle',
    puis premier horaire isolÃ© HORS 'portes' (l'horaire des portes n'est
    pas celui du concert), puis 'portes 19h' en dernier recours. DurÃ©es
    ('durÃ©e 2h30') ignorÃ©es. La FIN est cherchÃ©e juste derriÃ¨re le dÃ©but
    ('20:30 - 23:00', 'de 20h Ã  23h', 'jusqu'Ã  23h59') : pris au-delÃ ,
    on capturerait l'horaire d'un autre bloc de la page."""
    texte = texte.lower()

    def horaires(motif: str, evite_portes: bool = False) -> tuple[str, str]:
        for m in re.finditer(motif, texte):
            if evite_portes and "porte" in texte[max(0, m.start() - 15):m.start()]:
                continue
            if "durÃ©e" in texte[max(0, m.start() - 10):m.start()]:
                continue
            h, mn = int(m.group(1)), int(m.group(2) or 0)
            if h > 23 or mn > 59:
                continue
            debut = heure_normale(f"{h}h{mn:02d}")
            # Fin : un 2e horaire dans les 30 caractÃ¨res qui suivent.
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

    t, f = horaires(r"(?:d[Ã©e]but|concert|spectacle|show)"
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
    """Wikidata : max ~1 requÃªte/s, politesse d'usage."""
    global _wd_dernier_appel
    attente = 0.7 - (time.time() - _wd_dernier_appel)
    if attente > 0:
        time.sleep(attente)
    _wd_dernier_appel = time.time()


def _texte_wd(valeur) -> str:
    """Champ de rÃ©sultat Wikidata rÃ©duit Ã  du texte : 'label' est une chaÃ®ne,
    'match' un DICT ({'text': ..., 'language': ...}), 'aliases' une LISTE de
    chaÃ®nes. Un .strip() direct sur l'un des deux derniers plante ('dict'
    object has no attribute 'strip'), d'oÃ¹ cette normalisation."""
    if isinstance(valeur, dict):
        valeur = valeur.get("text") or valeur.get("label") or ""
    if isinstance(valeur, list):
        valeur = " ".join(_texte_wd(v) for v in valeur)
    return valeur.strip() if isinstance(valeur, str) else ""


def genres_wikidata(artiste: str) -> list[str]:
    """Genres (styles) d'un artiste via Wikidata, base sous CC0 (domaine
    public : utilisable commercialement, contrairement aux tags MusicBrainz,
    sous licence NC). Recherche l'entitÃ© au nom de l'artiste puis lit sa
    propriÃ©tÃ© P136 'genre' -> libellÃ©s franÃ§ais. Cache par nom pour le run,
    [] en cas d'Ã©chec ou d'absence."""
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
        # Slimane' ne doit pas hÃ©riter des styles de 'Vitaa'. Sans entitÃ© au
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
    Le '&' seul n'est PAS un sÃ©parateur fiable (les noms de groupes en usent).
    Test Wikidata (CC0, mÃªmes requÃªtes que pour les styles) : scinde sur ' & '
    seulement si l'ensemble n'a pas d'entitÃ© musicale et que chaque moitiÃ© en
    a une. PlafonnÃ© Ã  10 titres par run (les requÃªtes Wikidata sont lentes)."""
    cibles = [ev for ev in evenements
              if " & " in (ev.get("titre") or "")
              and "+" not in ev["titre"]]
    for ev in cibles[:10]:
        titre = ev["titre"]
        parties = [p.strip() for p in titre.split(" & ") if p.strip()]
        if len(parties) != 2:
            continue
        if genres_wikidata(titre):
            continue  # l'ensemble existe (Mumford & Sons...) : pas de sÃ©paration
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
    """ComplÃ¨te description, visuel, prix, billetterie et statut depuis la
    fiche de chaque Ã©vÃ©nement quand le listing ne les donne pas. Ne touche
    jamais Ã  un champ dÃ©jÃ  rempli, et ne relit pas les fiches qui sont dÃ©jÃ 
    des liens de billetterie (plateformes externes)."""
    a_voir = [ev for ev in evenements
              if ev.get("url_evenement")
              and not any(d in ev["url_evenement"] for d in DOMAINES_BILLETTERIE)
              and (not ev.get("description") or not ev.get("prix")
                   or not ev.get("url_billetterie") or not ev.get("image")
                   or not ev.get("statut_billetterie") or not ev.get("heure"))]
    if not a_voir:
        return
    print(f"[fiches] complÃ©ment d'infos pour {len(a_voir)} Ã©vÃ©nement(s)...")
    # Domaines oÃ¹ le GET direct est mort (dÃ©jÃ  vus par les parseurs) : fiches
    # via navigateur local / relais ; les autres restent en GET direct.
    urls_direct, urls_secours = [], []
    for ev in a_voir:
        d = re.search(r"https?://([^/]+)/", ev["url_evenement"])
        (urls_secours if d and d.group(1) in _domaines_navigateur
         else urls_direct).append(ev["url_evenement"])
    htmls = _fiches_parallele(urls_direct, max_workers=6)
    if urls_secours:
        htmls.update(_fiches_parallele(urls_secours, max_workers=6, motif=r"<"))
    # Fiches restÃ©es vides (timeout, file navigateur partagÃ©e, relais en
    # surcharge) : une seconde passe, sinon ces Ã©vÃ©nements partent sans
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
            # Bloc descriptif explicite AVANT les mÃ©tadonnÃ©es : Galaxie
            # ('div.about-us__container__content'), fiches WooCommerce (Z7,
            # 'short-description'/'product-details') : le texte affichÃ© est
            # plus fiable que l'og:description, souvent tronquÃ© ou gÃ©nÃ©rique.
            bloc = (soup.find(id=re.compile(r"artdesc|description", re.I))
                    or soup.find(class_=re.compile(
                        r"about-us|short-description|product-details|event-details"
                        r"|event-description|container_description|css-146c3p1"
                        r"|field--name-field-texte", re.I)))
            if bloc is not None and 120 < len(bloc.get_text(" ", strip=True)):
                ev["description"] = bloc.get_text(" ", strip=True)[:1000]
        if not ev.get("description"):
            # JSON-LD : les fiches React/Next (Mapado/Tanzmatten, Z7...)
            # embarquent une description complÃ¨te cÃ´tÃ© serveur, alors que ni
            # le bloc explicite ni les mÃ©tadonnÃ©es n'en donnent.
            desc_ld = str(_ld_json(soup).get("description") or "").strip()
            if len(desc_ld) > 120:
                ev["description"] = desc_ld[:1000]
        if not ev.get("description"):
            meta = (soup.find("meta", attrs={"property": "og:description"})
                    or soup.find("meta", attrs={"name": "description"}))
            # Plancher de 40 caractÃ¨res : '(Sous rÃ©serve de modifications)'
            # (Z7) n'est pas une description.
            if meta and len(meta.get("content", "").strip()) > 40:
                ev["description"] = meta["content"].strip()[:1000]
        # Contenu principal de la page (main/article) : pour la description,
        # mais AUSSI pour heure/prix/statut/genres ci-dessous. Les menus et
        # blocs 'aussi au programme' annoncent des statuts d'AUTRES Ã©vÃ©nements
        # ('Complet', 'ReportÃ©' Ã  tort : ISHA & Limsa d'Aulnay au Noumatrouff,
        # faux statuts en cascade sur le rÃ©seau ZÃ©nith).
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
        # Genre affichÃ© sur la fiche en ligne courte ('Rap / Hip-Hop' au
        # Noumatrouff, 'Rock'...) : ligne de 30 caractÃ¨res au plus dont le
        # style est reconnu. Les lignes de menu/description longues sont
        # Ã©cartÃ©es d'elles-mÃªmes.
        if not ev.get("categorie") and principal is not None:
            for l_fiche in principal.get_text("\n", strip=True).split("\n"):
                if 0 < len(l_fiche) <= 30:
                    cat_fiche = detecter_categorie(l_fiche)
                    if cat_fiche:
                        ev["categorie"] = cat_fiche
                        break
        # Horaire : la Laiterie n'affiche que l'heure des PORTES sur son
        # listing -> l'horaire de la fiche (dÃ©but du concert) remplace.
        # La fiche peut aussi donner une fin ('20:30 - 23:00').
        if not ev.get("heure") or ev.get("source") == "Laiterie":
            h_fiche, f_fiche = _horaires_fiche(texte)
            if h_fiche:
                ev["heure"] = h_fiche
            if f_fiche and not ev.get("heure_fin"):
                ev["heure_fin"] = f_fiche
        if not ev.get("prix"):
            ev["prix"] = _prix_fiche(texte)
        if not ev.get("statut_billetterie"):
            ev["statut_billetterie"] = _statut_fiche(texte)
        if not ev.get("url_billetterie"):
            ev["url_billetterie"] = _liens_billetterie(soup, ev["url_evenement"])
        # Label LN : le titre vient du slug et porte le nom de la tournÃ©e
        # ('Bigflo Oli Karma Tour', 'Jeanne Nairi Tour') ; le <h1> de la
        # fiche porte le vrai nom ('BigFlo & Oli', 'Jeanne'). On prÃ©fÃ¨re le
        # h1 quand tous ses mots sont dÃ©jÃ  dans le titre : c'est ce qui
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
        # 'Ã propos' : nom de la section description des fiches ZÃ©nith, qui
        # fuyait en tÃªte de chaque description ('Ã propos Robert...').
        if ev.get("description"):
            ev["description"] = re.sub(r"^Ã \s*propos\s*:?\s*", "",
                                       ev["description"], flags=re.IGNORECASE).strip()
            # '(Sous rÃ©serve de modifications)' (Z7) et 'NumÃ©ro de licence :
            # PLATESV-...' (Mapado) ne sont pas de la description.
            ev["description"] = re.sub(
                r"\s*\(?\s*sous\s+r[Ã©e]serve\s+de\s+modifications\s*\)?\s*$", "",
                ev["description"], flags=re.IGNORECASE).strip()
            ev["description"] = re.sub(
                r"\s*Num[Ã©e]ro de licence\s*:.*$", "",
                ev["description"], flags=re.IGNORECASE).strip()
        # Image : dernier recours, une image de contenu au src parlant
        # (Label LN : images/images_spectacles/spectacle1438_detail.jpg).
        if not ev.get("image"):
            img_fiche = soup.find("img", src=re.compile(
                r"detail|spectacle|affiche|visuel|event", re.I))
            if img_fiche and img_fiche.get("src"):
                ev["image"] = urljoin(ev["url_evenement"], img_fiche["src"])
    # Duos 'A & B' : deux artistes distincts (Vitaa & Slimane) ou un seul
    # groupe (Mumford & Sons) ? Wikidata (CC0) tranche : on scinde seulement
    # si l'ensemble n'a aucune entitÃ© musicale et que CHAQUE moitiÃ© en a une.
    # Blindage : un imprÃ©vu Wikidata (champ au format inattendu) ne doit
    # JAMAIS tuer l'enrichissement, donc toute la collecte.
    try:
        separer_duos(evenements)
    except Exception as erreur:
        print(f" [enrichir] sÃ©paration des duos en Ã©chec ({erreur.__class__.__name__}"
              f" : {erreur}) : on continue sans.")
    # Styles manquants : Wikidata (CC0, utilisable commercialement) en dernier
    # recours, quand ni le listing ni la fiche n'en donnent. PlafonnÃ© Ã  25
    # artistes par run (1 requÃªte/s) pour ne pas allonger la collecte.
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
    print("[fiches] complÃ©ments terminÃ©s.")


def scraper_laiterie(nom: str = "Laiterie") -> list[dict]:
    """Chaque concert est un bloc <a href=".../la-laiterie/evenements/..."> avec
    TOUTE la fiche : affiche, 'Jeudi 21 janvier 2027 19h00', <h4>titre</h4>,
    <h5>+ parties</h5>, '#genres', salle. Pagination en /page/N/."""
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie/prix lus aprÃ¨s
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

            # Ligne date+heure COMPLÃTE ('... 2027 19h00') : la ligne courte
            # rÃ©pÃ©tÃ©e ('Jeudi 21 janvier') fait perdre les horaires.
            date_heure_brut = next(
                (l for l in lignes
                 if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b", l, re.I)
                 and re.search(r"\d{4}\s+\d{1,2}h\d{2}", l, re.I)), "")
            m = re.search(r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\s+(\d{4})\s+(\d{1,2})h(\d{2})"
                          r"(?:\s*[-â]\s*|\s+Ã \s+)?(?:(\d{1,2})h(\d{2}))?",
                          date_heure_brut, re.IGNORECASE)
            if not m or not (mois := mois_depuis(m.group(2))):
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            heure = f"{int(m.group(4)):02d}:{m.group(5)}"
            # La ligne peut porter un crÃ©neau ('20h00 - 23h00') : le 2e
            # horaire est la fin, pas le dÃ©but.
            heure_fin = (f"{int(m.group(6)):02d}:{m.group(7)}"
                         if m.group(6) else "")

            support_el = carte.find("h5")
            genres = next((l.lstrip("#").strip() for l in lignes if l.startswith("#")), "")
            statut = next(("Complet" if l.upper() == "COMPLET" else "AnnulÃ©"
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
    # Billetterie + prix : lus sur les fiches, rÃ©cupÃ©rÃ©es en parallÃ¨le
    # ('Acheter un billet' vers seetickets, bloc 'Tarif prÃ©vente 24,5 â¬').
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
            "Laiterie : 0 Ã©vÃ©nement parsÃ©. Tester 'python scraper/main.py --dump Laiterie'.")
    return evenements


def _festival_lineup(nom: str, cfg: dict, fest: dict) -> dict | None:
    """Line-up d'un festival hÃ©bergÃ© par la salle, lu sur le site du festival
    (ex. Heavy Week-End au ZÃ©nith de Nancy, absent de l'agenda ZÃ©nith qui
    n'y expose que des PASS de billetterie). UNE LIGNE UNIQUE par festival :
    titre du festival, date du premier jour, artistes regroupÃ©s par journÃ©e
    dans la description, tarif le plus bas de chaque passe dans le prix.
    Structure reconnue EN PRIORITÃ : classes du site du festival
    ('<div class="artist-same-day-date"><div class="artist-same-day-date-text">
    Vendredi 4</div></div>' puis '<h3 class="artist-same-day-name">HELLOWEEN</h3>')
    ; repli gÃ©nÃ©rique : libellÃ©s de journÃ©e en texte ('Jour 1', 'Vendredi 4
    juin') puis artistes en titres. La description vient de la fiche ZÃ©nith
    (fest['fiche'], JSON-LD puis 'Ã propos'/og:description)."""
    try:
        html = http_get(fest["url"])
    except requests.RequestException:
        return None
    if len(html) < 2000:
        return None
    soup = BeautifulSoup(html, "html.parser")
    jours: dict[str, list[str]] = {}
    noms_classe = soup.select(".artist-same-day-name")
    if noms_classe:
        # --- Structure classÃ©e du site du festival (Heavy Week-End) ---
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
                           r"\s+\d{1,2}\s+([a-zÃ©Ã»Ã´Ã ]+)", page_txt0)
        mois_txt = m_mois.group(2) if m_mois else ""
    else:
        # --- Repli gÃ©nÃ©rique : libellÃ©s de journÃ©e en texte, artistes en titres.
        mois_txt = ""
        jour_courant = ""
        for node in soup.find_all(string=True):
            texte = str(node).strip()
            if not texte:
                continue
            bas = texte.lower()
            m_jour = (re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)"
                               r"\s+(\d{1,2})(?:\s*([a-zÃ©Ã»Ã´Ã ]+))?", bas)
                      or re.match(r"^jour\s*\d+\b\s*(?:[a-zÃ©Ã»Ã´Ã ]+)?", bas))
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
            if len(texte) > 60 or not re.match(r"^[A-ZÃ-Ã0-9Â«\"'(]", texte):
                continue
            if texte not in jours[jour_courant]:
                jours[jour_courant].append(texte)
    if not jours:
        return None
    # Tarifs : sections 'Pass 3 jours' puis 'Pass 1 jour' (ou l'inverse) ;
    # dans chaque section on garde le montant LE PLUS BAS ('dÃ¨s ...').
    page_txt = re.sub(r"\s+", " ", soup.get_text(" ")).lower()
    passes: dict[str, float] = {}
    for m in re.finditer(r"pass(?:\s+(?:\d+|un|une|trois|\w+))*\s*jours?", page_txt):
        fin = re.search(r"pass(?:\s+(?:\d+|un|une|trois|\w+))*\s*jours?", page_txt[m.end():])
        borne = m.end() + (fin.start() if fin else len(page_txt))
        montants = [float(t.replace(",", ".")) for t in
                    re.findall(r"(\d+(?:[.,]\d{1,2})?)\s*â¬", page_txt[m.end():borne])]
        if montants:
            nom_passe = re.sub(r"\s+", " ", m.group(0)).strip()
            passes[nom_passe] = min(passes.get(nom_passe, 9e9), min(montants))
    prix = " ; ".join(f"{k.capitalize()} : dÃ¨s {v:g} â¬" for k, v in passes.items())
    # Date : premier jour reconnu ('Vendredi 4' -> 4), mois du libellÃ© ou du
    # contexte, annÃ©e dÃ©duite du titre du festival ('... 2027').
    premier = next(iter(jours), "")
    m_prem = re.search(r"(\d{1,2})", premier)
    mois = mois_depuis(mois_txt) if mois_txt else None
    annee_m = re.search(r"(20\d{2})", fest["titre"])
    if not m_prem or not mois or not annee_m:
        return None
    try:
        date_ev = date(int(annee_m.group(1)), mois, int(m_prem.group(1)))
    except ValueError:
        return None
    # Description : section 'Ã propos' de la fiche ZÃ©nith du festival
    # (JSON-LD puis og:description), complÃ©tÃ©e du line-up par journÃ©e.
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
    line_up = "Line-up : " + " | ".join(
        f"{j.capitalize()} : {', '.join(a for a in artistes[:12])}"
        for j, artistes in jours.items() if artistes)
    desc = f"{desc}\n{line_up}" if desc else line_up
    artistes_tous = " + ".join(a for artistes in jours.values() for a in artistes)
    ev = _evenement(nom, cfg, fest["titre"], artistes_tous or fest["titre"],
                    date_ev, "", categorie="", genres="Rock / Metal",
                    type_ev="Festival", prix=prix, description=desc,
                    url_billetterie=fest.get("billetterie", fest["url"]),
                    url_evenement=fest.get("fiche") or fest["url"])
    # Pas de relecture de fiche ZÃ©nith pour cette ligne : la billetterie
    # ZÃ©nith peut y afficher 'Complet' Ã  tort (le festival vend sur son site).
    ev["_festival"] = True
    return ev


def scraper_zenith(nom: str) -> list[dict]:
    """RÃ©seau ZÃ©nith (Strasbourg, Nancy, Galaxie, ArÃ¨nes de Metz).

    Chaque Ã©vÃ©nement apparaÃ®t deux fois (carte puis liste dÃ©taillÃ©e), fusionnÃ©es
    par (date, titre). Layout : badge AnnulÃ©? + affiche (lien /evenement/<slug>)
    / type / TITRE / date. Le badge est COLLÃ au lien de sa propre carte : on
    l'attribue via le slug de ce lien, jamais via une fenÃªtre de texte qui
    empiÃ©tait sur les cartes voisines (faux 'AnnulÃ©' de Disiz & Harry Potter).
    Statut fiabilisÃ© sur la fiche de chaque Ã©vÃ©nement sans badge : span
    'bl-he__session-status' ('AnnulÃ©', 'ReportÃ©'), prÃ©sent mÃªme quand la
    liste n'affiche rien (cas Eric Serra).
    """
    cfg = SOURCES[nom]
    mots = mots_image(cfg)
    # Les agendas du rÃ©seau sont paginÃ©s ('/evenements/page/2/') : on suit les
    # pages tant qu'elles rÃ©vÃ¨lent de nouveaux Ã©vÃ©nements (sinon 3 seulemnt).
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
            break  # page dÃ©jÃ  vue (fin de pagination, boucle du site...)
        slugs_vus |= slugs
    soup = BeautifulSoup("".join(htmls), "html.parser")
    types_ret = {t.lower() for t in cfg.get("types", ["Concert"])}
    TYPES = re.compile(
        r"^(ballet|cin[Ã©e][- ]concert|com[Ã©e]die musicale|concert.*|convention|danse"
        r"|festival|Ã©vÃ©nement|humour|one (?:man|woman) show|salon|spectacle(?: musical)?"
        r"|sport.*|thÃ©Ã¢tre)$", re.IGNORECASE)
    # slug -> titre de carte : le lien /evenement/<slug>/ porte l'affiche de la
    # carte, le titre suit immÃ©diatement.
    slug_titre, titre_lien = {}, {}
    for a in soup.find_all("a", href=re.compile(r"/evenement/[^/?#]+/?$")):
        if not a.find("img"):
            continue
        node = a.next_element
        while node is not None and getattr(node, "name", "") not in ("h2", "h3"):
            node = node.next_element
        if node is not None:
            titre = node.get_text(" ", strip=True)
            slug_titre[a["href"].rstrip("/").rsplit("/", 1)[-1]] = titre
            titre_lien[titre.lower()] = urljoin(cfg["url"], a["href"])
    # Badge 'AnnulÃ©'/'ReportÃ©' : dans le lien de la carte (badge avant l'affiche)
    # ou juste Ã  cÃ´tÃ© (liste dÃ©taillÃ©e) -> mÃªme slug dans les deux cas.
    statuts_carte = {}
    for s in soup.find_all(string=re.compile(r"\b(?:annul[Ã©e]e?s?|report[Ã©e]e?s?)\b", re.I)):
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
        mot = "AnnulÃ©" if "annul" in str(s).lower() else "ReportÃ©"
        slug = (lien.get("href") or "").rstrip("/").rsplit("/", 1)[-1]
        if slug in slug_titre:
            statuts_carte[slug_titre[slug].lower()] = mot
    titres = [t for t in soup.find_all(["h2", "h3"])
              if 0 < len(t.get_text(" ", strip=True)) <= 120]
    # Titres normalisÃ©s des festivals configurÃ©s (comparaison sans espaces
    # ni ponctuation : 'HEAVY WEEK-END' ~ 'Heavy Week-End 2027').
    fests_norm = [re.sub(r"[^a-z]", "", f["titre"].lower())
                  for f in cfg.get("festivals", [])]
    collecte = {}
    for i, t_el in enumerate(titres):
        titre = t_el.get_text(" ", strip=True)
        # 'ðï¸ PASS 1 JOUR - vendredi 4 juin 2027' : produit de billetterie,
        # pas un Ã©vÃ©nement au programme (Heavy Week-End au ZÃ©nith de Nancy)
        # -> Ã©cartÃ© ; le festival lui-mÃªme est ajoutÃ© plus bas.
        if re.match(r"^\W*pass\b", titre, re.I):
            continue
        # Cartes d'un festival configurÃ© ('HEAVY WEEK-END'...) : la ligne
        # unique vient du site du festival (_festival_lineup) ; la carte de
        # l'agenda ZÃ©nith (statut 'Complet' cÃ´tÃ© billetterie ZÃ©nith) serait
        # fusionnÃ©e avec et lui collerait un faux 'Complet'.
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
            plage = re.match(r"^Du (\d{1,2}) au (\d{1,2})\s+([a-zÃ©Ã»Ã´Ã .]+)\.?\s+(\d{4})\s*$",
                             ligne, re.IGNORECASE)
            m = None if plage else re.match(
                r"^(?:(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+)?"
                r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã .]+)\s+(\d{4})"
                r"(?:\s*[-â:]\s*(\d{1,2}h\d{2}|\d{2}:\d{2}))?\s*$", ligne, re.IGNORECASE)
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
                # Plage 'Du 6 au 7 octobre 2028' : UNE soirÃ©e PAR JOUR (Vitaa
                # & Slimane au Galaxie : 2 dates recensÃ©es, pas une seule
                # noyÃ©e dans le commentaire).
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
        # Statut : attribuÃ© au slug de la carte (voir ci-dessus), pas au voisin.
        statut = statuts_carte.get(titre.lower(), "")
        complement = next((l for l in apres[idx_date + 1:]
                           if l.lower() not in ("annulÃ©", "reportÃ©", "rÃ©server")
                           and not TYPES.match(l) and len(l) <= 90), "")
        # PrÃ©cision de salle ('AmphithÃ©Ã¢tre de Plein Air' au ZÃ©nith de Nancy,
        # 'Salle Erasme' au PMC...) : stockÃ©e Ã  part, pas dans le complÃ©ment.
        salle = ""
        if re.match(r"^(amphith[Ã©e][Ã¢a]tre\b|grande salle\b|salle\s+\S|auditorium\b"
                    r"|rotonde\b|foyer\b|espace\s+\S|club\b)", complement, re.I):
            salle, complement = complement, ""
        image, lien = _media_avant(t_el, cfg["url"], mots=mots)
        # Lien de la carte attribuÃ© PAR TITRE (titre -> slug de son affiche) :
        # la recherche en arriÃ¨re attrapait l'affiche de la carte voisine
        # (fiche, statut 'Complet' et billetterie FAUX pour Vitaa & Slimane au
        # Galaxie : ils pointaient vers AdÃ¨le Castillon Ã  Strasbourg).
        if titre.lower() in titre_lien:
            lien = titre_lien[titre.lower()]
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
    # Statut fiabilisÃ© : la fiche porte <span class="bl-he__session-status
    # status">AnnulÃ©</span>, mÃªme quand la liste n'affiche aucun badge.
    # Fiches puis pages billetterie rÃ©cupÃ©rÃ©es EN PARALLÃLE.
    a_relire = [ev for ev in collecte.values()
                if not ev.get("_festival") and ev["url_evenement"]
                and (not ev["statut_billetterie"] or not ev["prix"]
                     or not ev["url_billetterie"])]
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
        # (le sous-mot 'report'/'annul' suffisait -> faux ReportÃ©, ZÃ©nith
        # de Strasbourg).
        if not ev["statut_billetterie"]:
            # Un statut dÃ©jÃ  lu sur le listing ('Complet') n'est pas Ã©crasÃ© :
            # pour ces Ã©vÃ©nements la fiche sert surtout aux prix et au lien
            # de billetterie (un complet a quand mÃªme un tarif affichÃ©).
            if re.search(r"\bannul[Ã©e]", texte):
                ev["statut_billetterie"] = "AnnulÃ©"
            elif re.search(r"\breport[Ã©e]", texte):
                ev["statut_billetterie"] = "ReportÃ©"
        # Lien billetterie : bouton 'RÃ©server' de la fiche (modal-booking__cta),
        # diffÃ©rent de la page Ã©vÃ©nement. Repli : uniquement un lien DONT LE
        # TEXTE est un bouton de rÃ©servation (sinon on attrapait le premier
        # lien /product/ de la page : produit d'un AUTRE spectacle, blocs
        # 'aussi au programme' ou sÃ©lecteur de langue).
        a_bil = fiche.find("a", class_=re.compile("modal-booking__cta"))
        if a_bil is None:
            a_bil = next((a for a in fiche.find_all("a", href=re.compile(r"billetterie\.|/product/", re.I))
                          if re.search(r"r[Ã©e]server|billetterie|acheter|book|tickets?",
                                       a.get_text(" ", strip=True), re.I)), None)
        if a_bil and a_bil.get("href"):
            # RÃ©seau ZÃ©nith : la version /en/ est servie hors de France ;
            # la billetterie et son prix 'TARIF NORMAL' sont en franÃ§ais.
            ev["url_billetterie"] = re.sub(r"/en(/|$)", r"/fr\1", a_bil["href"])
            a_tarifer.append((ev, ev["url_billetterie"]))
        # SÃ©ances multiples sur la fiche (Les EnfoirÃ©s : 7 sÃ©ances, chacune
        # avec son horaire, dans <ul class="bl-he__sessions">) : le listing
        # ne donne qu'une date -> crÃ©e les sÃ©ances manquantes avec l'horaire
        # lu, et complÃ¨te l'horaire des dates dÃ©jÃ  collectÃ©es.
        for li in fiche.select("ul.bl-he__sessions li"):
            m_sess = re.search(r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\.?\s+(\d{4})",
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
    # Prix : le 'TARIF NORMAL' le plus bas de la page billetterie.
    pages_bil = _fiches_parallele([u for _, u in a_tarifer])
    for ev, url_bil in a_tarifer:
        page_bil = pages_bil.get(url_bil, "")
        if not page_bil:
            continue
        tarifs = re.findall(r"tarif\s+normal[^0-9]{0,60}(\d+(?:[.,]\d{1,2})?)\s*â¬",
                            page_bil, re.IGNORECASE)
        if tarifs:
            # 'Ã  partir de' : le tarif normal le plus bas, d'autres tarifs
            # (carrÃ© or, rÃ©duit...) existent sur la page.
            ev["prix"] = f"Ã  partir de {min(float(t.replace(',', '.')) for t in tarifs):g} â¬"
    # Festivals hÃ©bergÃ©s (config 'festivals' de la source) : line-up et
    # tarifs lus sur le site du festival, une ligne unique, mÃªme source.
    for fest in cfg.get("festivals", []):
        try:
            ev_fest = _festival_lineup(nom, cfg, fest)
        except requests.RequestException:
            ev_fest = None
        if ev_fest:
            collecte[(ev_fest["date"], ev_fest["titre"].lower())] = ev_fest
    return list(collecte.values())


@_avec_relais_si_vide
def scraper_grillen(nom: str = "Grillen") -> list[dict]:
    """Site refait : chaque carte est un <a href="/programmation/<slug>"> qui
    PORTE tout : h2 (titre, avec span.orga ' par NEO'), span.cat_item (style),
    div.box_body (rÃ©sumÃ©), div.box_infos (salle + tarifs 'Early Ticket +
    15,99 â¬ Regular + 17,99 â¬ normal 18,99 â¬' -> Regular, puis normal, puis
    1er montant) et div.box_date_container ('du 09 janvier au 10 janvier' :
    1re date gardÃ©e, annÃ©e dÃ©duite). Le bouton 'Je rÃ©serve' (shotgun.live...)
    SUIT la carte : rattachÃ© via find_previous. Une seule requÃªte, pas de
    fiche ; l'heure viendra de l'enrichissement."""
    cfg = SOURCES[nom]
    # Motif : classes propres aux cartes (absentes du menu) : un contenu vidÃ©
    # dÃ©clenche bien le secours navigateur/relais.
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"box_date_container|cat_item"),
                         "html.parser")
    # Billetteries : bouton 'Je rÃ©serve' qui suit chaque carte, rattachÃ© Ã  la
    # carte qui le prÃ©cÃ¨de (find_previous).
    billetteries = {}
    for a_bil in soup.find_all("a", href=True):
        if re.search(r"je\s*r[Ã©e]serve", a_bil.get_text(" ", strip=True), re.I):
            carte = a_bil.find_previous("a", href=re.compile(r"/programmation/"))
            if carte is not None:
                billetteries[urljoin(cfg["url"], carte["href"])] = \
                    urljoin(cfg["url"], a_bil["href"])
    # Le DOM rÃ©el mÃ©lange deux formes de cartes : un lien-affiche ('<a
    # href=/programmation/slug><img> 09 dÃ©cembre * * * 18h30</a>') puis un
    # heading-lien portant titre + organisateur + description + tarif. On
    # fusionne tout ce qui partage le mÃªme href ; la structure 'carte unique'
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
                # Salle + tarif collÃ©s Ã  la fin du heading ('Le GRILLEN 25â¬
                # en prÃ©-vente') quand il n'y a pas de div.box_infos.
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
        # Lien-affiche : il porte la date ('09 dÃ©cembre * * * 18h30', ou
        # 'du 09 janvier au 10 janvier') et l'image.
        txt = a.get_text(" ", strip=True)
        if not entree["date"] and re.search(r"\d{1,2}(?:er)?\s+[a-zÃ©Ã»Ã´Ã ]+", txt, re.I):
            entree["date"] = txt
            if (img := a.find("img")) is not None:
                entree["img"] = _nettoyer_img(img, cfg["url"])
    evenements = []
    for href in ordre:
        entree = entrees[href]
        titre = entree["titre"]
        # Titre : coupÃ© Ã  l'organisateur (' par NEO') qui prÃ©cÃ¨de la
        # description collÃ©e dans le mÃªme heading.
        if entree["orga"] and f" {entree['orga']}" in titre:
            titre = titre.split(f" {entree['orga']}", 1)[0]
        else:
            titre = re.sub(r"\s+par\s+[^+]*$", "", titre).strip()
        tete, complement = tete_affiche(titre)
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
        if not artistes:
            continue
        m = re.search(r"(\d{1,2})(?:er)?\s+([a-zÃ©Ã»Ã´Ã ]+)", entree["date"], re.I)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        jour = int(m.group(1))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        mh = re.search(r"(\d{1,2})\s*h\s*(\d{2})?", entree["date"])
        heure = f"{mh.group(1)}h{mh.group(2) or '00'}" if mh else ""
        m_prix = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*â¬", entree["infos"])
        description = entree["corps"]
        if not description and entree["orga"] and f" {entree['orga']}" in entree["titre"]:
            description = entree["titre"].split(f" {entree['orga']}", 1)[1].strip(" .,-ââ")[:1000]
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            categorie=detecter_categorie(entree["genre"]), genres=entree["genre"],
            complement=complement, description=description,
            lieu=lieu_canonique(entree["infos"], cfg), image=entree["img"],
            url_evenement=href, url_billetterie=billetteries.get(href, ""),
            prix=f"{m_prix.group(1)} â¬" if m_prix else ""))
    return evenements


@_avec_relais_si_vide
def scraper_headbang(nom: str = "Headbang") -> list[dict]:
    """Cartes <a href="/events/..."> : 'mer. 09 dÃ©cembre 2026' / titre /
    '+ supports' / 'Salle â Ville (68)', rÃ©pÃ©tÃ©es trois fois : dÃ©doublonnÃ©es
    par URL. Salle variable : lue sur chaque carte."""
    cfg = SOURCES[nom]
    # Motif : classes des cartes (F12), absentes de la coquille de l'appli JS.
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"v-bands"), "html.parser")
    DEPT_FR = {"67": "67 â Bas-Rhin", "68": "68 â Haut-Rhin",
               "57": "57 â Moselle", "54": "54 â Meurthe-et-Moselle"}
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie/prix lus aprÃ¨s
    for a_el in soup.find_all("a", href=re.compile(r"/events/", re.IGNORECASE)):
        lignes = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes) < 3:
            continue
        url_ev = urljoin(cfg["url"], a_el.get("href", ""))
        if url_ev in vus:
            continue
        # Jour abrÃ©gÃ© ou complet ('mer. 09 dÃ©cembre 2026' ou 'mercredi ...').
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
                     r"lun|mar|mer|jeu|ven|sam|dim)\.?\s+"
                     r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\s+(\d{4})\s*$", lignes[0], re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre, support, lieu_texte = lignes[1], "", ""
        for l in lignes[2:6]:
            if "â" in l and not lieu_texte:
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
        salle_partie, _, ville_partie = lieu_texte.partition("â")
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
    # ligne 'PrÃ©-ventes : 25â¬'), rÃ©cupÃ©rÃ©es en parallÃ¨le.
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
    return evenements


@_avec_relais_si_vide
def scraper_maison_bleue(nom: str = "Maison Bleue") -> list[dict]:
    """Carte : <img> liÃ©e / genre / <h4>titre liÃ©</h4> / date / 'RÃ©server'
    (ou 'AnnulÃ©', 'Gratuit'). Genres exclus configurÃ©s dans SOURCES."""
    cfg = SOURCES[nom]
    mots = mots_image(cfg)
    # Motif : bouton de rÃ©servation d'une carte (pas seulement des classes CSS
    # du thÃ¨me, prÃ©sentes mÃªme sans Ã©vÃ©nement). Le bouton 'En savoir plus' du
    # bas de page charge la suite du listing en Ajax : cliquÃ© par le
    # navigateur (cliques de la config).
    soup = BeautifulSoup(
        _get_rendu(cfg["url"], r"mec-booking-button", cliques=cfg.get("cliques", "")),
        "html.parser")
    exclus = {g.lower() for g in cfg.get("genres_exclus", [])}
    titres = [t for t in soup.find_all(["h3", "h4"])
              if t.get_text(" ", strip=True) and len(t.get_text(" ", strip=True)) <= 140]
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie lue aprÃ¨s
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
            # Jour abrÃ©gÃ© ou complet ('ven. 11 dÃ©cembre 2026' ou 'vendredi ...').
            m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
                         r"lun|mar|mer|jeu|ven|sam|dim)\.?\s+"
                         r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
            if m and (mois := mois_depuis(m.group(2))):
                try:
                    date_ev = date(int(m.group(3)), mois, int(m.group(1)))
                except ValueError:
                    date_ev = None
                break
        if date_ev is None:
            continue
        titre_propre = titre
        statut = "AnnulÃ©" if any(l.lower() == "annulÃ©" for l in apres) else ""
        m_complet = re.match(r"^[\[(]complet[\])] (.*)$", titre, re.IGNORECASE)
        if m_complet:
            statut, titre_propre = "Complet", m_complet.group(1).strip()
        m_annule = re.match(r"^[\[(]annulÃ©[\])] (.*)$", titre, re.IGNORECASE)
        if m_annule:
            statut, titre_propre = "AnnulÃ©", m_annule.group(1).strip()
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
    # Billetterie : bouton 'RÃ©server' de la fiche (mec-booking-button vers
    # billetterie.lamaisonbleue-stbg.com). Prix : affichÃ© cÃ´tÃ© billetterie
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
    return evenements


def _titre_hv(titre: str) -> str:
    """Nettoie un titre Halle VerriÃ¨re : retire la mention de pays entre
    parenthÃ¨ses ('NENA (DE)' â 'NENA') et les 'invitÃ©s' finaux, puis
    capitalise les titres tout en majuscules ('PLATEAU TRIBUTE METAL' â
    'Plateau Tribute Metal'). Sont Ã©pargnÃ©s : les mots de 2 lettres max et
    sans voyelle (DJ, MC, NTM), les mots contenant un chiffre ou un '/'
    (AC/DC, U2), et les articles franÃ§ais courants (mis en minuscules sauf
    en dÃ©but de titre). Un titre dÃ©jÃ  en casse mixte n'est jamais retouchÃ©."""
    t = re.sub(r"\s*\([A-Z]{2,3}\)\s*", " ", titre).strip()
    t = re.sub(r"[\s,+]*invit[Ã©e]s?\s*$", "", t, flags=re.IGNORECASE).strip(" -â+")
    if not t or t.upper() != t:
        return t
    articles = {"de", "du", "la", "le", "les", "des", "et", "Ã ", "au", "aux",
                "en", "d", "l", "sur"}
    mots = t.split()
    for k, mot in enumerate(mots):
        base = mot.lower().strip(".,'")
        if any(c.isdigit() for c in mot) or "/" in mot or len(mot) <= 2:
            continue  # sigle court, U2, AC/DC : on garde la casse d'origine
        if base in articles and k > 0:
            mots[k] = mot.lower()
        elif not re.search(r"[aeiouyÃ -Ã¿]", mot.lower()):
            continue  # sigle sans voyelle (NTM) : on garde la casse
        else:
            mots[k] = mot.capitalize()
    return " ".join(mots)


@_avec_relais_si_vide
def scraper_halle_verriere(nom: str = "Halle VerriÃ¨re") -> list[dict]:
    """Cartes ancrÃ©es sur les liens 'En savoir plus' : elles ne portent que la
    date ('dim 13 DÃ©c - 14h30 & 16h', ligne qui peut suivre un titre de sÃ©rie).
    Titre (div#nomsoiree / h1.titevt), style (#genreevt), tarifs et lien
    digitick/cutt.ly sont lus sur la FICHE. SÃ©ances multiples : 1re sÃ©ance en
    Heure, les autres en complÃ©ment. ÃvÃ©nement sans fiche lisible : Ã©cartÃ©."""
    cfg = SOURCES[nom]
    # Motif : 'savoir plus' est prÃ©sent dans le GET direct (les cartes y sont
    # toutes listÃ©es) ; l'ancien motif (classes de fiche) dÃ©clenchait le rendu
    # navigateur, qui ne rÃ©vÃ©lait que la fin de saison (4 cartes).
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"savoir plus|genreevt"), "html.parser")
    liens = [a for a in soup.find_all("a", href=re.compile(r"/evenement/", re.IGNORECASE))
             if "en savoir plus" in a.get_text(" ", strip=True).lower()]
    evenements, vus = [], set()
    en_attente = []  # (date, sÃ©ances, url de fiche)
    for a_el in liens:
        _, apres_brut = _textes_bornes(a_el, None, None, avant=0, apres=8)
        apres = [l for l in apres_brut if l.lower() != "en savoir plus"]
        # Ligne date : 'dim 13 DÃ©c - 14h30 & 16h'. Deux piÃ¨ges du site rÃ©el :
        # l'horaire passe parfois Ã  la ligne suivante ('sam 18 Sep' puis
        # '- 19h'), et les minutes sont optionnelles ('19h', '18h30').
        m, i_date = None, -1
        for k, l in enumerate(apres[:5]):
            mm = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\s+(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)"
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
        # 1re ligne aprÃ¨s la date ('NOÃLS DE MOSELLE', 'TOM FRAGER INVITÃS').
        # On saute la ligne d'horaire ('- 14h30 & 16h') quand la date est
        # coupÃ©e en deux lignes : ce n'est pas un titre.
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
    # GET direct est vide) : motif = classes propres Ã  la fiche. PiÃ¨ge : la
    # liste de comprÃ©hension doit prendre le 3e Ã©lÃ©ment du tuple (l'URL), pas
    # le 4e (le titre de secours, qu'on ne doit JAMAIS passer Ã  _fiches_...).
    fiches = _fiches_parallele([u for _, _, u, _ in en_attente],
                               motif=r"titevt|genreevt|digitick")
    # Le domaine passe par le navigateur (rendu sÃ©quentiel partagÃ© par toutes
    # les sources) : certaines fiches peuvent rester vides (dÃ©part de la file
    # trop long) -> un 2e essai les rÃ©cupÃ¨re.
    vides = [u for _, _, u, _ in en_attente if not fiches.get(u)]
    if vides:
        print(f" [hv] {len(vides)} fiche(s) vides, nouvel essai...")
        fiches.update(_fiches_parallele(vides, motif=r"titevt|genreevt|digitick"))
    for date_ev, seances, url_ev, titre_carte in en_attente:
        brut = fiches.get(url_ev, "")
        if not brut:
            # Fiche toujours injoignable : on garde la carte avec son titre
            # de secours (sans genre/prix/billetterie) plutÃ´t que d'Ã©carter.
            if not titre_carte:
                continue
            evenements.append(_evenement(
                nom, cfg, titre_carte, titre_carte, date_ev, seances[0],
                categorie="Concert", genres="Musique",
                complement=f"Ãgalement Ã  {' et '.join(seances[1:])}"
                           if len(seances) > 1 else "",
                url_evenement=url_ev))
            continue
        fiche = BeautifulSoup(brut, "html.parser")
        # Titre et artistes : spans .titarthome du h1 (le 1er est le titre,
        # les suivants sont les premiÃ¨res parties) ; 'invitÃ©s' n'est pas un
        # artiste. h2.nomartiste donne les groupes, en secours/complÃ©ment.
        spans = [_titre_hv(s.get_text(" ", strip=True))
                 for s in fiche.select("h1 .titarthome")]
        spans = [s for s in spans if s
                 and not re.fullmatch(r"invit[Ã©e]s?", s, re.IGNORECASE)]
        # Le site duplique le span de l'artiste : dÃ©dup en gardant l'ordre
        # ('Nena + Nena' -> 'Nena', 'Â¿Who's The Cuban? + Atelier Salsa'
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
        # artistes_brut doit Ãªtre une CHAÃNE (elle repasse dans des regex
        # dans _evenement) : on joint les spans, jamais la liste brute.
        artistes = (" + ".join(spans) if spans
                    else (groupes[0] if groupes else titre))
        genre_el = fiche.find(id="genreevt")
        genre = genre_el.get_text(" ", strip=True) if genre_el is not None else ""
        complement = f"Ãgalement Ã  {' et '.join(seances[1:])}" if len(seances) > 1 else ""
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
    ('sam. 12 dÃ©c. 2026'), de l'horaire ('20h') et du lien vers la page
    dÃ©tail. La carte est dÃ©coupÃ©e en petits Ã©lÃ©ments (jour / nÂ° / mois /
    annÃ©e, badge 'ANNULÃ') : on lit une FENÃTRE glissante de texte aprÃ¨s
    l'image plutÃ´t qu'un nÅud isolÃ©, et un badge 'annul' avant/aprÃ¨s la date
    donne le statut."""
    cfg = SOURCES[nom]
    # 'or ""' : BeautifulSoup(None) plante avec un message vague ('NoneType
    # has no len()'), on veut rester sur une page vide sans traceback.
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"20\d\d") or "", "html.parser")
    evenements, vus = [], set()
    for img in soup.find_all("img"):
        titre = (img.get("alt") or "").strip()
        # alt = titre de l'Ã©vÃ©nement ; on Ã©carte les images d'interface.
        if not titre or len(titre) > 80 or titre.lower() in ("eden", "accueil", "logo", "menu"):
            continue
        # FenÃªtre glissante de texte APRÃS l'image : le site dÃ©coupe la carte
        # en petits Ã©lÃ©ments ('sam.' / '12' / 'dÃ©c.' / '2026', badge 'ANNULÃ',
        # heure '20h'...), un nÅud isolÃ© ne suffit plus Ã  matcher la date.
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
                      r"([a-zÃ©Ã»Ã´Ã ]+)\.?\s*(\d{4})?", texte_vue, re.IGNORECASE)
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
        # Heure affichÃ©e sur la carte ('20h', '19h30', '17h'), juste aprÃ¨s la
        # date dans la fenÃªtre ; badge 'ANNULÃ' avant ou aprÃ¨s la date.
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
        statut = "AnnulÃ©" if re.search(r"annul", texte_vue[:m.start()] + " " + " ".join(avant),
                                       re.IGNORECASE) else ""
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        a_lien = img.find_parent("a")
        if not (a_lien and a_lien.get("href")):
            # Carte sans <a> autour de l'image : on remonte jusqu'Ã  3 niveaux
            # et on prend le premier lien du conteneur (la fiche est souvent
            # liÃ©e depuis la carte, pas depuis l'affiche). Sans lien, la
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
    # rÃ©essaie pour rien et len(None) fait planter la collecte.
    return evenements


def _ld_json(soup) -> dict:
    """Premier bloc JSON-LD exploitable d'une page, sous forme de dict. Les
    sites React/Next (Mapado...) l'embarquent cÃ´tÃ© serveur : fiable quelle
    que soit la langue du rendu. {} si absent ou illisible. Formes gÃ©rÃ©es :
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
    Ã©vÃ©nement, <a href="/event/..."> portant <h3>titre</h3>. Les classes
    'sc-...' du site sont des hash CSS-in-JS instables : on se guide sur la
    structure (ancre, h3, img) et les classes stables 'mpd-*'. Date et heure
    VRAIES lues dans le JSON-LD de la fiche (startDate ISO) : le listing est
    rendu en franÃ§ais OU en anglais selon le serveur ('Mer. 17 fÃ©vr. 2027 Ã 
    20:30' / 'Wed, Feb 17, 2027 at 8:30 PM'), la date de carte n'est qu'un
    secours. Sur la fiche aussi : tarifs (blocs 'mpd-card', prix = TARIF
    NORMAL le moins cher), premiÃ¨res parties (<p><strong>OUTED</strong></p>)
    et statut 'Complet' quand TOUS les tarifs affichent 'Il ne reste plus de
    billet Ã  ce tarif'. La catÃ©gorie n'est pas affichÃ©e sur le listing :
    elle est dÃ©duite du @type JSON-LD (theater, dance, comedy... Ã©cartÃ©s) ;
    'Concert' n'est PAS une catÃ©gorie : sans style identifiÃ©, la case reste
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
        # Date de CARTE en secours seulement ('Mer. 17 fÃ©vr. 2027 Ã  20:30') :
        # en anglais ('Wed, Feb 17, 2027') elle ne matche pas, sans gravitÃ© :
        # la fiche (JSON-LD) fournit alors la date.
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+"
                      r"([a-zÃ©Ã»Ã´Ã .]+)\.?\s+(\d{4})(?:\s+Ã \s+(\d{1,2}[:h]\d{2}))?",
                      texte, re.IGNORECASE)
        date_carte = heure_carte = None
        if m and (mois := mois_depuis(m.group(2))):
            try:
                date_carte = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                date_carte = None
            heure_carte = m.group(4) or ""
        # PremiÃ¨re partie parfois annoncÃ©e sur la carte :
        # 'YSÃ (+ OUTED en 1Ã¨re partie)'.
        mp = re.search(r"\(\+\s*(.+?)\s+en\s+1[Ã¨e]re\s+partie\)",
                       titre, re.IGNORECASE)
        premiere = mp.group(1).strip() if mp else ""
        titre = re.sub(r"\s*\(\+.*$", "", titre).strip()
        # Artiste/groupe principal : partie du titre avant le tiret ou la
        # parenthÃ¨se ('NIGHT FEVER - A Tribute to the Bee Gees' ->
        # 'NIGHT FEVER'). Le titre complet est conservÃ© comme titre.
        artiste = re.split(r"\s+-\s+|\s+\(", titre)[0].strip() or titre
        # Les relais rendent parfois la version /en/ : on force le franÃ§ais.
        lien = urljoin(cfg["url"], re.sub(r"^/en/", "/", a_el.get("href", "")))
        if not lien or lien in vus:
            continue
        vus.add(lien)
        image = ""
        if (img := a_el.find("img")) is not None:
            image = _nettoyer_img(img, cfg["url"])
        en_attente.append((titre, artiste, premiere, date_carte, heure_carte,
                           image, lien))
    # Fiches en parallÃ¨le : JSON-LD (date, @type), tarifs, 1re partie, Complet.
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
            # indÃ©pendant de la langue du rendu.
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
            # NORMAL le moins cher, sinon le tarif le moins cher affichÃ©
            # ('TARIF ADULTE' 7 â¬ de 'Poil de la BÃªte' Ã©tait ignorÃ© -> prix
            # vide) ; 'Complet' si TOUS affichent la mention 'Il ne reste
            # plus de billet Ã  ce tarif' (liste d'attente).
            prix_val, prix_normal, complets, nb_tarifs = None, None, 0, 0
            for b in fiche.find_all("div", class_="mpd-card"):
                tb = b.get_text(" ", strip=True)
                if "TARIF" not in tb.upper():
                    continue
                nb_tarifs += 1
                if "plus de billet" in tb.lower():
                    complets += 1
                    continue
                mp2 = re.search(r"(\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)\s*â¬", tb)
                if not mp2:
                    continue
                v = float(mp2.group(1).replace("\u00a0", "").replace(" ", "")
                          .replace(",", "."))
                if "NORMAL" in tb.upper():
                    prix_normal = v if prix_normal is None else min(prix_normal, v)
                else:
                    prix_val = v if prix_val is None else min(prix_val, v)
            prix_val = prix_normal if prix_normal is not None else prix_val
            prix = f"{prix_val:g} â¬" if prix_val is not None else ""
            statut = "Complet" if nb_tarifs and complets == nb_tarifs else ""
            # PremiÃ¨re partie annoncÃ©e sur la fiche par un <p> rÃ©duit Ã  un
            # <strong> tout en majuscules ('OUTED') ; la baseline de la fiche
            # ('Une pop douce...') n'est pas en majuscules : Ã©cartÃ©e.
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
            continue  # ni fiche lisible ni carte datÃ©e : on ne peut rien dire
        categorie = detecter_categorie(titre)
        if brut and not type_ld and not categorie:
            continue  # fiche lisible, aucun signal musical : pas un concert
        complement = f"Avec {premiere} en premiÃ¨re partie" if premiere else ""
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


def scraper_molodoi(nom: str = "MolodoÃ¯") -> list[dict]:
    """Carte : '04' / 'dÃ©cembre' / '18:00' / catÃ©gorie / <h2>titre liÃ©</h2> /
    rÃ©sumÃ©. Date et heure exactes dans l'URL du dÃ©tail ('.../2026-12-04-18-00.html')."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    retenues = {normaliser(c) for c in cfg.get("categories", ["Concert", "Festival"])}
    titres = [t for t in soup.find_all("h2")
              if t.get_text(" ", strip=True) and len(t.get_text(" ", strip=True)) <= 140]
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie/prix lus aprÃ¨s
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
        # ('Loup garou gÃ©ant + Mini jeux + Hubert Lamentin + KaraokÃ©
        # Rakakao'). Le titre de carte est souvent le nom de la SOIRÃE
        # ('Paye ton NoÃ«l - SoirÃ©e d'anniversaire // Pelpass'), pas de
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
    # Billetterie/prix : fiche Ã©vÃ©nement (ancres type fnac/seetickets/
    # billetterie, tarifs 'PrÃ©vente : 8 â¬'), fiches rÃ©cupÃ©rÃ©es en parallÃ¨le.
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
    """Chaque carte est un lien <a href="/evenement/..."> : 'ven. 29 Jan. 2027 â
    20:30' (majuscules gÃ©rÃ©es) / type ('Concert'...) / titre. CinÃ©-concerts
    jeunes publics et rendez-vous non musicaux ignorÃ©s."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]

    def titre_de_carte(lignes_carte):
        """PremiÃ¨re ligne aprÃ¨s le type, hors type rÃ©pÃ©tÃ© et mentions jeunes publics."""
        for l in lignes_carte[2:5]:
            if l.lower() != lignes_carte[1].lower() \
                    and not re.match(r"^(jeune public|Ã  partir de)", l, re.IGNORECASE):
                return l
        return ""

    def parties_de_carte(lignes_carte, titre):
        """Lignes qui suivent le titre dans la carte : les premiÃ¨res parties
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
                    and not re.match(r"^(jeune public|Ã  partir de)", l, re.I):
                parties.append(l)
            elif parties:
                break
        return parties

    cartes = {}  # (date, titre) -> (lien, image)
    for a_el in soup.find_all("a", href=re.compile(r"/evenement/", re.IGNORECASE)):
        lignes_carte = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes_carte) < 3:
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã .]+)\.?\s+"
                     r"(\d{4})", lignes_carte[0], re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(2))):
            continue
        try:
            d = date(int(m.group(3)), mois, int(m.group(1)))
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
        if "," in ligne:  # dates multiples ('LUN. 11, MAR. 12 & MER. 13') : ignorÃ©es
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã .]+)\.?\s+"
                     r"(\d{4})\s+â\s+(\d{1,2}h\d{2}|\d{2}:\d{2})\s*$", ligne, re.IGNORECASE)
        if not m or i + 2 >= len(lignes) or not (mois := mois_depuis(m.group(2))):
            continue
        type_ligne = lignes[i + 1]
        if "concert" not in type_ligne.lower() or "cinÃ©" in type_ligne.lower():
            continue
        titre = titre_de_carte(lignes[i:i + 5])
        if not titre or len(titre) > 140:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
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
    """Agenda en JavaScript : on passe par le sitemap.xml (pages Ã©vÃ©nement).
    Chaque page statique donne : date dans <title> ('TITRE | 22 Mai 2027, Le
    Noumatrouff', majuscules gÃ©rÃ©es), affiche en og:image, artistes dans le
    <h1> (ou le titre), horaires parfois dans la description. Heure retenue,
    par prioritÃ© : crÃ©neau 'GROUPE : 20h20 - 20h50' -> 'dÃ©bute Ã  19h30' ->
    'Ouverture des portes : 20h' + 30 min (rÃ¨gle affichÃ©e par le site).
    Titres de FESTIVELS_TITRES : type Festival et prÃ©fixe retirÃ© des artistes.
    CatÃ©gorie 'Atelier/Formation' Ã©cartÃ©e."""
    cfg = SOURCES[nom]
    texte = http_get(cfg["url"])  # XML lu par regex : pas de warning, pas de lxml
    urls_ev = [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", texte)
               if re.search(r"/agenda/\d+", u)]
    evenements = []
    # Toutes les pages du sitemap sont rÃ©cupÃ©rÃ©es en parallÃ¨le (I/O pur) ;
    # le sitemap liste aussi des Ã©vÃ©nements passÃ©s, Ã©cartÃ©s Ã  la lecture.
    for url_ev, brut in _fiches_parallele(urls_ev, max_workers=8).items():
        if not brut:
            continue
        page = BeautifulSoup(brut, "html.parser")
        for balise in page(["script", "style"]):
            balise.decompose()  # le JS embarquÃ© polluerait textes et horaires
        titre_balise = page.title.get_text() if page.title else ""
        m = re.search(r"^(.*?)\s*\|\s*(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\s+(\d{4})",
                      titre_balise, re.IGNORECASE)
        if not m or not (mois := mois_depuis(m.group(3))):
            continue
        try:
            date_ev = date(int(m.group(4)), mois, int(m.group(2)))
        except ValueError:
            continue
        if date_ev < date.today():
            continue  # Ã©vÃ©nement passÃ© encore listÃ© dans le sitemap
        texte_page = page.get_text("\n")
        if re.search(r"atelier\s*/\s*formation", texte_page, re.IGNORECASE):
            continue
        titre = (page.h1.get_text(" ", strip=True) if page.h1 else m.group(1)).strip()
        if not titre:
            continue
        statut = "AnnulÃ©" if re.search(r"annul", texte_page, re.IGNORECASE) else ""
        heure = ""
        # PrioritÃ© 1 : crÃ©neau 'GROUPE : 20h20 - 20h50', premier de la soirÃ©e ;
        # 'Fermeture des portes' exclu explicitement.
        m_creneau = re.search(
            r"^(?![^\n]*fermeture)[^:\n]{2,60}:\s*(\d{1,2})h(\d{2})",
            texte_page, re.MULTILINE | re.IGNORECASE)
        m_debut = re.search(r"d[Ã©e]but\w*\s+Ã \s+(\d{1,2})\s*h\s*(\d{2})?",
                            texte_page, re.IGNORECASE)
        m_portes = re.search(r"ouverture\s+des\s+portes\s*:?\s*(\d{1,2})\s*h\s*(\d{2})?",
                             texte_page, re.IGNORECASE)
        if m_creneau:
            heure = f"{int(m_creneau.group(1)):02d}:{m_creneau.group(2)}"
        elif m_debut:
            heure = f"{int(m_debut.group(1)):02d}:{m_debut.group(2) or '00'}"
        elif m_portes:
            # le site affiche : 'concerts dÃ©butent 30 minutes plus tard'
            h, mn = int(m_portes.group(1)), int(m_portes.group(2) or 0) + 30
            heure = f"{(h + mn // 60) % 24:02d}:{mn % 60:02d}"
        tags = " ".join(re.findall(r"#([\w-]{2,})", texte_page))
        meta = page.find("meta", attrs={"property": "og:image"})
        titre_artistes = titre
        for f in FESTIVELS_TITRES:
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

    La liste est paginÃ©e en JavaScript : ?page=2, ?page=3... (au-delÃ  de la
    derniÃ¨re page le site rÃ©pond 500 : fin de liste). Plages 'du ... au ...'
    (expositions, marchÃ©s) Ã©cartÃ©es ; seuls les tags reconnus comme genres
    donnent une catÃ©gorie. Style lu de prÃ©fÃ©rence dans <div class="genre off">
    ('JAZZ IMPRESSIONNISTE') de la mÃªme carte."""
    cfg = SOURCES[nom]
    # Le site refuse parfois les IP de serveur (timeout TCP) : la page 1 passe
    # par _get_rendu, qui relance via le navigateur local ou un relais public.
    # Le motif n'existe pas dans une page vidÃ©e, jamais de faux positif.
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
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie lue aprÃ¨s
    for index_page, page in enumerate(pages):
        lignes = [l.strip() for l in page.get_text("\n").split("\n") if l.strip()]
        liens = {}
        for h2 in page.find_all("h2"):
            a = h2.find("a", href=True)
            if a:
                liens[normaliser(h2.get_text(" ", strip=True))] = urljoin(cfg["url"], a["href"])
        # Style : <div class="genre off">JAZZ IMPRESSIONNISTE</div> de la mÃªme
        # carte (<div class="item spectacle">), plus fiable que la position.
        genres_carte = {}
        for h2 in page.find_all("h2"):
            carte = h2.find_parent(class_=re.compile(r"\bitem\b"))
            g_el = carte.find(class_=re.compile(r"\bgenre\b")) if carte else None
            if g_el:
                genres_carte[normaliser(h2.get_text(" ", strip=True))] = g_el.get_text(" ", strip=True)
        for i, ligne in enumerate(lignes):
            m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+"
                         r"(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã ]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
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
                    tag = ""  # le tag doit Ãªtre court, sans chiffre ni mois isolÃ©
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
    # hub-dha.shop.secutix.com). Pas de tarif affichÃ© sur la fiche.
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


# ---------- sources avec API JSON (pas de HTML Ã  dÃ©coder) ----------

def _get_json(url: str):
    """GET d'une API JSON, mÃªmes relances que http_get."""
    return json.loads(http_get(url))


def _premiere_date(motif: str, texte: str):
    """PremiÃ¨re date d'un texte dont le mois est connu -> (jour, mois)."""
    for m in re.finditer(motif, texte, re.IGNORECASE):
        mois = mois_depuis(m.group(2))
        if mois:
            return int(m.group(1)), mois
    return None, None


def scraper_pointdeau(nom: str = "Point d'Eau") -> list[dict]:
    """API du plugin 'The Events Calendar' : dates ISO, catÃ©gories, affiche et
    billetterie incluses. On garde les Ã©vÃ©nements dont une catÃ©gorie contient
    'Musique' (Ã©quivalent du filtre du site)."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://lepointdeau.com/wp-json/tribe/events/v1/events")
    evenements, page = [], 1
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : horaires/billetterie/prix aprÃ¨s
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
            m = re.match(r"^[\[(]\s*annul[Ã©e]e?\s*[\])]\s*(.+)$", titre, re.IGNORECASE)
            if m:
                statut, titre = "AnnulÃ©", m.group(1).strip()
            tete, complement = tete_affiche(titre)
            heure = ""
            if details.get("hour") is not None:
                heure = f"{int(details['hour']):02d}h{int(details.get('minutes') or 0):02d}"
            # Page dÃ©tail : lue aprÃ¨s coup en parallÃ¨le (horaires si absents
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
        # fiche ('AndrÃ© Manoukian'). Sans cela, les groupes restent vides.
        if not even.get("artistes_brut"):
            h1_pe = fiche_pe.find("h1")
            if h1_pe:
                titre_f = nettoyer_html(h1_pe.get_text(" ", strip=True))
                if titre_f:
                    even["artistes_brut"] = titre_f
        if even["heure"] in ("", "00:00"):
            page_pe = fiche_pe.get_text("\n", strip=True)
            # 'DATE / HEURE : Dimanche 6 dÃ©cembre 2026 dÃ¨s 14h' : ligne
            # dÃ©diÃ©e d'abord, minutes optionnelles ('dÃ¨s 14h' -> 14:00).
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
    """Zone51 (association, SÃ©lestat) : agenda rendu en JavaScript. La liste
    vient de l'API REST (type 'evenement') ; la page de chaque Ã©vÃ©nement porte
    une ou plusieurs dates ('Vendredi 18 dÃ©cembre :', 'Samedi 19 dÃ©cembre
    2026 :') avec, dessous, les groupes et leur style sous la forme
    'RAKOON (electro dub)' -> une ligne par date. Ateliers et archives sans
    date future Ã©cartÃ©s."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://www.zone51.net/wp-json/wp/v2/evenement")
    data = _get_json(f"{base}?per_page=100")
    evenements, vus = [], set()
    # Pages des posts rÃ©cupÃ©rÃ©es en parallÃ¨le (I/O pur).
    posts = [(nettoyer_html(((ev.get("title") or {}).get("rendered") or "")),
              ev.get("link") or "")
             for ev in (data if isinstance(data, list) else [])]
    # Anciennes Ã©ditions ('ROCK YOUR BRAIN FEST 2025', 'PORTES OUVERTES 2024')
    # : inutile de lire leurs pages, leur date sans annÃ©e roulerait sur
    # l'annÃ©e Ã  venir.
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
        # Sections par date : de chaque ligne-date Ã  la suivante.
        idx_dates = [k for k, l in enumerate(lignes)
                     if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b", l, re.IGNORECASE)
                     and re.search(r"\d{1,2}(?:er)?\s+[a-zÃ©Ã»Ã´Ã Ã®]+", l, re.IGNORECASE)]
        sections = []
        for n, k in enumerate(idx_dates):
            m = re.search(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+"
                          r"([a-zÃ©Ã»Ã´Ã Ã®]+)(?:\s+(\d{4}))?", lignes[k], re.IGNORECASE)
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
            # Page sans section datÃ©e lisible : 1re date complÃ¨te du texte.
            m = re.search(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+"
                          r"([a-zÃ©Ã»Ã´Ã Ã®]+)\s+(\d{4})", texte, re.IGNORECASE)
            if m and (mois := mois_depuis(m.group(3))):
                try:
                    sections = [(date(int(m.group(4)), mois, int(m.group(2))), lignes)]
                except ValueError:
                    sections = []
        for date_ev, bloc_lignes in sections:
            if date_ev < date.today():
                continue  # la REST renvoie aussi les archives ('SACEM', 2012...)
            # AnnÃ©e dans le titre ('FEST 2025', '... 2024') diffÃ©rente de la
            # date lue (sans annÃ©e, roulÃ©e sur l'annÃ©e Ã  venir) : ancienne
            # Ã©dition, on Ã©carte.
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
            # Prix : premier tarif du texte ('PrÃ©vente vendredi : 30 â¬...').
            # Pas de lien billetterie sur la page (souvent annoncÃ© via posts).
            evenements.append(_evenement(
                nom, cfg, titre, " + ".join(artistes), date_ev, heure,
                genres=", ".join(dict.fromkeys(styles)), image=image,
                lieu=lieu_canonique(texte[:3000], cfg), url_evenement=lien,
                prix=_prix_fiche(texte)))
    return evenements


def scraper_marche_off(nom: str = "MarchÃ© Off") -> list[dict]:
    """MarchÃ© Off (Strasbourg) : posts de la catÃ©gorie 'Concerts' (id en
    config), date dans le titre ('23/12 â Justine chante NoÃ«l...').
    L'API posts ne change pas d'une annÃ©e sur l'autre, contrairement Ã  l'URL."""
    cfg = SOURCES[nom]
    api = cfg.get("api", "https://www.marcheoffstrasbourg.fr/wp-json/wp/v2/posts")
    data = _get_json(f"{api}?categories={cfg.get('categorie_wp', 222)}&per_page=100&_embed")
    evenements = []
    for ev in (data if isinstance(data, list) else []):
        # EntitÃ©s dÃ©codÃ©es AVANT la lecture de la date : le titre de l'API
        # contient '&#8211;' et non 'â' (cause de 0 Ã©vÃ©nement dÃ©tectÃ©).
        brut = nettoyer_html(((ev.get("title") or {}).get("rendered") or ""))
        m = re.match(r"(\d{1,2})/(\d{1,2})\s*[ââ-]\s*(.+)$", brut)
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

# CatÃ©gories du filtre theatre.colmar.fr (dump du site) : servent Ã 
# reconnaÃ®tre les lignes de catÃ©gories dans les cartes ET Ã  Ã©carter les
# cartes sans catÃ©gorie musicale (thÃ©Ã¢tre, humour... : non collectÃ©es).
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
# CatÃ©gories considÃ©rÃ©es comme de la musique : les cartes qui n'en ont
# aucune sont Ã©cartÃ©es (non collectÃ©es, elles n'Ã©taient que des
# 'Autre spectacle' Ã  trier Ã  la main).
MUSIQUE_COLMAR = {"blues", "chanson", "cirque musique", "classique",
                  "concert", "gwoka", "hip hop", "improvisation rock",
                  "jazz", "lyrique", "musique", "musique live", "opera",
                  "soiree festive", "theatre musical", "world"}


@_avec_relais_si_vide
def scraper_colmar(nom: str = "Salle Europe Colmar") -> list[dict]:
    """ThÃ©Ã¢tre Municipal + Salle Europe de Colmar (site Drupal, pagination
    '?page=N', 8 pages). La structure HTML change trop souvent : on lit le
    TEXTE rendu, une carte = un bloc entre deux boutons 'Je rÃ©serve', lus
    DANS LE DOM : chaque carte garde son propre bouton (l'association par
    comptes Ã©gaux privait de lien toutes les pages comptant un spectacle
    sans rÃ©servation). Par carte :
        13 / dÃ©cembre / 14h00 / LES SONGES D'ANGELE / [Abonnement ...]
        Jeune public / Musique / Salle de spectacles Europe / GRATUIT
    Jour, mois, heure, titre, catÃ©gories (CATEGORIES_COLMAR), salle, tarif,
    affiche (<img> de la carte) ; les fiches du MÃME domaine sont relues en
    parallÃ¨le pour la description et l'horaire manquants.
    SÃ©ances scolaires Ã©cartÃ©es ; cartes SANS catÃ©gorie musicale Ã©cartÃ©es
    aussi (thÃ©Ã¢tre, humour... : les 'Autre spectacle' ne devaient pas
    remonter du tout)."""
    cfg = SOURCES[nom]
    base = cfg["url"]
    domaine = re.sub(r"^https?://([^/]+).*", r"\1", base)
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche mÃªme domaine) : description aprÃ¨s
    for page in range(8):
        url_page = base if page == 0 else f"{base}?page={page}"
        soup = BeautifulSoup(_get_rendu(url_page, r"Je r[Ã©e]serve"), "html.parser")
        boutons = [a for a in soup.find_all("a")
                   if re.fullmatch(r"Je\s+r[Ã©e]serve",
                                   a.get_text(" ", strip=True), re.I)]
        # Carte i = tout ce qui suit le bouton i jusqu'au bouton i+1 (les
        # cartes SUIVENT leur bouton dans le DOM).
        for i, btn in enumerate(boutons):
            lignes, image = [], ""
            # Le bouton EST le lien de rÃ©servation de cette carte.
            lien = urljoin(url_page, btn.get("href") or "")
            for el in btn.find_all_next():
                if i + 1 < len(boutons) and el is boutons[i + 1]:
                    break
                # bs4 : le next_element d'un Tag descend D'ABORD dans ses
                # enfants -> le parcours commence par le texte 'Je rÃ©serve'
                # du bouton lui-mÃªme ; sans ce saut, lignes[0] n'Ã©tait jamais
                # le jour et TOUTES les cartes Ã©taient rejetÃ©es (0 Ã©vÃ©nement).
                if btn in getattr(el, "parents", ()):
                    continue
                if isinstance(el, NavigableString):
                    t = str(el).strip()
                    if t:
                        lignes.append(t)
                elif getattr(el, "name", "") == "img" and not image:
                    src = (el.get("src") or el.get("data-src")
                           or el.get("data-lazy-src") or "")
                    if (src and "logo" not in src.lower() and ".svg" not in src
                            and "/themes/" not in src and "data:image" not in src):
                        image = urljoin(url_page, src)
            if len(lignes) < 2 or not lignes[0].isdigit() \
                    or not (mois := mois_depuis(lignes[1])):
                continue  # pas une carte (pied de page, navigation...)
            jour = int(lignes[0])
            heure, idx = "", 2
            mh = re.fullmatch(r"(\d{1,2})\s*h\s*(\d{2})?", lignes[idx], re.I)
            if mh:
                heure = f"{int(mh.group(1)):02d}:{mh.group(2) or '00'}"
                idx += 1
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
                elif re.fullmatch(r"gratuit", n) or re.search(r"\d\s*â¬", l):
                    prix = l
                elif not titre:
                    titre = l
            if not titre:
                continue
            if any("scolaire" in normaliser(g) for g in genres):
                continue  # sÃ©ances scolaires : pas un Ã©vÃ©nement public
            # Cartes sans catÃ©gorie musicale (thÃ©Ã¢tre, humour, danse...) :
            # hors pÃ©rimÃ¨tre, on ne les collecte PAS du tout.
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
                statut="AnnulÃ©" if re.search(r"\bannul", " ".join(lignes), re.I) else "")
            if lien:
                ev["url_billetterie"] = lien
                # Lien Ã©vÃ©nement : la page de rÃ©servation du site fait fiche.
            evenements.append(ev)
            if (ev["url_billetterie"]
                    and re.sub(r"^https?://([^/]+).*", r"\1",
                               ev["url_billetterie"]) == domaine):
                en_attente.append((ev, ev["url_billetterie"]))
        if not boutons:
            break  # derniÃ¨re page atteinte
    # Fiches du mÃªme domaine (pages Ã©vÃ©nement du site) : description,
    # horaire et affiche complÃ©mentaires (JSON-LD puis og:*).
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
    une page dÃ©tail (les seuls liens sont les filtres de catÃ©gories) : les
    cartes se lisent autour du titre â sous-titre (artiste), 'vendredi 11
    dÃ©cembre', '20 h 30', durÃ©e, description. Style lu dans <p class="professeur">
    ('Folk Blues'), non renseignÃ© pour tous les concerts."""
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
            r"(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})(?:er)?\s+([a-zÃ©Ã»Ã´Ã Ã®]+)", bloc)
        if not mois:
            continue
        mh = re.search(r"(\d{1,2})\s*h\s*(\d{2})", bloc)
        # PremiÃ¨re partie : ligne entre le titre et la date ('Djiben Sextet').
        artistes = titre_txt
        for l in apres:
            if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)", l, re.I):
                break
            if 0 < len(l) <= 60 and l.lower() != titre_txt.lower():
                artistes = f"{titre_txt} + {l}"
                break
        tete, complement = tete_affiche(titre_txt)
        # Style : <p class="professeur"> de la mÃªme carte (<article>).
        genre = url_bil = prix = ""
        statut = "AnnulÃ©" if re.search(r"annul", bloc, re.I) else ""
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
            # Badge 'BientÃ´t complet' (sonic-badge) : rendu en JS, donc parfois
            # absent du HTML statique ; on le prend s'il est lÃ .
            if ("bientÃ´t complet" in bloc.lower()
                    or (article.find(class_=re.compile("sonic-badge"))
                        and "bientÃ´t complet" in article.get_text(" ", strip=True).lower())):
                statut = "BientÃ´t complet"
        image, _ = _media_avant(t_el, cfg["url"])
        # Description : les longs paragraphes de la carte (date, heure, durÃ©e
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
    une ancre /fr/event/... par Ã©vÃ©nement, date 'sam 5. DÃ©c' juste avant."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : image/prix lus aprÃ¨s
    for a in soup.find_all("a", href=re.compile(r"/fr/event/[^/?#]+/?$")):
        href = urljoin(cfg["url"], a["href"])
        if href in vus:
            continue
        vus.add(href)
        h = a.find(["h1", "h2", "h3", "h4"])
        titre_txt = (h or a).get_text(" ", strip=True)
        if not titre_txt:
            continue
        avant, _ = _textes_bornes(a, avant=8, apres=4)
        # La date 'sam 5. DÃ©c' la plus PROCHE (avant = la plus proche d'abord) :
        # en parcourant l'ordre chronologique on hÃ©ritait de la date de la
        # carte prÃ©cÃ©dente (Death Angel/QueensrÃ¿che sur le mÃªme jour).
        jour, mois = _premiere_date(r"(?:lun|mar|mer|jeu|ven|sam|dim)\s*(\d{1,2})\.\s*([a-zÃ©Ã»Ã Ã´Ã®]+)",
                                    " ".join(avant))
        if not mois:
            continue
        # Titre + premiÃ¨res parties : 'Death Angel' + 'Vio-Lence Â· Xonor'
        # -> 'Death Angel + Vio-Lence + Xonor'.
        reste = a.get_text(" ", strip=True)
        if reste.lower().startswith(titre_txt.lower()):
            reste = reste[len(titre_txt):].strip(" Â·â¢+")
        parties = [p.strip() for p in re.split(r"\s*[Â·â¢]\s*|\s*\+\s*", reste) if p.strip()]
        image = _img_avant(a, cfg["url"])
        tete, complement = tete_affiche(titre_txt)
        ev = _evenement(
            nom, cfg, tete, " + ".join([titre_txt] + parties),
            date(annee_par_defaut(jour, mois), mois, jour), "",
            complement=complement, image=image, url_evenement=href)
        evenements.append(ev)
        en_attente.append((ev, href))
    # Fiches en parallÃ¨le : visuel du groupe si absent de la carte, et prix
    # affichÃ© sur la fiche en CHF ('CHF 39.50').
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
            # Tarif en euros des fiches ('52,97 â¬' dans un bdi WooCommerce).
            ev["prix"] = _prix_fiche(brut.replace("&nbsp;", " "))
    return evenements


def scraper_pmc(nom: str = "PMC Strasbourg") -> list[dict]:
    """Strasbourg Events (PMC + Parc Expo, site Drupal) : cartes 'Du JJ/MM/AA
    au JJ/MM/AA ### TITRE ...'. Le calendrier est PAGINÃ ('?page=N', 10
    cartes par page) : on suit les pages tant qu'elles rÃ©vÃ¨lent de nouvelles
    fiches (Hubert-FÃ©lix ThiÃ©faine n'apparaissait que page 4, d'oÃ¹ son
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
            break  # page dÃ©jÃ  vue : fin de pagination
        vus_url |= slugs
    soup = BeautifulSoup("".join(htmls), "html.parser")
    evenements, vus = [], set()
    en_attente = []  # (Ã©vÃ©nement, url de fiche) : billetterie lue aprÃ¨s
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
        tete, complement = tete_affiche(titre_txt)
        statut = "AnnulÃ©" if re.search(r"annul", texte, re.I) else ""
        # 'Du 05/02/27 au 06/02/27' (ThiÃ©faine, 2 soirs) : UNE date PAR JOUR.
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
    # l'affiche rÃ©elle de la fiche (<img src="/sites/default/files/...">,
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
        # Description : JSON-LD de la fiche, puis og:description (le teaser
        # du listing est tronquÃ©, la fiche porte le texte complet).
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
        # Horaire ('20h30') : les tÃ©lÃ©phones (03 88 ...) n'emploient pas de 'h'.
        if not ev.get("heure"):
            mh = re.search(r"\b(\d{1,2})\s*h\s*(\d{2})\b", texte_fiche)
            if mh and int(mh.group(1)) < 24:
                ev["heure"] = f"{int(mh.group(1)):02d}:{mh.group(2)}"
        # PrÃ©cision de salle ('Salle Erasme', 'Salle Schweitzer') quand la
        # fiche la mentionne ; sinon la ligne reste au lieu canonique PMC.
        if not ev.get("salle"):
            m_s = re.search(r"salle\s+(erasme|schweitzer)", texte_fiche, re.I)
            if m_s:
                ev["salle"] = f"Salle {m_s.group(1).capitalize()}"
    return evenements


def scraper_grenze(nom: str = "La Grenze") -> list[dict]:
    """La Grenze (Strasbourg) : tout est sur la page d'accueil, sans page dÃ©tail
    ni lien sortant. Le DOM rÃ©pÃ¨te la page (liste + popups) : d'oÃ¹ les doublons,
    on dÃ©doublonne donc par (date, titre). Blocs 'Samedi 12 dÃ©cembre /
    18h-20h / Concert / Gratos? / Titre / desc' â la ligne de tarif ('Gratos',
    'Carte blanche') est optionnelle, le titre est repÃ©rÃ© dans les popups
    ('<h2>Vendredi 18 dÃ©cembre - Titre</h2>'). Seule la catÃ©gorie 'Concert'
    est retenue (le filtre du site ne change pas l'URL)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    texte = soup.get_text("\n", strip=True)
    i = texte.lower().find("calendrier")
    if i >= 0:
        texte = texte[i:]
    lignes = [l.strip() for l in texte.split("\n") if l.strip()]
    # Popups '<h2>Vendredi 18 dÃ©cembre - Titre</h2>' : titres exacts (et date
    # du popup, qui peut porter deux jours 'Samedi 12 / Dimanche 13').
    titres_popup = {}
    for h in soup.find_all(["h2", "h3"]):
        t = h.get_text(" ", strip=True)
        avant, sep, apres = t.partition(" - ")
        if not sep:
            continue
        for m in re.finditer(r"(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})\s+"
                             r"([a-zÃ©Ã»Ã´Ã Ã®]+)", avant, re.IGNORECASE):
            mois = mois_depuis(m.group(3))
            if mois:
                titres_popup.setdefault((mois, int(m.group(2))), [])
                if apres.strip() not in titres_popup[(mois, int(m.group(2)))]:
                    titres_popup[(mois, int(m.group(2)))].append(apres.strip())
    TARIFS = {"gratos", "prix libre", "entrÃ©e libre", "carte blanche",
              "plein tarif", "sur inscription", "sur rÃ©servation"}
    cartes, courant = [], None
    for l in lignes:
        m = re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+(\d{1,2})\s+([a-zÃ©Ã»Ã´Ã Ã®]+)\s*$",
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
        # Titre : celui d'un popup de la mÃªme date (sinon 1re ligne hors tarif).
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
            m_inv = re.match(r"(.+?)\s+invite\s+(.+?)\s+(?:au|Ã  la|aux|Ã )\s+", titre, re.IGNORECASE)
            if m_inv:
                artistes = f"{m_inv.group(1)} + {m_inv.group(2)}"
        tete, _ = tete_affiche(titre)
        # Styles : parenthÃ¨ses 'Nom (Style / Ville)' de la case du concert
        # ('Dakor (Hip Hop / FR)', 'Lynx IRL (Rap Electro / Lille)') -> la
        # partie avant ' / ' est le style, aprÃ¨s c'est la ville/pays.
        styles = re.findall(r"\(([^()/]{2,40}?)\s*/\s*[^()]{1,40}?\)",
                            f"{artistes} {description}")
        genres = ", ".join(dict.fromkeys(s.strip() for s in styles))
        # Prix : lignes de tarif de la case ('Gratos', 'Prix libre', '12â¬'...).
        tarifs = [ch for ch in champs[i_t + 2:]
                  if ch.lower() in TARIFS or re.search(r"\d+\s*[â¬Â£]", ch)]
        prix = ", ".join(dict.fromkeys(tarifs))
        cle_ev = (date(annee_par_defaut(c["jour"], c["mois"]), c["mois"], c["jour"]).isoformat(),
                  titre.lower())
        if cle_ev in vus:
            continue  # la page rÃ©pÃ¨te la liste (popups) : pas de doublon
        vus.add(cle_ev)
        evenements.append(_evenement(
            nom, cfg, tete, artistes,
            date(annee_par_defaut(c["jour"], c["mois"]), c["mois"], c["jour"]),
            champs[i_t].split("-")[0].strip(), genres=genres, prix=prix,
            description=description))

    # Pages dÃ©tail (quand le site les expose, '/concerts/<slug>/') : groupes
    # en gras ('Nom (Style / Ville)'), horaire prÃ©cis ('20h30-23h59'), image,
    # billetterie (bouton 'RÃ©server' -> shotgun) et prix du bouton.
    def _slug(t: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", sans_accents(t).lower()).strip("-")

    liens_fiche = [urljoin(cfg["url"], a["href"]) for a in soup.find_all("a", href=True)
                   if re.search(r"/concerts?/.+", a["href"])]
    if liens_fiche:
        fiches = _fiches_parallele(liens_fiche, motif=r"(?i)grenze")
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
            ev["url_evenement"] = url_fiche
            # Groupes : une ligne en gras par groupe ('Mickle Muckle (Punk
            # minutieux / Caen)') -> artistes ' ; ' sÃ©parÃ©s Ã  l'Ã©criture.
            groupes = [s.get_text(" ", strip=True) for s in fiche.find_all("strong")]
            groupes = [g for g in groupes if g and len(g) <= 90
                       and not re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)",
                                        g, re.I)]
            if groupes:
                ev["artistes_brut"] = " + ".join(groupes)
                styles = re.findall(r"\(([^()/]{2,40}?)\s*/\s*[^()]{1,40}?\)",
                                    " ".join(groupes))
                ev["genres"] = ", ".join(dict.fromkeys(x.strip() for x in styles)) or ev["genres"]
            # Horaire prÃ©cis : '20h30-23h59' dans un titre de bloc de la fiche.
            h_horaire = next((h for h in fiche.find_all(["h2", "h3", "h4"])
                              if re.search(r"\d{1,2}h\d{2}", h.get_text(" ", strip=True))), None)
            if h_horaire:
                m_h = re.search(r"(\d{1,2})h(\d{2})", h_horaire.get_text(" ", strip=True))
                ev["heure"] = f"{int(m_h.group(1)):02d}:{m_h.group(2)}"
            # Image, billetterie ('RÃ©server') et prix du bouton.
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
                m_p = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*â¬", a_bil.get_text(" ", strip=True))
                if m_p:
                    ev["prix"] = f"{m_p.group(1)} â¬"
            if not ev["prix"] and re.search(r"(?i)gratuit|gratos", fiche.get_text(" ", strip=True)):
                ev["prix"] = "Gratuit"
    return evenements


def scraper_chouc(nom: str = "Choucrouterie") -> list[dict]:
    """ThÃ©Ã¢tre de la Choucrouterie : page saison, cartes 'TITRE' + date en
    majuscules ('VENDREDI 05 MARS - 20H30', 'LES 21 ET 22 AVRIL - 20H30',
    'DU 21 AU 23 MAI') + lien RÃ©server vers la billetterie. On ne garde que
    les blocs oÃ¹ 'concert' figure dans le titre ou le sous-titre."""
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
        # Titre : heading le plus proche avant le lien, sans franchir la carte prÃ©cÃ©dente.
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
            statut="AnnulÃ©" if "ANNUL" in bloc else "",
            complement=complement, url_billetterie=lien))
    return evenements


@_avec_relais_si_vide
def scraper_autrecanal(nom: str = "Autre Canal") -> list[dict]:
    """L'Autre Canal (Nancy), thÃ¨me Drupal 'sonic'. Cartes = <a class=
    mosaique-evt-item href=/agenda/<slug>> portant tout : spans evt-date-num
    ('12') + evt-date-mois ('/12', PAS d'annÃ©e -> dÃ©duite), titre
    h3.mosaique-evt-titre, 2e artiste .mosaique-evt-sous-titre, styles
    .evt-tags-item ('Concert' Ã©cartÃ©, 'Metal' gardÃ©), images lazy
    (data-srcset/noscript). Heure sur la fiche ('Ouverture des portes... Ã 
    20h') : les fiches sont relues (h2.node-artiste-titre = artistes)."""
    cfg = SOURCES[nom]
    soup = BeautifulSoup(_get_rendu(cfg["url"], r"mosaique-evt-item|evt-date-num"),
                         "html.parser")
    cartes = [a for a in soup.find_all("a", href=re.compile(r"/agenda/.+"))
              if a.find(class_="evt-date-num") is not None]
    # Fiches : artistes (h2.node-artiste-titre) et heure ('... Ã  20h').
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
        # L'agenda liste TOUT (marchÃ©s, ateliers, scolaires, masterclass) : on
        # ne garde que les cartes taggÃ©es 'Concert' ; les autres tags sont les
        # styles ('Metal'...).
        if not any(t.lower() == "concert" for t in tags):
            continue
        genres = " ".join(t for t in tags if t.lower() != "concert")
        complement = sous_titre
        statut_el = carte.find(class_="statut-places")
        if statut_el is not None:
            txt_statut = statut_el.get_text(" ", strip=True)
            if "place" in txt_statut.lower():
                complement = f"{sous_titre} Â· {txt_statut}".strip(" Â·")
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


# Genres affichÃ©s par le site du Gueulard Plus (taxonomy du filtre, dÃ©jÃ 
# normalisÃ©s) : ces lignes-lÃ  sont des styles, jamais des titres.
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
    """Prix prÃ©vente des fiches du Gueulard Plus (plateforme Sonic) : le
    composant <sonic-price-select dataprovider='sessions/ID?...prices...'>
    charge les tarifs en JSON depuis l'API du site, ils ne sont PAS dans le
    HTML de la fiche (le listing n'affiche que 'gratuit' ou '1 â¬'). On relit
    ce JSON ; on prÃ©fÃ¨re le tarif 'prÃ©vente'/'normal', sinon le moins cher
    affichÃ© ('Ã  partir de' quand plusieurs tarifs cohabitent)."""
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
        return f"Ã  partir de {min(choisies):g} â¬"
    return f"{min(choisies):g} â¬"


@_avec_relais_si_vide
def scraper_gueulard(nom: str = "Le Gueulard Plus") -> list[dict]:
    """Le Gueulard Plus (Nilvange), site refait (Supersoniks) : cartes
    <a href=/agenda/<slug>> dont le texte enchaÃ®ne jour ('Jeu.'), numÃ©ro
    ('10'), mois ('dÃ©cembre'), mois abrÃ©gÃ© ('DÃ©c.'), annÃ©e, heure ('20:00'),
    type ('Concert'), genres, puis les artistes ('ÃO' puis '+ FloÃ¨mee', ou
    'SarÄb + La Flemme' sur une ligne), des mentions de production
    ('En accord avec...', 'prÃ©sentent') et un tarif Ã©ventuel. On saute les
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
                      r"([a-zÃ©Ã»Ã´Ã ]+)\.?\s+(?:[a-zÃ©Ã»Ã´Ã ]+\.?\s+)?(20\d\d)\s+"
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
                                 r"|pr[Ã©e]sentent|pr[Ã©e]sente\b", l, re.I)
                    or re.fullmatch(r"\+?\s*premi[Ã¨e]re partie", l, re.I)):
                continue
            if l.startswith("+"):
                if "premiÃ¨re partie" not in l.lower():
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
        statut = "ReportÃ©" if re.search(r"\breport", carte.get_text(" ", strip=True),
                                        re.I) else ""
        evenements.append(_evenement(
            nom, cfg, titre, artistes_brut, date_ev, heure,
            # pas de genres exploitables sur ce site : lignes de styles
            # Ã©cartÃ©es plus haut, la catÃ©gorie se dÃ©duit du titre dans
            # _evenement.
            genres="", statut=statut,
            image=image, url_evenement=urljoin(cfg["url"], carte["href"])))
    # Prix + description depuis les fiches : le listing n'affiche que
    # 'gratuit'/'1 â¬' (le vrai tarif vit dans l'API Sonic, voir
    # _prix_sonic) et la vraie description est dans le bloc Drupal
    # 'field--name-field-texte' de la fiche (l'og:description est gÃ©nÃ©rique).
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


# CatÃ©gories MEC de See You Soon considÃ©rÃ©es comme de la musique (sans
# accents, minuscules). Humour, Stand-up, Spectacle, Emission : Ã©cartÃ©s.
CATEGORIES_MUSIQUE_SY = {
    "concert", "rap", "metal", "rock", "pop", "electro", "reggae", "reggaeton",
    "rnb", "folk", "soul", "world", "dancehall", "festival",
}

# Grandes salles gardÃ©es pour See You Soon : (mots Ã  retrouver dans la fin du
# slug, salle canonique, ville, dÃ©partement). Le slug REST se termine par
# 'salle-ville' ('ultra-vomit-1er-octobre-2027-edn-sausheim').
SALLES_SEE_YOU_SOON = [
    ("zenith europe", "ZÃ©nith de Strasbourg Europe", "Strasbourg, France", "67 â Bas-Rhin"),
    ("zenith strasbourg", "ZÃ©nith de Strasbourg Europe", "Strasbourg, France", "67 â Bas-Rhin"),
    ("zenith grand nancy", "ZÃ©nith de Nancy", "MaxÃ©ville, France", "54 â Meurthe-et-Moselle"),
    ("zenith nancy", "ZÃ©nith de Nancy", "MaxÃ©ville, France", "54 â Meurthe-et-Moselle"),
    ("maison bleue", "La Maison Bleue", "Strasbourg, France", "67 â Bas-Rhin"),
    ("pmc strasbourg", "PMC", "Strasbourg, France", "67 â Bas-Rhin"),
    ("palais des congres strasbourg", "PMC", "Strasbourg, France", "67 â Bas-Rhin"),
    ("point d eau", "Le Point d'Eau", "Ostwald, France", "67 â Bas-Rhin"),
    ("point deau", "Le Point d'Eau", "Ostwald, France", "67 â Bas-Rhin"),
    ("dome mutzig", "Le DÃ´me", "Mutzig, France", "67 â Bas-Rhin"),
    ("galaxie amneville", "Le Galaxie AmnÃ©ville", "AmnÃ©ville, France", "57 â Moselle"),
    ("autre canal", "L'Autre Canal", "Nancy, France", "54 â Meurthe-et-Moselle"),
    ("poirel", "Salle Poirel", "Nancy, France", "54 â Meurthe-et-Moselle"),
    ("espace grun", "Espace GrÃ¼n", "Cernay, France", "68 â Haut-Rhin"),
    ("edn sausheim", "Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    ("dolfus noack", "Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    ("eden sausheim", "Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    ("parc des expositions colmar", "Parc des Expositions", "Colmar, France", "68 â Haut-Rhin"),
    ("sinne mulhouse", "ThÃ©Ã¢tre de la Sinne", "Mulhouse, France", "68 â Haut-Rhin"),
    ("pierre messmer", "Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 â Moselle"),
    ("pierre messner", "Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 â Moselle"),
    ("salamandre", "La Salamandre", "Strasbourg, France", "67 â Bas-Rhin"),
    ("noumatrouff", "Le Noumatrouff", "Mulhouse, France", "68 â Haut-Rhin"),
    ("arenes metz", "Les ArÃ¨nes de Metz", "Metz, France", "57 â Moselle"),
    ("laiterie", "La Laiterie Strasbourg", "Strasbourg, France", "67 â Bas-Rhin"),
]

MOIS_SLUG = {"janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
             "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
             "decembre": 12}


def scraper_seeyousoon(nom: str = "See You Soon") -> list[dict]:
    """See You Soon (producteur strasbourgeois) : API REST WordPress (type
    d'Ã©vÃ©nements MEC), plus robuste que la page rendue et son bouton
    'Afficher plus' (ici, pagination JSON). Chaque item porte le titre, la
    description HTML (content.rendered), les catÃ©gories (Concert, Rap,
    Humour...), les artistes (mec_speaker) et un slug
    'artiste-14-avril-2027-salle-ville' qui donne la date et la salle.
    Seules les grandes salles listÃ©es (SALLES_SEE_YOU_SOON) sont gardÃ©es ;
    horaire, prix, billetterie et visuel sont lus sur la fiche par
    l'enrichissement."""
    cfg = SOURCES[nom]
    base = cfg.get("api", "https://seeyousoon.info/wp-json/wp/v2/mec-events")
    # CatÃ©gories MEC : ids -> noms (1 seule page : moins de 30 catÃ©gories).
    cats = {}
    try:
        for c in _get_json("https://seeyousoon.info/wp-json/wp/v2/mec_category?per_page=100"):
            if isinstance(c, dict) and c.get("id") is not None:
                cats[c["id"]] = c.get("name", "")
    except Exception:
        pass  # pas de filtre par catÃ©gorie si l'API refuse : le filtre salles reste
    noms_speakers = {}
    evenements, vus = [], set()
    for page in (1, 2, 3, 4, 5, 6):
        try:
            items = _get_json(f"{base}?per_page=50&page={page}")
        except requests.RequestException:
            # L'API WordPress renvoie une 400 au-delÃ  de la derniÃ¨re page :
            # c'est simplement la fin du listing, on arrÃªte proprement.
            break
        if not isinstance(items, list) or not items:
            break
        for item in items:
            slug = item.get("slug") or ""
            m = re.search(r"(?:^|-)(\d{1,2}|1er)-(" + "|".join(MOIS_SLUG) + r")-(20\d\d)-(.+)$", slug)
            if not m:
                continue  # pages d'artistes, Ã©vÃ©nements sans date dans le slug
            jour = 1 if m.group(1) == "1er" else int(m.group(1))
            try:
                date_ev = date(int(m.group(3)), MOIS_SLUG[m.group(2)], jour)
            except ValueError:
                continue
            fin = re.sub(r"[^a-z0-9]+", " ", sans_accents(m.group(4))).strip()
            # 'all(... in fin.split())' : chaque mot de la salle doit Ãªtre
            # prÃ©sent ('parc des expositions colmar' -> 'parc ... colmar').
            salle_trouvee = next((s for s in SALLES_SEE_YOU_SOON
                                  if all(mot in fin.split() for mot in s[0].split())), None)
            if salle_trouvee is None:
                continue  # salle hors pÃ©rimÃ¨tre
            _, salle, ville, dept = salle_trouvee
            titre = nettoyer_html((item.get("title") or {}).get("rendered") or "")
            if not titre or not re.search(r"[a-zÃ -Ã¿]", titre, re.IGNORECASE):
                continue
            cle = (date_ev.isoformat(), normaliser(titre), normaliser(salle))
            if cle in vus:
                continue
            vus.add(cle)
            # CatÃ©gories MEC : ids -> noms ; on ne garde que la musique.
            noms_cats = [cats.get(c, c) if isinstance(c, str) else cats.get(c, "")
                         for c in (item.get("mec_category") or [])]
            noms_cats = [c for c in noms_cats if c]
            if noms_cats and not any(sans_accents(c).lower() in CATEGORIES_MUSIQUE_SY
                                     for c in noms_cats):
                print(f" [seeyousoon] Ã©cartÃ© (hors musique : {', '.join(noms_cats)}) : {titre}")
                continue
            genres = ", ".join(dict.fromkeys(noms_cats))
            # Description : le content REST est le vrai texte de prÃ©sentation.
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


# FiabilitÃ© des sources pour arbitrer les doublons inter-sources (la 1re est
# la plus fiable) : les sites de salles d'abord (info venue de la salle elle-
# mÃªme), les producteurs multi-salles ensuite (fiches parfois moins Ã  jour).
FIABILITE = [
    "Laiterie", "ZÃ©nith Strasbourg", "ZÃ©nith Nancy", "Galaxie AmnÃ©ville",
    "ArÃ¨nes de Metz", "Grillen", "Point d'Eau", "Maison Bleue", "MolodoÃ¯",
    "Halle VerriÃ¨re", "Noumatrouff", "Dominicains", "Tanzmatten", "La Grenze",
    "Choucrouterie", "Z7 Pratteln", "MarchÃ© Off", "Zone51",
    "Espace Django", "Salle Europe Colmar", "Illiade", "L'Autre Canal",
    "Le Gueulard Plus", "Eden Sausheim", "Headbang", "PMC Strasbourg",
    "See You Soon", "Label LN",
]


def rang_source(nom: str) -> int:
    """Position dans l'ordre de fiabilitÃ© (hors liste : la moins fiable)."""
    return FIABILITE.index(nom) if nom in FIABILITE else len(FIABILITE)


# DÃ©partements des villes suivies sur les tournÃ©es Label LN (lieu = la ville,
# la salle exacte n'Ã©tant pas structurellement identifiable).
DEPTS_LABEL_LN = {
    "strasbourg": "67 â Bas-Rhin", "mutzig": "67 â Bas-Rhin",
    "colmar": "68 â Haut-Rhin", "sausheim": "68 â Haut-Rhin",
    "nancy": "54 â Meurthe-et-Moselle", "ludres": "54 â Meurthe-et-Moselle",
    "metz": "57 â Moselle", "amnÃ©ville": "57 â Moselle",
    "thionville": "57 â Moselle",
}


@_avec_relais_si_vide
def scraper_labelln(nom: str = "Label LN") -> list[dict]:
    """Label LN (producteur multi-villes) : la page 'Concert' liste des liens
    /spectacle,<id>,<slug>.html dont le TEXTE porte les dates de chaque Ã©tape
    ('06/02 Strasbourg ven. 6 fÃ©vrier 2027', salle en gras derriÃ¨re). On ne
    garde que les Ã©tapes dans les villes suivies (villes_gardees de la config)
    ; le titre vient du slug de l'URL ('garou-solo' -> 'Garou Solo'). Une
    Ã©tape = un Ã©vÃ©nement (mÃªme lien rÃ©pÃ©tÃ©) ; le rendu navigateur est
    nÃ©cessaire, l'enrichissement lit les fiches pour description/prix."""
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
        # Nouveau format : chaque Ã©tape = '09/12 ThÃ©Ã¢tre de Champagne Troyes
        # Mer 09 DÃ©cembre 2026 ThÃ©Ã¢tre de Champagne Troyes' (nom complet de la
        # salle AVANT le jour de semaine). On cherche les dates dans le texte
        # du lien et on prend la salle juste devant le jour.
        texte = a.get_text(" ")
        for m in re.finditer(r"\b(?:lun|mar|mer|jeu|ven|sam|dim)\w*\.?\s+(\d{1,2})\s+"
                             r"([a-zÃ©Ã»Ã´Ã ]+)\s+(20\d\d)\b", texte, re.IGNORECASE):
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
                # Billetterie = la fiche spÃ©cifique du concert sur le site du
                # producteur ; JAMAIS la page gÃ©nÃ©rique /billetterie.html que
                # l'enrichissement trouvait dans le menu et Ã©crasait le lien.
                url_billetterie=url_ev))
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
    }
    evenements = []
    # 6 sources en parallÃ¨le (le scraping est de la pure I/O) : la collecte
    # complÃ¨te passe de ~13 min sÃ©quentielles Ã  ~2-3 min. Au-delÃ  de 6, on
    # risque des blocages cÃ´tÃ© sites (et leurs robots.txt).
    with ThreadPoolExecutor(max_workers=6) as pool:
        emplois = {}
        # Sites lourds D'ABORD (rendu navigateur + relais + fiches en sÃ©rie) :
        # ils dÃ©marrent pendant que les 6 threads sont libres ; les sites
        # rapides tournent derriÃ¨re et rattrapent les lents en fin de course.
        lourds = {"Tanzmatten", "La Grenze", "Autre Canal", "Maison Bleue",
                  "See You Soon", "Headbang", "Eden Sausheim",
                  "Le Gueulard Plus", "Salle Europe Colmar"}
        for nom_cfg in sorted(SOURCES, key=lambda n: n not in lourds):
            cfg = SOURCES[nom_cfg]
            parseur = PARSEURS.get(cfg.get("parseur", ""))
            if parseur:
                emplois[nom_cfg] = pool.submit(parseur, nom_cfg)
        for nom_cfg, emploi in emplois.items():
            try:
                trouves = emploi.result() or []  # None (parseur buguÃ©) -> []
                print(f"[collecte] {nom_cfg} : {len(trouves)} Ã©vÃ©nement(s).")
                if not trouves:
                    print(f"           â³ 0 Ã©vÃ©nement : site changÃ© ou robot bloquÃ©. "
                          f"Tester : python scraper/main.py --dump \"{nom_cfg}\"")
                evenements += trouves
            except Exception as erreur:  # une salle en Ã©chec ne bloque pas les autres
                print(f"[collecte] {nom_cfg} : ÃCHEC ({erreur})")
                # Trace complÃ¨te : sans elle, un message vague ('NoneType has
                # no len()') ne dit pas LA ligne en cause.
                traceback.print_exc()
    return evenements
