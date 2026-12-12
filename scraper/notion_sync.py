"""Orchestration : scraper les sources, dédoublonner contre Notion, écrire les nouveautés."""
import argparse
import re
from datetime import date, timedelta

from notion_sync import Notion
from normalize import (empreinte_artistes, noms_artistes, normaliser,
                       similarite, tete_affiche)
from sources import (collecter_toutes_sources, enrichir_avec_fiches,
                     lieu_canonique, rang_source)
from config import SEUIL_SIMILARITE, SOURCES


def premier_artiste(ev: dict) -> str:
    noms = noms_artistes(ev["artistes_brut"])
    return normaliser(noms[0]) if noms else ""


# Mots sans valeur d'identification dans les titres de tournée / tributes :
# ils n'entrent pas dans l'exigence « tous les noms présents » de la passe
# artistes ('Bernard Lavilliers Tour 2027' vs 'BERNARD LAVILLIERS').
MOTS_GENERIQUES = {"the", "tribute", "tour", "live"}


def _mot_artiste_ok(mot: str, mots: set) -> bool:
    """Vrai si le mot figure tel quel dans `mots`, ou en préfixe d'un mot
    d'au moins 4 lettres ('beat' reconnu dans 'beatles', 'best' dans
    'bestbeat') : tolère les variantes de nom du même concert."""
    return mot in mots or (len(mot) >= 4 and any(m.startswith(mot) for m in mots))


# Titres / artistes génériques qui signent un parse raté ou un placeholder
# ('Infos à venir...', 'Event', 'Tarifs prévente : 35 euros...') : on tente
# l'autre champ, sinon on jette l'événement.
TITRES_CORBEILLE = re.compile(
    r"^(infos? a venir|a venir|event\b|evenement\b|tarifs?\b|bientot|a suivre)")


def _meme_affiche(a: dict, b: dict) -> bool:
    """Vrai si deux événements (même date, même salle) portent la même
    affiche : tous les mots de l'un se retrouvent dans l'autre (préfixe de
    4 lettres minimum, mots génériques écartés). 'Bernard Lavilliers' ~
    'Bernard Lavilliers Tour 2027' ; deux concerts distincts le même soir
    ne se ressemblent pas."""
    def mots(ev: dict) -> set:
        return {w for w in normaliser(f"{ev.get('titre') or ''} "
                                      f"{ev.get('artistes_brut') or ''}").split()
                if w not in MOTS_GENERIQUES}
    m_a, m_b = mots(a), mots(b)
    if not m_a or not m_b:
        return False
    return (all(_mot_artiste_ok(w, m_b) for w in m_a)
            or all(_mot_artiste_ok(w, m_a) for w in m_b))


def fusionner_sources(evenements: list[dict]) -> list[dict]:
    """Un même concert annoncé par plusieurs sources (Zénith + Label LN +
    See You Soon...) ne doit donner qu'une ligne Notion : champs de la source
    la plus fiable, complétés par les autres ; toutes les origines sont
    retenues ('_sources', écrites dans la colonne Source multi-select).
    Identité : même date + même tête d'affiche + même salle canonique.
    Les événements sans titre NI artistes (fragments de parse) sont jetés :
    ils polluaient le log de fusions « (vide) -> X » sans rien apporter."""
    groupes: dict[tuple, dict] = {}
    resultat: list[dict] = []
    for ev in evenements:
        titre = (ev.get("titre") or "").strip()
        artistes = (ev.get("artistes_brut") or "").strip()
        titre_ok = bool(titre) and not TITRES_CORBEILLE.match(normaliser(titre))
        artistes_ok = bool(artistes) and not TITRES_CORBEILLE.match(normaliser(artistes))
        if not titre_ok and not artistes_ok:
            continue  # rien d'exploitable ('Infos à venir...', parse raté)
        # L'un des deux champs est vide ou générique : l'autre sert d'affiche
        # (ex : Z7 donne la date sans les artistes, le titre reste fiable).
        ev["titre"] = titre if titre_ok else artistes
        ev["artistes_brut"] = artistes if artistes_ok else ev["titre"]
        tete, _ = tete_affiche(ev["titre"] or ev["artistes_brut"])
        cle = (ev["date"], normaliser(tete or ev["artistes_brut"]),
               normaliser(lieu_canonique(ev.get("lieu") or "",
                                         {"lieu": ""})["lieu"] or ev.get("lieu") or ""))
        if not cle[1]:
            resultat.append(ev)  # pas de titre : pas de fusion possible
            continue
        meilleur = groupes.get(cle)
        if meilleur is None:
            # Pas la même tête d'affiche exacte : même date + même salle et
            # affiches compatibles ('Bernard Lavilliers' vs 'Bernard Lavilliers
            # Tour 2027' venus de deux sources) -> même concert, on fusionne.
            for cle_autre, cand in groupes.items():
                if (cle_autre[0] == cle[0] and cle_autre[2] == cle[2]
                        and _meme_affiche(cand, ev)):
                    meilleur = cand
                    break
        if meilleur is None:
            groupes[cle] = ev
            continue
        # La source la plus fiable fournit l'identité et ses champs ; les
        # vides sont complétés par l'autre source.
        if rang_source(ev["source"]) < rang_source(meilleur["source"]):
            meilleur, ev = ev, meilleur
            groupes[cle] = meilleur
        for champ in ("heure", "prix", "description", "url_billetterie",
                      "url_evenement", "image", "genres", "categorie",
                      "statut_billetterie", "complement", "salle",
                      "artistes_brut"):
            if not meilleur.get(champ) and ev.get(champ):
                meilleur[champ] = ev[champ]
        meilleur["_sources"] = list(dict.fromkeys(
            (meilleur.get("_sources") or [meilleur["source"]])
            + (ev.get("_sources") or [ev["source"]])))
    return resultat + list(groupes.values())


