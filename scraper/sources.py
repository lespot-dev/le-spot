"""Parseurs des sites de salles. Chaque parseur renvoie une liste de dictionnaires Événement."""
import re
import time
from datetime import date

import requests
from bs4 import BeautifulSoup, NavigableString
from urllib.parse import urljoin

from config import LIEUX_CANONIQUES, SOURCES
from normalize import detecter_categorie, groupe_valide, normaliser, sans_accents, tete_affiche

MOIS_FR = {
    "janvier": 1, "janv": 1, "fevrier": 2, "fevr": 2, "mars": 3,
    "avril": 4, "avr": 4, "mai": 5, "juin": 6, "juillet": 7, "juil": 7,
    "aout": 8, "septembre": 9, "sept": 9, "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11, "decembre": 12, "dec": 12,
}

HEADERS = {"User-Agent": "LeSpot-Aggregateur/1.0 (contact:lespot.musique@gmail.com)"}


def http_get(url: str) -> str:
    reponse = requests.get(url, headers=HEADERS, timeout=30)
    reponse.raise_for_status()
    return reponse.text


def parser_date_fr(ligne: str):
    """'Lundi 30 novembre 2026' -> date(2026, 11, 30)."""
    m = re.search(r"(\d{1,2})\s+([a-zéûôà]+)\s*(\d{4})?", ligne.lower())
    if not m:
        return None
    mois = MOIS_FR.get(sans_accents(m.group(2)))
    if not mois:
        return None
    annee = int(m.group(3)) if m.group(3) else date.today().year
    try:
        return date(annee, mois, int(m.group(1)))
    except ValueError:
        return None


# ---------- images et liens de cartes ----------

def _nettoyer_img(img, url_page: str) -> str:
    """URL propre de l'affiche d'une carte, ou '' (icônes, logos, data:...)."""
    src = img.get("src") or img.get("data-src") or ""
    if not src or src.startswith(("data:", "blob:")) or src.endswith(".svg"):
        return ""
    bas = src.lower()
    if any(mot in bas for mot in ("logo", "icone", "icon-", "banner", "avatar", "pixel")):
        return ""
    src = urljoin(url_page, src.strip())
    # Retire les suffixes de recadrage : '-350x524.jpg' -> '.jpg'
    return re.sub(r"-\d{2,4}x\d{2,4}(\.[a-z0-9]+)(?:\?.*)?$", r"\1", src, flags=re.IGNORECASE)


def _choisir_image(carte, url_page: str) -> str:
    """Première image utile de la carte (l'affiche)."""
    for img in carte.find_all("img"):
        src = _nettoyer_img(img, url_page)
        if src:
            return src
    return ""


def _media_avant(el, url_page: str, arret=("h2", "h3", "h4")) -> tuple[str, str]:
    """(image, lien) de la carte qui précède l'élément titre.

    Dans ces sites, la carte (image + lien) précède toujours son titre dans le
    DOM : on remonte donc les éléments précédents jusqu'au titre d'une autre
    carte, en retenant la première image et le premier lien rencontrés.
    """
    image, lien = "", ""
    node = el.previous_element
    while node is not None:
        nom = getattr(node, "name", "")
        if nom in arret:
            break
        if nom == "img" and not image:
            image = _nettoyer_img(node, url_page)
        elif nom == "a" and not lien and node.get("href"):
            lien = urljoin(url_page, node["href"])
        node = node.previous_element
    return image, lien


def _img_avant(el, url_page: str) -> str:
    """Image de la carte qui précède l'élément (sans limite de titre)."""
    image, _ = _media_avant(el, url_page, arret=())
    return image


def annee_par_defaut(jour: int, mois: int) -> int:
    """Année d'un événement affiché sans année : cette année si la date est
    à venir (aujourd'hui inclus), sinon l'année suivante."""
    aujourdhui = date.today()
    if (mois, jour) >= (aujourdhui.month, aujourdhui.day):
        return aujourdhui.year
    return aujourdhui.year + 1


