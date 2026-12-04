"""Parseurs des sites de salles. Chaque parseur renvoie une liste de dictionnaires Événement."""
import re
from datetime import date

import requests
from bs4 import BeautifulSoup, NavigableString
from urllib.parse import urljoin

from config import LIEUX_CANONIQUES, SOURCES
from normalize import detecter_categorie, groupe_valide, sans_accents, tete_affiche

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


def _choisir_image(carte, url_page: str) -> str:
    """Première image utile de la carte (l'affiche), en évitant les icônes du thème."""
    for img in carte.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        # On ne garde que les vraies affiches (uploads du site) : pas les
        # icônes du thème, ni les URL 'data:' ou 'blob:'.
        if not src or src.startswith("data:") or src.startswith("blob:") \
                or "/wp-content/uploads/" not in src:
            continue
        src = urljoin(url_page, src.strip())
        # Retire le suffixe de recadrage WordPress : '-700x329.jpg' -> '.jpg'
        return re.sub(r"-\d{2,4}x\d{2,4}(\.[a-z0-9]+)$", r"\1", src, flags=re.IGNORECASE)
    return ""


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

    Chaque page liste deux fois les événements : cartes (type, titre, date,
    statut Annulé/Reporté) puis liste détaillée (titre, date - heure).
    On parse les deux, on filtre par type, et on fusionne par (date, titre)
    en gardant l'horaire quand il existe.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    types_ret = {t.lower() for t in cfg.get("types", ["Concert"])}
    TYPES_POSSIBLES = re.compile(
        r"^(ballet|cin[ée][- ]concert|com[ée]die musicale|concert.*|convention|danse"
        r"|événement|humour|one (?:man|woman) show|salon|spectacle(?: musical)?"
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
        cle = (date_ev.isoformat(), titre.lower())
        ev = _evenement(nom, cfg, titre, titre, date_ev, heure,
                        categorie="Flow" if "rap" in type_ligne.lower() else "",
                        genres=type_ligne, statut=statut, complement=complement)
        if cle in collecte:
            if heure and not collecte[cle]["heure"]:
                collecte[cle]["heure"] = ev["heure"]
            if statut and not collecte[cle]["statut_billetterie"]:
                collecte[cle]["statut_billetterie"] = statut
            if complement and not collecte[cle]["complement"]:
                collecte[cle]["complement"] = complement
        else:
            collecte[cle] = ev
    return list(collecte.values())


def scraper_grillen(nom: str = "Grillen") -> list[dict]:
    """Parse l'agenda du Grillen.

    Carte : '13décembre' / '16h30' / <h2>titre par organisateur</h2> /
    ligne de genre / description. Les reports sont libellés 'REPORT : ...'
    avec la nouvelle date (et souvent la nouvelle salle) dans la description.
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
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, heure,
            categorie=detecter_categorie(genre), genres=genre,
            statut=statut, complement=complement, lieu=lieu))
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

    Carte : 'mer. 09 décembre 2026' / titre / '+ supports' / 'Salle — Ville (68)'.
    Chaque carte existe en trois exemplaires (versions du site) : dédoublonné.
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
    DEPT_FR = {"67": "67 – Bas-Rhin", "68": "68 – Haut-Rhin",
               "57": "57 – Moselle", "54": "54 – Meurthe-et-Moselle"}
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\.?\s+"
                     r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
        if not m:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre, support, lieu_texte = "", "", ""
        for l in lignes[i + 1:i + 5]:
            if l.startswith("+") and not support:
                support = l
            elif "—" in l and not lieu_texte:
                lieu_texte = l
                break
        if not lieu_texte:
            continue
        if i + 1 < len(lignes):
            titre = lignes[i + 1]
        if not titre:
            continue
        tete, complement = tete_affiche(titre)
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", tete) if g.strip()]
        if support:
            artistes += [g.strip() for g in re.split(r"\s+\+\s+", support.lstrip("+ ")) if g.strip()]
        artistes = [a for a in artistes if groupe_valide(a)]
        if not artistes:
            continue
        salle_partie, _, ville_partie = lieu_texte.partition("—")
        ou = lieu_canonique(lieu_texte, cfg)
        if ou["lieu"] == "" and ville_partie:  # salle inconnue : parsing brut
            m_dept = re.search(r"\((\d{2})\)", ville_partie)
            ou = {"lieu": salle_partie.strip(),
                  "ville": re.sub(r"\s*\(\d{2}\)", "", ville_partie).strip() + ", France",
                  "departement": DEPT_FR.get(m_dept.group(1) if m_dept else "", "")}
        cle = (date_ev.isoformat(), " ".join(artistes).lower())
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, " + ".join(artistes), date_ev, "",
            categorie=detecter_categorie("metal"), genres="Metal",
            statut="", complement=complement, lieu=ou))
    return evenements


def scraper_maison_bleue(nom: str = "Maison Bleue") -> list[dict]:
    """Parse l'agenda de La Maison Bleue.

    Carte : genre / titre / 'ven. 4 décembre 2026' / 'Réserver' (ou 'Annulé').
    Genres exclus (karaoké, spectacles...) configurés dans SOURCES.
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
    exclus = {g.lower() for g in cfg.get("genres_exclus", [])}
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        m = re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\.?\s+"
                     r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s*$", ligne, re.IGNORECASE)
        if not m or i < 2:
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        try:
            date_ev = date(int(m.group(3)), mois, int(m.group(1)))
        except ValueError:
            continue
        titre = lignes[i - 1]
        genre = lignes[i - 2] if i >= 2 else ""
        if genre and re.match(r"^(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)", genre, re.IGNORECASE):
            genre = ""
        if genre.lower() in exclus:
            continue
        titre_propre = titre
        statut = ""
        if lignes[i + 1:i + 2] and lignes[i + 1].lower() == "annulé":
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
        evenements.append(_evenement(
            nom, cfg, titre_propre, titre_propre, date_ev, "",
            categorie=detecter_categorie(genre), genres=genre, statut=statut))
    return evenements


def scraper_halle_verriere(nom: str = "Halle Verrière") -> list[dict]:
    """Parse la programmation de la Halle Verrière.

    Carte : 'sam 5 Déc - 20h' / titre / sous-titre éventuel / salle / 'Musique'.
    Pas d'année affichée : déduite (à venir = cette année, sinon l'an prochain).
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\s+(\d{1,2})\s+([a-zéûôà]+)\s*-\s*"
                     r"(\d{1,2}h\d{2})", ligne, re.IGNORECASE)
        if not m or i + 1 >= len(lignes):
            continue
        mois = MOIS_FR.get(sans_accents(m.group(2)))
        if not mois:
            continue
        jour = int(m.group(1))
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        titre = lignes[i + 1]
        complement = lignes[i + 2] if i + 2 < len(lignes) else ""
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus or not titre:
            continue
        vus.add(cle)
        evenements.append(_evenement(
            nom, cfg, titre, titre, date_ev,
            m.group(3).replace("h", ":"), genres="Musique", complement=complement))
    return evenements


def scraper_eden(nom: str = "Eden Sausheim") -> list[dict]:
    """Parse la programmation de l'Eden (Sausheim).

    Carte : 'sam. 12 déc. 2026' / titre / '20h'. Tous les spectacles listés :
    à écarter manuellement dans Notion si ce n'est pas un concert.
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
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
    return evenements


def scraper_tanzmatten(nom: str = "Tanzmatten") -> list[dict]:
    """Parse la programmation des Tanzmatten.

    Carte : <h2>titre</h2> / description / 'mar. 08 déc. 2026'. Tous les
    spectacles sont listés (théâtre, danse...) : à trier dans Notion.
    """
    cfg = SOURCES[nom]
    soup = BeautifulSoup(http_get(cfg["url"]), "html.parser")
    evenements, vus = [], set()
    for t_el in soup.find_all(["h2", "h3"]):
        titre = t_el.get_text(" ", strip=True)
        if not titre or len(titre) > 120:
            continue
        _, apres = _textes_voisins(t_el, avant=0, apres=6)
        date_ev = None
        for ligne in apres:
            m = re.match(r"^(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+(\d{1,2})\s+([a-zéûôà.]+)\s+"
                         r"(\d{4})\s*$", ligne, re.IGNORECASE)
            if not m:
                continue
            mois = MOIS_FR.get(sans_accents(m.group(2)).rstrip("."))
            if not mois:
                continue
            try:
                date_ev = date(int(m.group(3)), mois, int(m.group(1)))
            except ValueError:
                date_ev = None
            break
        if date_ev is None:
            continue
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, ""))
    return evenements


