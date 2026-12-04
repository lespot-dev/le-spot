"""Parseurs des sites de salles. Chaque parseur renvoie une liste de dictionnaires Événement."""
import re
from datetime import date

import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

from config import SOURCES
from normalize import detecter_categorie, groupe_valide, sans_accents, tete_affiche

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


def scraper_laiterie() -> list[dict]:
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
    page = 1
    while page <= 20:  # garde-fou anti-boucle infinie
        url = SOURCES["Laiterie"]["url"]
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
                "lieu": SOURCES["Laiterie"]["lieu"],
                "ville": SOURCES["Laiterie"]["ville"],
                "departement": SOURCES["Laiterie"].get("dept", ""),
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


def collecter_toutes_sources() -> list[dict]:
    evenements = []
    if "Laiterie" in SOURCES:
        evenements += scraper_laiterie()
    # Ajouter ici les autres salles au fur et à mesure.
    return evenements