def lieu_canonique(texte: str, defaut: dict) -> dict:
    """Cherche une salle connue (config.LIEUX_CANONIQUES) dans un texte ;
    sinon renvoie le lieu par défaut de la source."""
    cle = sans_accents(texte or "").lower()
    for alias, (salle, ville, dept) in LIEUX_CANONIQUES.items():
        if sans_accents(alias).lower() in cle:
            return {"lieu": salle, "ville": ville, "departement": dept}
    return {"lieu": defaut.get("lieu", ""), "ville": defaut.get("ville", ""),
            "departement": defaut.get("dept", "")}


def _evenement(nom_source: str, cfg: dict, titre: str, artistes_brut: str,
               date_ev, heure: str, categorie: str = "", genres: str = "",
               statut: str = "", complement: str = "", image: str = "",
               lieu: dict | None = None, url_billetterie: str = "") -> dict:
    """Dictionnaire Événement standard, commun à tous les parseurs."""
    ou = lieu or {"lieu": cfg["lieu"], "ville": cfg["ville"], "departement": cfg.get("dept", "")}
    return {
        "titre": titre,
        "complement": complement,
        "artistes_brut": artistes_brut,
        "date": date_ev.isoformat(),
        "heure": heure,
        "lieu": ou["lieu"],
        "ville": ou["ville"],
        "departement": ou["departement"],
        "categorie": categorie,
        "type": "Festival" if "festival" in artistes_brut.lower() else "Concert",
        "source": nom_source,
        "url_billetterie": url_billetterie,
        "image": image,
        "genres": genres,
        "statut_billetterie": statut,
        "google_event_id": "",
    }


def scraper_laiterie(nom: str = "Laiterie") -> list[dict]:
    """Parse la programmation de la Laiterie.

    Chaque concert est un bloc <a href=".../la-laiterie/evenements/..."> qui contient
    TOUTE la fiche : l'affiche, la ligne date+heure ('Jeudi 21 janvier 2027 19h00'),
    le <h4>titre</h4>, le <h5>+ première(s) partie(s)</h5>, la ligne '#genres' et
    'Laiterie, Grande Salle'. On parse donc à l'intérieur de chaque lien : dans le
    HTML la date précède le titre, l'ancienne version qui cherchait la date APRÈS
    le <h4> tombait sur la ligne courte répétée ('Jeudi 21 janvier'), d'où les
    horaires manquants. Pagination en /page/N/.
    """
    evenements = []
    vus = set()
    cfg = SOURCES[nom]
    page = 1
    while page <= 20:  # garde-fou anti-boucle infinie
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

            # 1) La ligne date+heure COMPLÈTE de la carte (avec année et heure).
            date_heure_brut = ""
            for ligne in lignes:
                if re.match(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b",
                            ligne, re.IGNORECASE) \
                        and re.search(r"\d{4}\s+\d{1,2}h\d{2}", ligne, re.IGNORECASE):
                    date_heure_brut = ligne
                    break
            m = re.search(r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s+(\d{1,2})h(\d{2})",
                          date_heure_brut, re.IGNORECASE)
            if not m:
                continue
            mois = MOIS_FR.get(sans_accents(m.group(2)))
            if not mois:
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            heure = f"{int(m.group(4)):02d}:{m.group(5)}"  # '19h00' -> '19:00'

            # 2) Premières parties, genres, statut.
            support_el = carte.find("h5")
            support_brut = support_el.get_text(" ", strip=True) if support_el else ""
            genres = ""
            statut = ""
            for ligne in lignes:
                if ligne.startswith("#") and not genres:
                    genres = ligne.lstrip("#").strip()
                elif ligne.upper() == "COMPLET":
                    statut = "Complet"
                elif "ANNUL" in ligne.upper():
                    statut = "Annulé"

            # 3) Artistes : tête d'affiche + premières parties, sans mentions vides.
            artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
            if support_brut:
                support = re.sub(r"^\+\s*", "", support_brut)
                artistes += [g.strip() for g in re.split(r"\s+\+\s+", support) if g.strip()]
            artistes = [a for a in artistes if groupe_valide(a)]
            if not artistes:
                continue
            artistes_brut = " + ".join(artistes)

            cle = (date_ev.isoformat(), artistes_brut.lower())
            if cle in vus:
                continue
            vus.add(cle)

            evenements.append({
                "titre": titre,
                "complement": complement,
                "artistes_brut": artistes_brut,
                "date": date_ev.isoformat(),
                "heure": heure,
                "lieu": cfg["lieu"],
                "ville": cfg["ville"],
                "departement": cfg.get("dept", ""),
                "categorie": detecter_categorie(genres),
                "type": "Festival" if "festival" in artistes_brut.lower() else "Concert",
                "source": "Laiterie",
                "url_billetterie": urljoin(url, carte.get("href", "")),
                "image": _choisir_image(carte, url),
                "genres": genres,
                "statut_billetterie": statut,
                "google_event_id": "",
            })
            nouveaux += 1
        if nouveaux == 0:
            break
        page += 1
    if not evenements:
        raise RuntimeError(
            "Laiterie : 0 événement parsé. La structure du site a probablement changé : "
            "lancer 'python scraper/main.py --dump' pour voir le texte brut de la page.")
    return evenements


