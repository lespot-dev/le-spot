"""Parseurs des sites de salles. Chaque parseur renvoie une liste de dictionnaires Événement."""
import re
from datetime import date

import requests
from bs4 import BeautifulSoup

from config import SOURCES
from normalize import detecter_categorie, sans_accents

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
    """Parse la page d'accueil de la Laiterie (liste des concerts à venir).

    NOTE : parseur heuristique basé sur l'ordre du texte de la page. Si le premier
    run trouve 0 événement, lancer avec --dump et ajuster les heuristiques.
    """
    soup = BeautifulSoup(http_get(SOURCES["Laiterie"]["url"]), "html.parser")
    lignes = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]
    evenements, i = [], 0
    est_date = re.compile(r"^(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b", re.IGNORECASE)
    est_heure = re.compile(r"^\d{1,2}h\d{2}$")

    while i < len(lignes):
        if not est_date.match(lignes[i]):
            i += 1
            continue

        # Chunk = tout ce qui sépare deux dates.
        j = i + 1
        while j < len(lignes) and not est_date.match(lignes[j]):
            j += 1
        chunk = lignes[i:j]

        date_ev = parser_date_fr(chunk[0])
        heure = next((l for l in chunk if est_heure.match(l)), None)

        # L'artiste suit l'heure ; les premières parties suivent, puis les genres.
        idx_heure = chunk.index(heure) if heure else 0
        restants = [l for l in chunk[idx_heure + 1:] if l not in ("Concert",)]

        artistes_brut = ""
        genres = ""
        statut = "BILLETS" if any("BILLET" in l.upper() for l in chunk) else (
            "COMPLET" if any("COMPLET" in l.upper() for l in chunk) else ""
        )

        if restants:
            artistes_brut = restants[0]
            apres = restants[1:]
            genres_lignes = [
                l for l in apres
                if l.startswith("#") or any(mot in l.lower() for mot in (
                    "rock", "pop", "rap", "metal", "jazz", "electro", "punk",
                    "folk", "soul", "funk", "techno", "reggae", "drill", "trap",
                    "indie", "wave", "core",
                ))
            ]
            if genres_lignes:
                genres = " ".join(genres_lignes).lstrip("#").strip()
            else:
                genres = apres[0] if apres and "#" in chunk[chunk.index(restants[0])] else ""

        if date_ev and artistes_brut:
            evenements.append({
                "artistes_brut": artistes_brut,
                "date": date_ev.isoformat(),
                "heure": heure,
                "lieu": SOURCES["Laiterie"]["lieu"],
                "ville": SOURCES["Laiterie"]["ville"],
                "categorie": detecter_categorie(genres),
                "type": "Festival" if "festival" in artistes_brut.lower() else "Concert",
                "source": "Laiterie",
                "url_billetterie": "",
                "genres": genres,
                "statut_billetterie": statut,
                "google_event_id": "",
            })

        i = j

    return evenements


def collecter_toutes_sources() -> list[dict]:
    evenements = []
    if "Laiterie" in SOURCES:
        evenements += scraper_laiterie()
    # Ajouter ici les autres salles au fur et à mesure.
    return evenements
