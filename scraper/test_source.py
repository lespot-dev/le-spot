"""Test isolé d'une source : rendu + dump + essai du parseur, SANS toucher
Notion et SANS collecter les autres sources.

Usage :
    python scraper/test_source.py "Unistra"
    python scraper/test_source.py "Grillen" --html   # HTML brut aussi
    python scraper/test_source.py "Grillen" --url "https://grillen.colmar.fr/agenda?page=1"

Le texte COMPLET de la page est écrit dans dump-<source>.txt (et le HTML
complet dans dump-<source>.html avec --html) : le workflow 'Tests source'
(.github/workflows/tests.yml) les joint en pièces jointes du run, où ils
restent téléchargeables 90 jours. Les dumps affichés dans le log restent
tronqués (le log GitHub est limité), les fichiers non.
Lancé par le workflow 'Tests source', ou en local. Contrairement à
`main.py --dump`, qui lance d'abord la collecte COMPLÈTE (~20 min), ce
script ne fait tourner que la source demandée : le rendu de sa page (avec
les voies direct / navigateur / relais visibles dans les lignes [fetch]),
le texte de la page, puis le parseur RÉEL pour compter les événements
trouvés et montrer à quoi ils ressemblent. L'option --url ne change que la
page dont on veut le dump : le parseur, lui, utilise l'URL de la config."""
import re
import sys
import traceback
from unicodedata import normalize as _un

from bs4 import BeautifulSoup

import sources
from config import SOURCES


def _slug(nom: str) -> str:
    """'Z7 Pratteln' -> 'z7-pratteln' (nom de fichier sans accents)."""
    sans = _un("NFKD", nom).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sans.lower()).strip("-")


def main() -> int:
    demande = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    html_brut = "--html" in sys.argv[2:]
    url_forcee = ""
    if "--url" in sys.argv[2:]:
        i = sys.argv.index("--url")
        url_forcee = sys.argv[i + 1].strip() if i + 1 < len(sys.argv) else ""
    cfg = next((c for c in SOURCES.values()
                if c["nom"].casefold() == demande.casefold()), None)
    if cfg is None:
        # Repli tolérant : accents, casse, Unicode décomposé (NFD) et
        # ponctuation ignorés ('Peniche Mecanique', 'péniche mécanique'...).
        # Un champ d'entrée GitHub peut arriver en NFD, où 'é' n'est plus
        # le même caractère que dans la config, d'où des 'source inconnue'
        # pour un nom pourtant correct. On compare AUSSI la clé de la
        # config : la clé ('Péniche Mécanique') et le champ 'nom'
        # ('La Péniche Mécanique') diffèrent pour certaines sources, et la
        # liste 'choix' ci-dessus affiche les CLÉS.
        demande_s = _slug(demande)
        cle_trouvee = next((k for k, c in SOURCES.items()
                            if _slug(c["nom"]) == demande_s
                            or _slug(k) == demande_s), None)
        if cle_trouvee is None:
            print(f"[test] source inconnue : '{demande}'")
            print(f"[test] choix : {', '.join(sorted(SOURCES))}")
            return 1
        cfg = SOURCES[cle_trouvee]
        cle = cle_trouvee
    else:
        cle = next(k for k, c in SOURCES.items() if c is cfg)
    nom = cfg["nom"]
    url_page = url_forcee or cfg["url"]
    print(f"[test] ==================== {nom} ====================")
    # Motif vide : le GET direct n'est jamais suffisant -> on voit dans le
    # log quelle voie a fonctionné (direct / navigateur / relais). Les
    # 'cliques' de la config sont passés (scroll + clics, ex : Grillen).
    rendu = sources._get_rendu(url_page, cliques=cfg.get("cliques", ""))
    if not rendu:
        print(f"[test] AUCUN rendu obtenu pour {url_page} : site injoignable "
              "ou bloqué (voir les lignes [fetch] ci-dessus).")
        return 1
    slug = _slug(nom)
    fichier_txt = f"dump-{slug}.txt"
    texte = BeautifulSoup(rendu, "html.parser").get_text("\n")
    with open(fichier_txt, "w", encoding="utf-8") as f:
        f.write(texte)
    print(f"[test] texte complet écrit dans {fichier_txt} ({len(texte)} car.)")
    if html_brut:
        with open(f"dump-{slug}.html", "w", encoding="utf-8") as f:
            f.write(rendu)
        print(f"[test] HTML complet écrit dans dump-{slug}.html "
              f"({len(rendu)} car.)")
    plafond = 12000
    print(f"[test] ---- DEBUT DUMP {nom} ({len(texte)} car.) ----")
    print(texte[:plafond])
    print(f"[test] ---- FIN DUMP {nom} ----")
    if len(texte) > plafond:
        print(f"[test] (dump tronqué à {plafond} caractères sur {len(texte)} ; "
              f"la suite est dans {fichier_txt}, pièce jointe du run)")
    # Le parseur tourne pour de vrai : il est retrouvé par son nom de
    # config ('colmar' -> sources.scraper_colmar), sans duplication.
    parseurs = {n[len("scraper_"):]: fn for n, fn in vars(sources).items()
                if n.startswith("scraper_") and callable(fn)}
    parseur = parseurs.get(cfg.get("parseur", ""))
    if parseur is None:
        print(f"[test] pas de parseur '{cfg.get('parseur')}' pour {nom}.")
        return 1
    try:
        # Les parseurs lisent SOURCES[nom] : il faut la CLÉ de la config,
        # pas le champ 'nom' ('La Péniche Mécanique' n'est pas une clé).
        evenements = parseur(cle) or []
    except Exception:
        print("[test] LE PARSEUR A PLANTÉ :")
        traceback.print_exc()
        return 1
    print(f"[test] parseur '{cfg['parseur']}' : {len(evenements)} événement(s).")
    for ev in evenements[:40]:
        bil = ev.get("url_billetterie") or ev.get("url_evenement") or ""
        precision = f" / {ev['salle']}" if ev.get("salle") else ""
        print(f"  {ev['date']} {ev.get('heure') or '--:--'}  "
              f"{ev['titre'][:60]}  | {ev['lieu']}{precision}  | {bil[:80]}")
    if len(evenements) > 40:
        print(f"  ... (+{len(evenements) - 40} autres)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