def _textes_voisins(el, avant=6, apres=6) -> tuple[list[str], list[str]]:
    """(lignes de texte avant l'élément, lignes après), les plus proches d'abord."""
    lignes_avant, lignes_apres = [], []
    node = el.previous_element
    while node is not None and len(lignes_avant) < avant:
        if isinstance(node, NavigableString) and str(node).strip():
            lignes_avant.append(str(node).strip())
        node = node.previous_element
    node = el.next_element
    while node is not None and len(lignes_apres) < apres:
        if isinstance(node, NavigableString) and str(node).strip():
            lignes_apres.append(str(node).strip())
        node = node.next_element
    return lignes_avant, lignes_apres


def scraper_zenith(nom: str) -> list[dict]:
    """Parseur commun au réseau : Zénith Strasbourg/Nancy, Le Galaxie,
    Les Arènes de Metz.

    Chaque page liste deux fois les événements : cartes (image liée, type,
    titre, date, statut Annulé/Reporté) puis liste détaillée (titre, date -
    heure). On parse les deux, on filtre par type, et on fusionne par
    (date, titre) en gardant l'horaire quand il existe. L'image et la page
    de l'événement sont prises dans la carte qui précède chaque titre.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    types_ret = {t.lower() for t in cfg.get("types", ["Concert"])}
    TYPES_POSSIBLES = re.compile(
        r"^(ballet|cin[ée][- ]concert|com[ée]die musicale|concert.*|convention|danse"
        r"|festival|événement|humour|one (?:man|woman) show|salon|spectacle(?: musical)?"
        r"|sport.*|théâtre)$", re.IGNORECASE)
    collecte = {}

    for titre_el in soup.find_all(["h2", "h3"]):
        titre = titre_el.get_text(" ", strip=True)
        if not titre or len(titre) > 120:
            continue
        avant, apres = _textes_voisins(titre_el, avant=4, apres=12)
        type_ligne = avant[0] if avant and TYPES_POSSIBLES.match(avant[0]) else ""
        if type_ligne.lower() not in types_ret:
            continue
        texte_apres = "\n".join(apres).lower()
        statut = ""
        if "annulé" in texte_apres:
            statut = "Annulé"
        elif "reporté" in texte_apres:
            statut = "Reporté"
        date_ev, heure = None, ""
        complement = ""
        for i, ligne in enumerate(apres):
            m = re.match(r"^(?:(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+)?"
                         r"(\d{1,2})\s+([a-zéûôà.]+)\s+(\d{4})"
                         r"(?:\s*[-–:]\s*(\d{1,2}h\d{2}|\d{2}:\d{2}))?\s*$", ligne, re.IGNORECASE)
            if not m:
                m = re.match(r"^Du (\d{1,2}) au \d{1,2}\s+([a-zéûôà.]+)\.?\s+(\d{4})\s*$",
                             ligne, re.IGNORECASE)
                if not m:
                    continue
            mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
            if not mois:
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                continue
            if m.lastindex and m.lastindex >= 4 and m.group(4):
                heure = m.group(4).replace("h", ":")
            # Sous-titre éventuel entre le titre et la date (liste détaillée).
            for ligne_avant in apres[:i]:
                if ligne_avant.lower() in ("réserver", "annulé", "reporté", "gratuit") \
                        or TYPES_POSSIBLES.match(ligne_avant):
                    continue
                if len(ligne_avant) <= 90:
                    complement = ligne_avant
            break
        if date_ev is None:
            continue
        image, lien = _media_avant(titre_el, cfg["url"])
        cle = (date_ev.isoformat(), titre.lower())
        ev = _evenement(nom, cfg, titre, titre, date_ev, heure,
                        categorie="Flow" if "rap" in type_ligne.lower() else "",
                        genres=type_ligne, statut=statut, complement=complement,
                        image=image, url_billetterie=lien)
        if cle in collecte:
            if heure and not collecte[cle]["heure"]:
                collecte[cle]["heure"] = ev["heure"]
            if statut and not collecte[cle]["statut_billetterie"]:
                collecte[cle]["statut_billetterie"] = statut
            if complement and not collecte[cle]["complement"]:
                collecte[cle]["complement"] = complement
            if image and not collecte[cle]["image"]:
                collecte[cle]["image"] = image
            if lien and not collecte[cle]["url_billetterie"]:
                collecte[cle]["url_billetterie"] = lien
        else:
            collecte[cle] = ev
    return list(collecte.values())


def scraper_grillen(nom: str = "Grillen") -> list[dict]:
    """Parse l'agenda du Grillen.

    Carte : image + '09 décembre * * * 18h30' liés vers la page de l'événement /
    <h2>titre par organisateur</h2> / lien 'Je réserve'. Les reports sont
    libellés 'REPORT : ...' avec la nouvelle date (et souvent la nouvelle
    salle) dans la description.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements = []
    for t_el in soup.find_all(["h2", "h3"]):
        titre_brut = t_el.get_text(" ", strip=True)
        if not titre_brut or len(titre_brut) > 140:
            continue
        avant, apres = _textes_voisins(t_el, avant=6, apres=8)
        heure, date_ev = "", None
        for ligne in avant:  # les plus proches du titre d'abord : heure puis date
            if not heure and re.match(r"^\d{1,2}h\d{2}$", ligne):
                heure = ligne.replace("h", ":")
                continue
            m = re.match(r"^(\d{1,2})\s*([a-zéûôà]+)(?:\s+(20\d\d))?\s*$", ligne, re.IGNORECASE)
            if m and MOIS_FR.get(sans_accents(m.group(2))):
                mois = MOIS_FR[sans_accents(m.group(2))]
                jour = int(m.group(1))
                annee = int(m.group(3)) if m.group(3) else annee_par_defaut(jour, mois)
                try:
                    date_ev = date(annee, mois, jour)
                except ValueError:
                    date_ev = None
                break
        if date_ev is None:
            continue
        genre = apres[0] if apres and len(apres[0]) <= 24 else ""
        titre = re.sub(r"\s+par\s*[^+]*$", "", titre_brut).strip() or titre_brut
        tete, complement_auto = tete_affiche(titre)
        statut = ""
        complement = complement_auto
        lieu = None
        if re.match(r"^report\b", titre, re.IGNORECASE):
            statut = "Reporté"
            description = " ".join(apres)
            m = re.search(r"report[ée]s?\s+au\s+(\d{1,2})\s+([a-zéûôà]+)(?:\s+(20\d\d))?",
                          description, re.IGNORECASE)
            if m:
                mois = MOIS_FR.get(sans_accents(m.group(2)))
                if mois:
                    jour = int(m.group(1))
                    annee = int(m.group(3)) if m.group(3) else annee_par_defaut(jour, mois)
                    try:
                        nouvelle = date(annee, mois, jour)
                        complement = (f"Initialement le {date_ev.strftime('%d/%m/%Y')} "
                                      f"— reporté au {nouvelle.strftime('%d/%m/%Y')}")
                        lieu = lieu_canonique(description, cfg)
                        date_ev = nouvelle
                    except ValueError:
                        pass
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
        if not artistes:
            continue
        image, lien = _media_avant(t_el, cfg["url"])
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            categorie=detecter_categorie(genre), genres=genre,
            statut=statut, complement=complement, lieu=lieu,
            image=image, url_billetterie=lien))
    # Dédoublonnage (même date + même titre) au cas où.
    vus, uniques = set(), []
    for ev in evenements:
        cle = (ev["date"], ev["titre"].lower())
        if cle in vus:
            continue
        vus.add(cle)
        uniques.append(ev)
    return uniques


