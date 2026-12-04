"""Parseurs des sites de salles. Chaque parseur renvoie une liste de dictionnaires Événement."""
import re
from datetime import date

import requests
from bs4 import BeautifulSoup, NavigableString

from config import SOURCES
from normalize import detecter_categorie, groupe_valide, sans_accents

MOIS_FR = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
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


def scraper_laiterie() -> list[dict]:
    """Parse la programmation de la Laiterie.

    Structure d'une fiche : <h4>titre</h4>, <h5>+ première(s) partie(s)</h5>,
    ligne '#genres', répétitions de la date et 'Laiterie, Grande Salle'.
    Pagination en /page/N/. Images : meilleure approximation (img précédant le titre).
    """
    evenements = []
    vus = set()
    page = 1
    while page <= 20:  # garde-fou anti-boucle infinie
        url = SOURCES["Laiterie"]["url"]
        if page > 1:
            url = url.rstrip("/") + f"/page/{page}/"
        soup = BeautifulSoup(http_get(url), "html.parser")
        titres = soup.find_all("h4")
        if not titres:
            break
        nouveaux = 0
        for idx, t_el in enumerate(titres):
            titre = t_el.get_text(" ", strip=True)
            if not titre:
                continue
            suivant = titres[idx + 1] if idx + 1 < len(titres) else None

            date_heure_brut = ""
            support_brut = ""
            genres = ""
            statut = ""
            node = t_el.next_element
            while node is not None and node is not suivant:
                nom = getattr(node, "name", None)
                if nom == "h5" and not support_brut:
                    support_brut = node.get_text(" ", strip=True)
                elif nom is None and isinstance(node, NavigableString):
                    texte = str(node).strip()
                    if texte:
                        if not date_heure_brut and re.match(
                                r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b",
                                texte, re.IGNORECASE):
                            date_heure_brut = texte
                        elif texte.upper() == "COMPLET":
                            statut = "COMPLET"
                        elif texte.startswith("#") and not genres:
                            genres = texte.lstrip("#").strip()
                        elif "laiterie" in texte.lower():
                            break  # 'Laiterie, Grande Salle' = fin de la fiche
                node = node.next_element

            m = re.search(r"(\d{1,2})\s+([a-zéûôà]+)\s+(\d{4})\s+(\d{1,2}h\d{2})",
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
            heure = m.group(4)

            # Artistes : tête d'affiche + premières parties, sans mentions vides.
            artistes = [g.strip() for g in re.split(r"\s+\+\s+", titre) if g.strip()]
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

            # Image : première image exploitable avant le titre (approximation ; colonne 🔵).
            image = ""
            img_el = t_el.find_previous("img")
            while img_el is not None:
                src = img_el.get("data-src") or img_el.get("src") or ""
                if not src and img_el.get("srcset"):
                    src = img_el["srcset"].split(",")[0].split(" ")[0].strip()
                if (src.startswith("http") and "logo" not in src.lower()
                        and not src.startswith("data:")):
                    image = src
                    break
                img_el = img_el.find_previous("img")

            evenements.append({
                "artistes_brut": artistes_brut,
                "date": date_ev.isoformat(),
                "heure": heure,
                "lieu": SOURCES["Laiterie"]["lieu"],
                "ville": SOURCES["Laiterie"]["ville"],
                "departement": SOURCES["Laiterie"].get("dept", ""),
                "categorie": detecter_categorie(genres),
                "type": "Festival" if "festival" in artistes_brut.lower() else "Concert",
                "source": "Laiterie",
                "url_billetterie": "",
                "image": image,
                "genres": genres,
                "statut_billetterie": statut,
                "google_event_id": "",
            })
            nouveaux += 1
        if nouveaux == 0:
            break
        page += 1
    return evenements


def collecter_toutes_sources() -> list[dict]:
    evenements = []
    if "Laiterie" in SOURCES:
        evenements += scraper_laiterie()
    # Ajouter ici les autres salles au fur et à mesure.
    return evenements
