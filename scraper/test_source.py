"""Test isolé d'une source : rendu + dump + essai du parseur, SANS toucher
Notion et SANS collecter les autres sources.

Usage :
    python scraper/test_source.py "Unistra"
    python scraper/test_source.py "Grillen" --html   # dump du HTML brut aussi

Lancé par le workflow 'Tests source' (.github/workflows/tests.yml), ou en
local. Contrairement à `main.py --dump`, qui lance d'abord la collecte
COMPLÈTE (~20 min), ce script ne fait tourner que la source demandée : le
rendu de sa page (avec les voies direct / navigateur / relais visibles
dans les lignes [fetch]), le texte de la page, puis le parseur RÉEL pour
compter les événements trouvés et montrer à quoi ils ressemblent."""
import sys
import traceback

from bs4 import BeautifulSoup

import sources
from config import SOURCES


def main() -> int:
    demande = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    html_brut = "--html" in sys.argv[2:]
    cfg = next((c for c in SOURCES.values()
                if c["nom"].lower() == demande.lower()), None)
    if cfg is None:
        print(f"[test] source inconnue : '{demande}'")
        print(f"[test] choix : {', '.join(sorted(SOURCES))}")
        return 1
    nom = cfg["nom"]
    print(f"[test] ==================== {nom} ====================")
    # Motif vide : le GET direct n'est jamais suffisant -> on voit dans le
    # log quelle voie a fonctionné (direct / navigateur / relais). Les
    # 'cliques' de la config sont passés (scroll + clics, ex : Grillen).
    rendu = sources._get_rendu(cfg["url"], cliques=cfg.get("cliques", ""))
    if not rendu:
        print(f"[test] AUCUN rendu obtenu pour {cfg['url']} : site injoignable "
              "ou bloqué (voir les lignes [fetch] ci-dessus).")
        return 1
    if html_brut:
        print(f"[test] ---- DEBUT HTML BRUT ({len(rendu)} car.) ----")
        print(rendu[:20000])
        print("[test] ---- FIN HTML BRUT ----")
    texte = BeautifulSoup(rendu, "html.parser").get_text("\n")
    plafond = 12000
    print(f"[test] ---- DEBUT DUMP {nom} ({len(texte)} car.) ----")
    print(texte[:plafond])
    print(f"[test] ---- FIN DUMP {nom} ----")
    if len(texte) > plafond:
        print(f"[test] (dump tronqué à {plafond} caractères sur {len(texte)} ; "
              "relancer avec --html pour la suite)")
    # Le parseur tourne pour de vrai : il est retrouvé par son nom de
    # config ('colmar' -> sources.scraper_colmar), sans duplication.
    parseurs = {n[len("scraper_"):]: fn for n, fn in vars(sources).items()
                if n.startswith("scraper_") and callable(fn)}
    parseur = parseurs.get(cfg.get("parseur", ""))
    if parseur is None:
        print(f"[test] pas de parseur '{cfg.get('parseur')}' pour {nom}.")
        return 1
    try:
        evenements = parseur(nom) or []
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