def scraper_headbang(nom: str = "Headbang") -> list[dict]:
    """Parse l'agenda Headbang (metal, salles multiples).

    Chaque carte est un lien <a href="/events/..."> précédé de son image :
    'mer. 09 décembre 2026' / titre / 'Salle — Ville (68)'. Le bloc est répété
    trois fois par carte (versions du site) : dédoublonné par URL.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    DEPT_FR = {"67": "67 – Bas-Rhin", "68": "68 – Haut-Rhin",
               "57": "57 – Moselle", "54": "54 – Meurthe-et-Moselle"}
    evenements, vus = [], set()
    for a_el in soup.find_all("a", href=re.compile(r"/events/")):
        lignes = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes) < 3:
            continue
        url_ev = urljoin(cfg["url"], a_el.get("href", ""))
        if url_ev in vus:
            continue
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\.?\s+"
                     r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", lignes[0], re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre, lieu_texte = lignes[1], lignes[2]
        tete, complement = tete_affiche(titre)
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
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
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, "",
            categorie=detecter_categorie("metal"), genres="Metal",
            complement=complement, lieu=ou,
            image=_img_avant(a_el, cfg["url"]), url_billetterie=url_ev))
    return evenements


def scraper_maison_bleue(nom: str = "Maison Bleue") -> list[dict]:
    """Parse l'agenda de La Maison Bleue.

    Carte : <img> liée vers la page de l'événement / genre / <h4>titre lié</h4> /
    date / 'Réserver' (ou 'Annulé', 'Gratuit'). Genres exclus (karaoké,
    spectacles...) configurés dans SOURCES.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    exclus = {g.lower() for g in cfg.get("genres_exclus", [])}
    evenements, vus = [], set()
    for t_el in soup.find_all(["h3", "h4"]):
        titre = t_el.get_text(" ", strip=True)
        if not titre or len(titre) > 140:
            continue
        avant, apres = _textes_voisins(t_el, avant=4, apres=4)
        genre = avant[0] if avant else ""
        if genre and re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)",
                              genre, re.IGNORECASE):
            genre = ""
        if genre.lower() in exclus:
            continue
        date_ev = None
        for ligne in apres:
            m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\.?\s+"
                         r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
            if m:
                mois = MOIS_FR.get(sans_accents(m.group(2)))
                if not mois:
                    continue
                try:
                    date_ev = date(int(m.group(3)), mois, int(m.group(1)))
                except ValueError:
                    date_ev = None
                break
        if date_ev is None:
            continue
        titre_propre = titre
        statut = ""
        if len(apres) > 1 and apres[1].lower() == "annulé":
            statut = "Annulé"
        m_complet = re.match(r"^[\[(]complet[\])] (.*)$", titre, re.IGNORECASE)
        if m_complet:
            statut = "Complet"
            titre_propre = m_complet.group(1).strip()
        m_annule = re.match(r"^[\[(]annulé[\])] (.*)$", titre, re.IGNORECASE)
        if m_annule:
            statut = "Annulé"
            titre_propre = m_annule.group(1).strip()
        cle = (date_ev.isoformat(), titre_propre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        a_titre = t_el.find("a", href=True)
        url_ev = urljoin(cfg["url"], a_titre["href"]) if a_titre else ""
        evenements.append(_evenement(
            nom, cfg, titre_propre, titre_propre, date_ev, "",
            categorie=detecter_categorie(genre), genres=genre, statut=statut,
            image=_img_avant(t_el, cfg["url"]), url_billetterie=url_ev))
    return evenements


def scraper_halle_verriere(nom: str = "Halle Verrière") -> list[dict]:
    """Parse la programmation de la Halle Verrière.

    Carte : <img> / lien 'En savoir plus' / 'sam 5 Déc - 20h' / titre /
    sous-titre / salle / 'Musique'. Pas d'année affichée : déduite (à venir =
    cette année, sinon l'an prochain).
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    for a_el in soup.find_all("a", href=re.compile(r"/evenement/")):
        if a_el.get_text(" ", strip=True).lower() != "en savoir plus":
            continue
        _, apres_brut = _textes_voisins(a_el, avant=0, apres=8)
        apres = [l for l in apres_brut if l.lower() != "en savoir plus"]
        if len(apres) < 2:
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\s+(\d{1,2})\s+([a-zéûôà]+)\s*-\s*"
                     r"(\d{1,2}h\d{2})", apres[0], re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        jour = int(m.group(1))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        titre = apres[1]
        complement = apres[2] if len(apres) > 2 else ""
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus or not titre:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev,
            m.group(3).replace("h", ":"), genres="Musique", complement=complement,
            image=_img_avant(a_el, cfg["url"]),
            url_billetterie=urljoin(cfg["url"], a_el.get("href", ""))))
    return evenements


def scraper_eden(nom: str = "Eden Sausheim") -> list[dict]:
    """Parse la programmation de l'Eden (Sausheim).

    Carte : <img> (dont l'attribut alt porte le titre) / 'sam. 12 déc. 2026' /
    titre / '20h'. Les cartes ne sont pas des liens (pas de page événement) :
    le 🟢 Lien source reste donc vide pour cette salle. Tous les spectacles
    sont listés : à écarter manuellement dans Notion si ce n'est pas un concert.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\s+"
                     r"(\d{4})\s*$", ligne, re.IGNORECASE)
        if not m or i + 1 >= len(lignes):
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre = lignes[i + 1]
        heure = ""
        if i + 2 < len(lignes) and re.match(r"^\d{1,2}h\d{2}$", lignes[i + 2]):
            heure = lignes[i + 2].replace("h", ":")
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus or not titre:
            continue
        vus.add(cle)
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, heure))
    # Les miniatures portent le titre du spectacle en attribut alt : on
    # associe chaque affiche à son événement par ce titre.
    for img in soup.find_all("img"):
        alt = normaliser(img.get("alt") or "")
        if len(alt) < 4:
            continue
        src = _nettoyer_img(img, cfg["url"])
        if not src:
            continue
        for ev in evenements:
            if not ev["image"] and normaliser(ev["titre"]) == alt:
                ev["image"] = src
    return evenements


