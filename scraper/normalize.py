"""Normalisation des textes et empreintes anti-doublons."""
import re
import unicodedata
from difflib import SequenceMatcher

from config import MOTS_CLES_CATEGORIE, PSEUDO_MOTS, STYLES_ALIASES

SEPARATEURS = re.compile(r"\s*(?:\+|&|/|,|avec|feat\.?|featuring|vs\.?)\s*", re.IGNORECASE)

# Mentions qui ne sont pas des artistes : à exclure des groupes.
# ('premiere partie' : les titres du Noumatrouff finissent par '+ PREMIÈRE PARTIE'.)
GROUPES_EXCLUS = re.compile(r"^(guests?|guest list|a venir|1ere partie|premiere partie"
                            r"|autres?|invite[s]?|annule)$", re.IGNORECASE)


def sans_accents(texte: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texte) if unicodedata.category(c) != "Mn")


def groupe_valide(nom: str) -> bool:
    """Filtre les mentions non-artistes : '1ère partie', 'Guest', 'à venir'..."""
    n = sans_accents(nom or "").lower().strip()
    return len(n) > 1 and not GROUPES_EXCLUS.match(n)


def normaliser(texte: str) -> str:
    """Minuscule, sans accents ni ponctuation : 'La Laiterie' == 'la laiterie'.
    La ponctuation est remplacée par UN espace (et non supprimée) :
    'Hubert-Félix' et 'HUBERT FELIX' donnent les mêmes mots, et les
    similarités ne sont plus faussées par les espaces multiples laissés
    par les tirets (' - ') et points de suspension ('...')."""
    texte = sans_accents(texte or "").lower()
    return re.sub(r"[^a-z0-9]+", " ", texte).strip()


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
    """Score les catégories par mots-clés trouvés dans les genres.

    Un mot-clé peut être une expression ('musique du monde'). Les pseudo-mots
    (PSEUDO_MOTS) ajoutent un point à leur catégorie sans disparaître du
    décompte : 'Hip-hop' (-> {Flow}) matche aussi 'hip'/'hop'.
    """
    texte = normaliser(genres or "")
    if not texte:
        return ""
    # Styles composés des sites ('Métalcore', 'Post-hardcore'...) : chaque
    # alias reconnu (STYLES_ALIASES, config.py) injecte ses mots-clés AVANT
    # le scoring, sinon le style reste inconnu et la catégorie sort vide.
    for style, alias in STYLES_ALIASES.items():
        if normaliser(style) in texte:
            texte += " " + normaliser(alias)
    mots = set(texte.split())
    scores = {categorie: 0 for categorie in MOTS_CLES_CATEGORIE}
    for categorie, cles in MOTS_CLES_CATEGORIE.items():
        for cle in cles:
            cle = normaliser(cle)
            scores[categorie] += 1 if (cle in texte if " " in cle else cle in mots) else 0
    for mot, categorie in PSEUDO_MOTS.items():
        if normaliser(mot) in mots:
            scores[categorie] += 1
    meilleur = max(scores, key=scores.get)
    return meilleur if scores[meilleur] > 0 else ""


def tete_affiche(titre: str) -> tuple[str, str]:
    """Extrait la tête d'affiche d'un titre d'événement.

    'GROUNDATION - Tribute to BOB MARLEY'      -> ('GROUNDATION', 'Tribute to BOB MARLEY')
    'HUBERT FELIX THIEFAINE - Des adieux.../'  -> ('HUBERT FELIX THIEFAINE', 'Des adieux.../')
    'WORAKLS présente OVERTURE feat. X + Y'    -> ('WORAKLS', 'OVERTURE feat. X + Y')
    'DIARY OF DREAMS + DAS ICH'                -> ('DIARY OF DREAMS + DAS ICH', '')
    Renvoie (tete, complement) ; complement vide si le titre est un simple nom.
    Généralisé : tout 'ARTISTE - Reste' (tournée, hommage, spectacle) donne
    l'artiste en tête et le reste en complément, pour TOUTES les sources :
    l'empreinte de fusion ne doit pas contenir le nom de la tournée ('Bigflo
    Oli Karma Tour' doit matcher le 'BigFlo & Oli' du site de la salle).
    Le tiret doit être entouré d'espaces : 'X-MAS PARTY' (tiret intra-mot)
    n'est pas coupé.
    """
    titre = (titre or "").strip()
    m = re.match(r"^(.+?)\s+[-–—]\s*(\S.+)$", titre)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = re.match(r"^(.+?)\s+(?:présente|presente|presents?)\s+(.+)$", titre, re.IGNORECASE)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return titre, ""
