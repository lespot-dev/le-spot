"""Orchestration : scraper les sources, dédoublonner contre Notion, écrire les nouveautés."""
import argparse
from datetime import date

from notion_sync import Notion
from normalize import empreinte_artistes, noms_artistes, normaliser, similarite
from sources import collecter_toutes_sources
from config import SEUIL_SIMILARITE


def premier_artiste(ev: dict) -> str:
    noms = noms_artistes(ev["artistes_brut"])
    return normaliser(noms[0]) if noms else ""


def trouver_correspondance(ev: dict, lignes: list[dict]):
    """Renvoie (ligne, mode) si l'événement existe déjà, sinon (None, None).

    Les lignes Écartées sont incluses volontairement : un événement rejeté
    ne doit pas être recréé par le scraping.
    """
    cle_forte = ev.get("url_billetterie") or ev.get("google_event_id")
    empreinte = empreinte_artistes(ev["artistes_brut"])
    premier = premier_artiste(ev)
    for ligne in lignes:
        if cle_forte and cle_forte in (ligne["url"], ligne["google_event_id"]):
            return ligne, "id"
    for ligne in lignes:
        if ligne["date"] == ev["date"] and ligne["lieu_norm"] == normaliser(ev["lieu"]):
            # Même tête d'affiche (ex : 'Feldup' vs 'Feldup & The Showerheads')
            # OU empreinte suffisamment proche.
            if (similarite(empreinte, ligne["empreinte"]) >= SEUIL_SIMILARITE
                    or (premier and premier == ligne.get("premier"))):
                return ligne, "flou"
    return None, None


def main():
    parseur = argparse.ArgumentParser()
    parseur.add_argument("--envoyer", action="store_true", help="écrire dans Notion (sinon, simple rapport)")
    parseur.add_argument("--dump", action="store_true", help="afficher le texte brut de la page pour déboguer")
    args = parseur.parse_args()

    evenements = collecter_toutes_sources()
    print(f"[collecte] {len(evenements)} événement(s) trouvé(s) dans les sources.")

    if args.dump:
        from bs4 import BeautifulSoup
        from sources import http_get
        texte = BeautifulSoup(http_get("https://www.artefact.org/la-laiterie/programmation/"), "html.parser").get_text("\n")
        print("---- DEBUT DUMP ----")
        print(texte[:6000])
        print("---- FIN DUMP ----")

    if not args.envoyer:
        for ev in evenements:
            print(f" - {ev['date']} {ev.get('heure') or ''} | {ev['artistes_brut']} | "
                  f"{ev['lieu']} | {ev.get('categorie') or '?'} | {ev.get('genres', '')[:60]}")
        print("[collecte] mode rapport : rien n'a été écrit dans Notion (relancer avec --envoyer).")
        return

    notion = Notion()
    notion.assurer_colonnes()
    lignes = notion.lignes_existantes()
    print(f"[notion] {len(lignes)} ligne(s) existante(s) chargée(s).")

    creees, mises_a_jour = 0, 0
    for ev in evenements:
        ligne, mode = trouver_correspondance(ev, lignes)
        if ligne is None:
            notion.creer(ev)
            creees += 1
            print(f" [cree] {ev['date']} {ev['artistes_brut']}")
        else:
            # Fusion douce : on ne touche pas aux champs déjà validés, on complète.
            if ligne["validation"] != "Écarté":
                champs = {"🟢 Catégorie", "🟢 Source", "🟢 Statut", "🟢 Lien source"}
                if not ligne.get("image"):
                    # Complète l'affiche uniquement si la ligne n'en a pas encore
                    # (jamais d'écrasement d'un visuel choisi à la main).
                    champs.add("🔵 Image / visuel")
                notion.mettre_a_jour(ligne["page_id"], ev, champs)
                mises_a_jour += 1
            print(f" [doublon {mode}] {ev['artistes_brut']} -> {ligne['titre'] or ligne['page_id']}")

    # Lignes Laiterie encore à venir mais devenues introuvables sur le site
    # (annulées, reportées...) : on signale, sans rien décider à ta place.
    cles_collectees = {(ev["date"], premier_artiste(ev)) for ev in evenements}
    a_signaler = [l for l in lignes
                  if l["source"] == "Laiterie" and not l["google_event_id"]
                  and l["date"] >= date.today().isoformat()
                  and l["validation"] != "Écarté"
                  and (l["date"], l["premier"]) not in cles_collectees]
    if len(a_signaler) > 10:
        print(f"[collecte] {len(a_signaler)} ligne(s) introuvable(s) : trop pour de simples "
              "annulations, le site a probablement changé. Rien n'a été signalé.")
    else:
        for ligne in a_signaler:
            notion.signaler_disparition(ligne["page_id"])
            print(f" [disparu] {ligne['date']} {ligne['titre']} -> Statut 'Vérifier annulation'")

    print(f"[collecte] terminé : {creees} créée(s), {mises_a_jour} doublon(s) fusionné(s).")


if __name__ == "__main__":
    main()