def scraper_tanzmatten(nom: str = "Tanzmatten") -> list[dict]:
    """Parse la programmation des Tanzmatten.

    Carte : <img> liée vers la page de l'événement / <h2>titre + description +
    'ven. 04 déc. 2026'</h2>. Le premier morceau du h2 est le titre, les
    suivants la description (mise en commentaire).
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    for t_el in soup.find_all(["h2", "h3"]):
        morceaux = [s.strip() for s in t_el.stripped_strings]
        if not morceaux:
            continue
        m = re.search(r"(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\s+"
                      r"(\d{4})\s*$", morceaux[-1], re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        if len(morceaux) > 1:
            titre = morceaux[0]
            complement = " ".join(morceaux[1:-1])[:400]
        else:
            # Titre et description dans un seul bloc texte : on retire la date.
            brut = t_el.get_text(" ", strip=True)
            titre = brut[:m.start()].strip() if m.start() < len(brut) else brut.strip()
            complement = ""
        if not titre:
            continue
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        image, lien = _media_avant(t_el, cfg["url"])
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, "",
                                     complement=complement, image=image,
                                     url_billetterie=lien))
    return evenements


def _categorie_retenue(categorie: str, retenues: set[str]) -> bool:
    """Correspondance souple : 'Festi' compte comme 'Festival',
    'Concerts' comme 'Concert'..."""
    c = normaliser(categorie)
    if not c:
        return False
    return any(c == r or c.startswith(r) or r.startswith(c) for r in retenues)


def scraper_molodoi(nom: str = "Molodoï") -> list[dict]:
    """Parse l'agenda du Molodoï.

    Carte : '04' / 'décembre' / '18:00' / catégorie / <h2>titre lié</h2>. La
    date et l'heure exactes figurent dans l'URL du détail
    ('.../2026-12-04-18-00.html') : priorité à cette source.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    retenues = {normaliser(c) for c in cfg.get("categories", ["Concert", "Festival"])}
    evenements, vus = [], set()
    for t_el in soup.find_all("h2"):
        titre = t_el.get_text(" ", strip=True)
        if not titre or len(titre) > 140:
            continue
        a = t_el.find("a", href=True)
        url_ev = urljoin(cfg["url"], a["href"]) if a else ""
        avant, _ = _textes_voisins(t_el, avant=5, apres=0)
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
            idx_mois = next((i for i, l in enumerate(avant)
                             if MOIS_FR.get(sans_accents(l).lower())), None)
            if idx_mois is None or idx_mois + 1 >= len(avant):
                continue
            mois = MOIS_FR[sans_accents(avant[idx_mois]).lower()]
            try:
                jour = int(avant[idx_mois + 1])
            except ValueError:
                continue
            try:
                date_ev = date(annee_par_defaut(jour, mois), mois, jour)
            except ValueError:
                continue
            heure = next((l for l in avant[:idx_mois]
                          if re.match(r"^\d{1,2}:\d{2}$", l)), "")
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        ev = _evenement(nom, cfg, titre, titre, date_ev, heure, genres=categorie,
                        url_billetterie=url_ev)
        if "fest" in categorie.lower():
            ev["type"] = "Festival"  # 'Festi', 'Festival'...
        evenements.append(ev)
    return evenements