def trouver_correspondance(ev: dict, lignes: list[dict]):
    """Renvoie (ligne, mode) si l'événement existe déjà, sinon (None, None).

    Les lignes Écartées sont incluses : un événement rejeté ne doit pas
    être recréé par le scraping.
    """
    cle_forte = ev.get("url_evenement")
    empreinte = empreinte_artistes(ev["artistes_brut"])
    premier = premier_artiste(ev)
    for ligne in lignes:
        if cle_forte and cle_forte == ligne["url"]:
            return ligne, "id"
    for ligne in lignes:
        if ligne["date"] == ev["date"] and ligne["lieu_norm"] == normaliser(ev["lieu"]):
            # Même tête d'affiche (ex : 'Feldup' vs 'Feldup & The Showerheads')
            # OU empreinte suffisamment proche. Pour les lignes venues de
            # l'agenda Google (souvent notées différemment des sites), le
            # titre de l'événement scrapé peut aussi rattraper.
            if (similarite(empreinte, ligne["empreinte"]) >= SEUIL_SIMILARITE
                    or (premier and premier == ligne.get("premier"))
                    or (ligne["lien_agenda"] and ev["titre"]
                        and similarite(normaliser(ev["titre"]),
                                       normaliser(ligne["titre"])) >= SEUIL_SIMILARITE)):
                return ligne, "flou"
    # Passe 'artistes' : même date + même salle, et tous les noms d'artistes
    # de l'un apparaissent dans le titre/artistes de l'autre. Cas visés :
    # titre de tournée vs nom d'artiste ('Bernard Lavilliers Tour 2027' vs
    # 'BERNARD LAVILLIERS', 'Bigflo Oli Karma Tour' vs 'BigFlo & Oli') et
    # variantes du même nom ('The Beatles Symphony Club The Bestbeat' vs
    # '"THE BEST BEAT SYMPHONY CLUB" (Beatles Tribute)'). Les noms sont
    # comparés mot à mot (les noms multi-mots sont aplatis), avec tolérance
    # de préfixe à partir de 4 lettres ('beat' ~ 'beatles', 'best' ~
    # 'bestbeat') ; les mots génériques ('the', 'tribute', 'tour', 'live')
    # ne comptent pas dans l'exigence du "tous présents".
    mots_ev = set(normaliser(ev["titre"]).split()) | set(normaliser(ev["artistes_brut"]).split())
    noms_ev = [w for x in noms_artistes(ev["artistes_brut"])
               for w in normaliser(x).split()
               if len(w) >= 3 and w not in MOTS_GENERIQUES]
    for ligne in lignes:
        if ligne["date"] != ev["date"] or ligne["lieu_norm"] != normaliser(ev["lieu"]):
            continue
        noms_ligne = [w for w in (ligne.get("noms") or [])
                      if len(w) >= 3 and w not in MOTS_GENERIQUES]
        if not noms_ligne:
            continue
        mots_ligne = set(normaliser(ligne["titre"]).split()) | set(noms_ligne)
        if ((noms_ev and all(_mot_artiste_ok(n, mots_ligne) for n in noms_ev))
                or all(_mot_artiste_ok(n, mots_ev) for n in noms_ligne)):
            return ligne, "artistes"
    return None, None