def scraper_molodoi(nom: str = "Molodoï") -> list[dict]:
    """Parse l'agenda du Molodoï.

    Carte : '04' / 'décembre' / '18:00' / catégorie / titre. Filtre sur les
    catégories musicales configurées (Concerts, Festival, DJ, Sound System).
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
    categories_ret = {c.lower() for c in cfg.get("categories", ["Concert", "Festival"])}
    evenements, vus = [], set()
    for i, ligne in enumerate(lignes):
        if not re.match(r"^\d{1,2}$", ligne) or i + 3 >= len(lignes):
            continue
        mois = MOIS_FR.get(sans_accents(lignes[i + 1]))
        if not mois:
            continue
        jour = int(ligne)
        heure = ""
        if re.match(r"^\d{1,2}:\d{2}$", lignes[i + 2]):
            heure = lignes[i + 2]
            categorie = lignes[i + 3] if i + 3 < len(lignes) else ""
            decalage_titre = 4
        else:
            categorie = lignes[i + 2] if i + 2 < len(lignes) else ""
            decalage_titre = 3
        if categorie.lower() not in categories_ret:
            continue
        titre = lignes[i + decalage_titre] if i + decalage_titre < len(lignes) else ""
        if not titre or len(titre) > 140:
            continue
        try:
            date_ev = date(annee_par_defaut(jour, mois), mois, jour)
        except ValueError:
            continue
        cle = (date_ev.isoformat(), titre.lower())
        if cle in vus:
            continue
        vus.add(cle)
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, heure,
                                     genres=categorie))
    return evenements


def scraper_django(nom: str = "Espace Django") -> list[dict]:
    """Parse la programmation de l'Espace Django.

    Carte : 'ven. 29 Jan. 2027 — 20:30' / type ('Concert', 'Concert "à la bonne
    heure"'...) / titre. Les ciné-concerts jeunes publics et les rendez-vous
    non musicaux sont ignorés.
    """
    cfg = SOURCES[nom]
    lignes = [l.strip() for l in BeautifulSoup(http_get(cfg["url"]), "html.parser")
              .get_text("\n").split("\n") if l.strip()]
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
        evenements.append(_evenement(nom, cfg, titre, titre, date_ev, heure,
                                     genres=type_ligne))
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