def scraper_django(nom: str = "Espace Django") -> list[dict]:
    """Parse la programmation de l'Espace Django.

    Chaque carte est un lien <a href="/evenement/..."> : 'ven. 29 Jan. 2027 —
    20:30' / type ('Concert', 'Concert "à la bonne heure"', 'Concert aux
    fenêtres'...) / titre. Les ciné-concerts jeunes publics et les rendez-vous
    non musicaux sont ignorés ; lien et image lus dans la carte.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]
    # Index des cartes : (date, titre) -> (lien, image).
    cartes = {}
    for a_el in soup.find_all("a", href=re.compile(r"/evenement/")):
        lignes_carte = [l.strip() for l in a_el.get_text("\n").split("\n") if l.strip()]
        if len(lignes_carte) < 3:
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\.?\s+"
                     r"(\d{4})", lignes_carte[0], re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
        if not mois:
            continue
        try:
            d = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        img = a_el.find("img")
        cartes[(d.isoformat(), normaliser(lignes_carte[2]))] = (
            urljoin(cfg["url"], a_el["href"]),
            _nettoyer_img(img, cfg["url"]) if img is not None else "")
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        if "," in ligne:  # dates multiples ('LUN. 11, MAR. 12 & MER. 13') : ignorées
            continue
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\.?\s+"
                     r"(\d{4})\s+—\s+(\d{1,2}h\d{2}|\d{2}:\d{2})\s*$", ligne, re.IGNORECASE)
        if not m or i + 2 >= len(lignes):
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
        if not mois:
            continue
        type_ligne = lignes[i + 1]
        if "concert" not in type_ligne.lower() or "ciné" in type_ligne.lower():
            continue
        titre = lignes[i + 2]
        if not titre or len(titre) > 140:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        heure = m.group(4).replace("h", ":") if ":" in m.group(4) else \
            re.sub(r"^(\d{1,2})h(\d{2})$", r"\1:\2", m.group(4))
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        lien, image = cartes.get((date_ev.isoformat(), normaliser(titre)), ("", ""))
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, heure,
                                     genres=type_ligne, image=image,
                                     url_billetterie=lien))
    return evenements


def scraper_noumatrouff(nom: str = "Noumatrouff") -> list[dict]:
    """Parse la programmation du Noumatrouff (Mulhouse).

    L'agenda est chargé en JavaScript (invisible dans le HTML brut) : on passe
    par le sitemap.xml, qui liste les pages événement (~20). Chaque page porte
    la date dans sa balise <title> : 'TITRE | 22 Mai 2027, Le Noumatrouff',
    l'affiche dans la balise meta og:image et les artistes dans le <h1>.
    Les événements de la catégorie 'Atelier/Formation' sont écartés.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    urls_ev = [loc.get_text(strip=True) for loc in soup.find_all("loc")
               if re.search(r"/agenda/\d+", loc.get_text())]
    evenements = []
    for url_ev in urls_ev:
        time.sleep(0.3)  # rester léger pour le serveur
        page = BeautifulSoup(http_get(url_ev), "html.parser")
        titre_balise = page.title.get_text() if page.title else ""
        m = re.search(r"^(.*?)\s*\|\s*(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})",
                      titre_balise, re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(3)))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(4)), mois, int(m.group(2)))
        except ValueError:
            continue
        if date_ev < date.today():
            continue  # événement passé encore listé dans le sitemap
        texte = page.get_text("\n")
        if re.search(r"atelier\s*/\s*formation", texte, re.IGNORECASE):
            continue
        titre = (page.h1.get_text(" ", strip=True) if page.h1 else m.group(1)).strip()
        if not titre:
            continue
        statut = "Annulé" if re.search(r"annul", texte, re.IGNORECASE) else ""
        m_heure = re.search(r"\b(\d{1,2})h(\d{2})?\b", texte)
        heure = f"{int(m_heure.group(1)):02d}:{m_heure.group(2) or '00'}" if m_heure else ""
        image = ""
        meta = page.find("meta", attrs={"property": "og:image"})
        if meta and meta.get("content"):
            image = meta["content"]
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", titre) if g.strip()]
        artistes = [g for g in artistes if groupe_valide(g)]
        if not artistes:
            continue
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            statut=statut, image=image, url_billetterie=url_ev))
    return evenements