def main():
    parseur = argparse.ArgumentParser()
    parseur.add_argument("--envoyer", action="store_true", help="écrire dans Notion (sinon, simple rapport)")
    parseur.add_argument("--dump", nargs="?", const="Laiterie", metavar="SOURCE",
                         help="afficher le texte brut d'une source (ex : --dump Grillen)")
    parseur.add_argument("--dump-url", metavar="URL",
                         help="afficher le texte d'une page précise (fiche événement), "
                              "ex : --dump-url https://www.lamaisonbleue-stbg.com/evenements/...")
    args = parseur.parse_args()

    if args.dump_url:
        # Diagnostic d'une fiche (faux statut, billetterie, prix) sans
        # relancer toute la collecte. Motif '<' : le GET direct est
        # considéré insuffisant s'il ne contient pas de HTML -> on passe
        # par le navigateur/relais comme pour une vraie fiche.
        from bs4 import BeautifulSoup
        from sources import _get_rendu
        print(f"---- DEBUT DUMP {args.dump_url} ----")
        print(BeautifulSoup(_get_rendu(args.dump_url, r"<"), "html.parser")
              .get_text("\n", strip=True)[:8000])
        print("---- FIN DUMP ----")
        return

    evenements = collecter_toutes_sources()
    print(f"[collecte] {len(evenements)} événement(s) trouvé(s) dans les sources.")

    # Les événements déjà passés ne sont plus considérés du tout (grisé sur
    # certains sites comme les Tanzmatten) : ni créés, ni fusionnés.
    aujourdhui = date.today().isoformat()
    passes = [ev for ev in evenements if ev["date"] < aujourdhui]
    if passes:
        print(f"[collecte] {len(passes)} événement(s) déjà passé(s) ignoré(s).")
    evenements = [ev for ev in evenements if ev["date"] >= aujourdhui]

    # Horizon de confiance par source ('horizon_max_jours' en config) : les
    # petits sites locaux listent leurs anciennes éditions sans année, et la
    # date roule alors sur l'année à venir ('6/12' en 2027...). Au-delà de
    # l'horizon, c'est une ancienne édition : on écarte.
    for ev in list(evenements):
        horizon = (SOURCES.get(ev["source"], {}) or {}).get("horizon_max_jours")
        if horizon and ev["date"] > (date.today() + timedelta(days=horizon)).isoformat():
            print(f" [écarté] {ev['date']} {ev['titre'] or ev['artistes_brut']} : "
                  f"au-delà de l'horizon de {horizon} jours de {ev['source']} "
                  "(ancienne édition probable).")
            evenements.remove(ev)

    # Complément automatique : pour les événements dont le listing ne donne
    # pas prix / description / billetterie / visuel / statut, on lit leur
    # fiche (métadonnées OpenGraph + texte), sans service externe.
    enrichir_avec_fiches(evenements)

    # Un même concert annoncé par plusieurs sources (Zénith + Label LN +
    # See You Soon...) : une seule ligne, champs de la source la plus fiable.
    # APRÈS l'enrichissement : celui-ci corrige le titre Label LN depuis la
    # fiche ('Bigflo Oli Karma Tour' -> h1 'BigFlo & Oli'), ce qui fait
    # reconnaître les doublons inter-sources à la fusion.
    avant_fusion = len(evenements)
    evenements = fusionner_sources(evenements)
    if len(evenements) < avant_fusion:
        print(f"[collecte] {avant_fusion - len(evenements)} doublon(s) "
              "inter-sources fusionné(s).")

    if args.dump:
        # NB : SOURCES est déjà importé en tête de fichier ; un import local
        # ici rendrait la variable locale et planterait le filtre d'horizon.
        from bs4 import BeautifulSoup
        from sources import _get_rendu
        cfg = next((c for c in SOURCES.values() if c["nom"].lower() == args.dump.lower()), None)
        if cfg is None:
            print(f"[dump] source inconnue : {args.dump} (choix : {', '.join(SOURCES)})")
        else:
            # Motif vide : le contenu direct n'est jamais suffisant -> on voit
            # dans le log quelle voie (direct / navigateur / relais) fonctionne.
            texte = BeautifulSoup(_get_rendu(cfg["url"]), "html.parser").get_text("\n")
            print(f"---- DEBUT DUMP {cfg['nom']} ----")
            print(texte[:8000])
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

    # Nettoyage : lignes créées par le robot SANS titre (ancien bug) -> corbeille
    # Notion (récupérables), sauf si validées ou liées à l'agenda.
    for ligne in lignes:
        if (not ligne["titre"].strip() and not ligne["lien_agenda"]
                and ligne["validation"] not in ("Validé", "Écarté")):
            notion.archiver(ligne["page_id"])
            print(f" [nettoyage] ligne sans titre archivée ({ligne['date']}).")

    creees, mises_a_jour = 0, 0
    for ev in evenements:
        # Garde renforcé : un titre/artiste sans AUCUNE lettre (lignes
        # '[cree] 2026-12-15' venues de cartes au texte vide) n'atteint
        # jamais Notion.
        if not re.search(r"[a-zà-ÿ]", f"{ev['titre']} {ev['artistes_brut']}", re.IGNORECASE):
            print(f" [ignore] événement sans titre ni artiste ({ev['date']}, {ev['source']}).")
            continue
        ligne, mode = trouver_correspondance(ev, lignes)
        if ligne is None:
            try:
                notion.creer(ev)
                creees += 1
                print(f" [cree] {ev['date']} {ev['artistes_brut']}")
            except RuntimeError as erreur:
                # Une ligne refusée par Notion n'arrête plus toute la collecte.
                print(f" [ECHEC] {ev['date']} {ev['artistes_brut']} : {erreur}")
        else:
            # Fusion douce : on ne touche pas aux champs déjà validés, on complète.
            if ligne["validation"] != "Écarté":
                # '🟢 Date' est réécrit sans horaire : normalise les anciennes
                # lignes dont la Date portait encore l'heure (l'horaire vit
                # dans '🟢 Heure').
                champs = {"🟢 Catégorie", "🟢 Source", "🟢 Statut", "🟢 Lien événement",
                          "🟢 Billetterie", "🟢 Prix", "🟢 Description",
                          "🟢 Date", "🟢 Groupes",
                          # Lieu/ville suivent le site (changement de salle,
                          # déplacement...) : colonnes gérées par les scripts.
                          "🟢 Lieu / Salle", "🟢 Ville / Pays"}
                if ev.get("heure"):
                    # On n'écrit l'Heure que si le scraping en a trouvé une :
                    # jamais de vidage d'une Heure remplie à la main.
                    champs.add("🟢 Heure")
                if ev.get("heure_fin"):
                    # Même règle pour l'heure de fin (colonne '🟢 Heure de fin').
                    champs.add("🟢 Heure de fin")
                if ev.get("salle"):
                    # Précision de salle quand le site en donne une.
                    champs.add("🟢 Salle / Espace")
                # Origines : la ligne accumule toutes ses sources (multi-select).
                sources_ligne = list(ligne.get("sources") or [])
                if ligne.get("source") and ligne.get("source") not in sources_ligne:
                    sources_ligne.append(ligne["source"])
                ev["_sources"] = list(dict.fromkeys(sources_ligne + [ev["source"]]))
                # Arbitrage de fiabilité : une source moins fiable n'écrase pas
                # le contenu (lien, billetterie, prix, description, groupes)
                # d'une ligne portée par une source plus fiable ; elle complète
                # seulement les champs vides. Date, heure, lieu, ville, statut
                # et catégorie restent suivis (des faits, pas des avis).
                moins_fiable = (rang_source(ev["source"])
                                > min((rang_source(s) for s in sources_ligne), default=99))
                if moins_fiable:
                    for col, valeur in {"🟢 Lien événement": ligne.get("lien", ""),
                                        "🟢 Billetterie": ligne.get("billetterie", ""),
                                        "🟢 Prix": ligne.get("prix", ""),
                                        "🟢 Description": ligne.get("description", ""),
                                        "🟢 Salle / Espace": ligne.get("salle", ""),
                                        "🟢 Groupes": ligne.get("groupes", "")}.items():
                        if valeur:
                            champs.discard(col)
                # Étiquettes 'X modifiée' dans '🔵 Modifications à vérifier'
                # (multi-select) : une étiquette simple par colonne dont la
                # valeur CHANGE réellement (réécrite à l'identique = silencieux).
                etiquettes = []
                if ev["date"] != ligne.get("date", ""):
                    etiquettes.append("Date modifiée")
                if ev.get("heure") and ev["heure"] != ligne.get("heure", ""):
                    etiquettes.append("Heure modifiée")
                elif not ev.get("heure") and ligne.get("heure"):
                    # L'horaire a disparu du site : ne pas écraser l'heure de
                    # la ligne, mais le signaler pour vérification.
                    etiquettes.append("Heure à vérifier")
                if (ev.get("heure_fin") or "") and \
                        ev.get("heure_fin") != ligne.get("heure_fin", ""):
                    etiquettes.append("Heure de fin modifiée")
                if normaliser(ev.get("lieu") or "") != normaliser(ligne.get("lieu", "")):
                    etiquettes.append("Lieu modifié")
                if normaliser(ev.get("ville") or "") != normaliser(ligne.get("ville", "")):
                    etiquettes.append("Ville modifiée")
                if (ev.get("prix") or "") != ligne.get("prix", "") and "🟢 Prix" in champs:
                    etiquettes.append("Prix modifié")
                if ((ev.get("url_billetterie") or "") != ligne.get("billetterie", "")
                        and "🟢 Billetterie" in champs):
                    etiquettes.append("Billetterie modifiée")
                if ((ev.get("url_evenement") or "") != ligne.get("lien", "")
                        and "🟢 Lien événement" in champs):
                    etiquettes.append("Lien événement modifié")
                if ev.get("categorie") and ev["categorie"] != ligne.get("categorie", ""):
                    etiquettes.append("Catégorie modifiée")
                groupes_nouveaux = " ; ".join(
                    [g.strip() for g in re.split(r"\s+\+\s+", ev["artistes_brut"]) if g.strip()][:5])
                if (groupes_nouveaux and groupes_nouveaux != ligne.get("groupes", "")
                        and "🟢 Groupes" in champs):
                    etiquettes.append("Groupes modifiés")
                # Rappel 'annulé/report/complet' : 'Statut à vérifier' sauf si
                # la case vaut déjà 'Traité' ; retiré quand le doute est levé.
                # Ne touche jamais 🟢 Statut ni 🔵 Validation.
                manuels = [s for s in (ligne.get("a_verifier") or [])
                           if s in ("Statut à vérifier", "Traité")]
                doute = re.search(r"annul|cancel|report[ée]|complet",
                                  f"{ev.get('description', '')} {ev.get('complement', '')}", re.I)
                if doute and not ev.get("statut_billetterie") and "Traité" not in manuels \
                        and "Statut à vérifier" not in manuels:
                    etiquettes.append("Statut à vérifier")
                elif (not doute or ev.get("statut_billetterie")) and "Statut à vérifier" in manuels:
                    manuels.remove("Statut à vérifier")  # résolu : étiquette retirée
                if etiquettes or any("modifi" in s for s in (ligne.get("a_verifier") or [])):
                    # Réécrit la case : nouvelles étiquettes + statuts manuels
                    # conservés ('Traité' n'est jamais écrasé) ; les vieilles
                    # étiquettes 'modifiée' périmées disparaissent.
                    champs.add("🔵 Modifications à vérifier")
                    ev["_verifier"] = manuels + etiquettes
                if not ligne.get("image"):
                    # Complète l'affiche uniquement si la ligne n'en a pas encore
                    # (jamais d'écrasement d'un visuel choisi à la main).
                    champs.add("🔵 Image / visuel")
                try:
                    notion.mettre_a_jour(ligne["page_id"], ev, champs)
                    mises_a_jour += 1
                except Exception as erreur:  # un refus Notion n'arrête plus la collecte
                    print(f" [ECHEC] mise à jour {ev['date']} {ev['artistes_brut']} : {erreur}")
            print(f" [doublon {mode}] {ev['artistes_brut']} -> {ligne['titre'] or ligne['page_id']}")

    # Lignes Laiterie à venir devenues introuvables sur le site : on signale.
    cles_collectees = {(ev["date"], premier_artiste(ev)) for ev in evenements}
    a_signaler = [l for l in lignes
                  if l["source"] == "Laiterie" and not l["lien_agenda"]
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
