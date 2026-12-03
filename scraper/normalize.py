"""Normalisation des textes et empreintes anti-doublons."""
import re
import unicodedata
from difflib import SequenceMatcher

from config import MOTS_CLES_CATEGORIE, PSEUDO_MOTS

SEPARATEURS = re.compile(r"\s*(?:\+|&|/|,|avec|feat\.?|featuring|vs\.?)\s*", re.IGNORECASE)

# Mentions qui ne sont pas des artistes : à exclure des groupes.
GROUPES_EXCLUS = re.compile(r"^(guests?|guest list|a venir|1ere partie|autres?|invite[s]?|annule)$", re.IGNORECASE)


def sans_accents(texte: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texte) if unicodedata.category(c) != "Mn")


def groupe_valide(nom: str) -> bool:
    """Filtre les mentions non-artistes : '1ère partie', 'Guest', 'à venir'..."""
    n = sans_accents(nom or "").lower().strip()
    return len(n) > 1 and not GROUPES_EXCLUS.match(n)


def normaliser(texte: str) -> str:
    """Minuscule, sans accents ni ponctuation : 'La Laiterie' == 'la laiterie'."""
    texte = sans_accents(texte or "").lower()
    return re.sub(r"[^a-z0-9 ]+", " ", texte).strip()


def noms_artistes(brut: str) -> list[str]:
    """Découpe 'KADAVAR + SCOTT HEPPLE AND THE SUN BAND' en liste de noms."""
    brut = re.sub(r"\(.*?\)", " ", brut or "")
    parts = [p.strip() for p in SEPARATEURS.split(brut) if p.strip()]
    return parts or ([brut.strip()] if brut and brut.strip() else [])


def empreinte_artistes(brut: str) -> str:
    """Noms normalisés, triés alphabétiquement et concaténés.

    'Kadavar, Scott Hepple & The Sun Band' == 'KADAVAR + SCOTT HEPPLE AND THE SUN BAND'.
    """
    noms = sorted(normaliser(n) for n in noms_artistes(brut))
    return " ".join(n for n in noms if n)


def similarite(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def detecter_categorie(genres: str) -> str:
    """Score les catégories par nombre de mots-clés trouvés dans les genres."""
    mots = set(normaliser(genres).split())
    remplace = {m: PSEUDO_MOTS[m] for m in mots if m in PSEUDO_MOTS}
    mots = (mots - set(remplace)) | set(remplace.values())
    scores = {}
    for categorie, cles in MOTS_CLES_CATEGORIE.items():
        score = sum(1 for cle in cles if cle in mots)
        if score:
            scores[categorie] = score
    return max(scores, key=scores.get) if scores else ""