def scraper_dominicains(nom: str = "Dominicains") -> list[dict]:
    """Parse la programmation des Dominicains (Guebwiller).

    Carte : tag / <h2>titre</h2> / <h3>sous-titre</h3> / ligne de date. Les
    plages 'du 04 décembre au 06 décembre 2026' sont des expositions, marchés
    ou visites : seuls les événements à date unique sont retenus. Les tags
    peuvent être des genres ('Jazz') ou des pays ('Irlande') : seuls les
    genres reconnus donnent une catégorie, les autres restent à choisir à la main.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]
    liens = {}
    for h2 in soup.find_all("h2"):
        a = h2.find("a", href=True)
        if a:
            liens[normaliser(h2.get_text(" ", strip=True))] = urljoin(cfg["url"], a["href"])
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+"
                     r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
        if not m or i < 3:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        sous_titre = lignes[i - 1]
        titre = lignes[i - 2]
        tag = lignes[i - 3]
        if not titre or len(titre) > 120:
            continue
        # Le tag doit ressembler à un tag : court, sans chiffre ni mois isolé.
        if tag and (len(tag) > 40 or re.search(r"\d", tag)
                    or MOIS_FR.get(sans_accents(tag).lower())):
            tag = ""
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev, "",
            categorie=detecter_categorie(tag), genres=tag,
            complement=sous_titre, url_billetterie=liens.get(normaliser(titre), "")))
    return evenements


def collecter_toutes_sources() -> list[dict]:
    PARSEURS = {
        "laiterie": scraper_laiterie,
        "zenith": scraper_zenith,
        "grillen": scraper_grillen,
        "headbang": scraper_headbang,
        "maison_bleue": scraper_maison_bleue,
        "halle_verriere": scraper_halle_verriere,
        "eden": scraper_eden,
        "tanzmatten": scraper_tanzmatten,
        "molodoi": scraper_molodoi,
        "django": scraper_django,
        "noumatrouff": scraper_noumatrouff,
        "dominicains": scraper_dominicains,
    }
    evenements = []
    for nom_cfg, cfg in SOURCES.items():
        parseur = PARSEURS.get(cfg.get("parseur", ""))
        if not parseur:
            continue
        try:
            trouves = parseur(nom_cfg)
            print(f"[collecte] {nom_cfg} : {len(trouves)} événement(s).")
            evenements += trouves
        except Exception as erreur:  # une salle en échec ne bloque pas les autres
            print(f"[collecte] {nom_cfg} : ÉCHEC ({erreur})")
    return evenements
