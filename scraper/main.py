"""Orchestration : scraper les sources, dÃ©doublonner contre Notion, Ã©crire les nouveautÃ©s."""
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


# Mots sans valeur d'identification dans les titres de tournÃ©e / tributes :
# ils n'entrent pas dans l'exigence Â« tous les noms prÃ©sents Â» de la passe
# artistes ('Bernard Lavilliers Tour 2027' vs 'BERNARD LAVILLIERS').
MOTS_GENERIQUES = {"the", "tribute", "tour", "live"}


def _mot_artiste_ok(mot: str, mots: set) -> bool:
    """Vrai si le mot figure tel quel dans `mots`, ou en prÃ©fixe d'un mot
    d'au moins 4 lettres ('beat' reconnu dans 'beatles', 'best' dans
    'bestbeat') : tolÃ¨re les variantes de nom du mÃªme concert."""
    return mot in mots or (len(mot) >= 4 and any(m.startswith(mot) for m in mots))


# Titres / artistes gÃ©nÃ©riques qui signent un parse ratÃ© ou un placeholder
# ('Infos Ã  venir...', 'Event', 'Tarifs prÃ©vente : 35 euros...') : on tente
# l'autre champ, sinon on jette l'Ã©vÃ©nement.
TITRES_CORBEILLE = re.compile(
    r"^(infos? a venir|a venir|event\b|evenement\b|tarifs?\b|bientot|a suivre)")


def _meme_affiche(a: dict, b: dict) -> bool:
    """Vrai si deux Ã©vÃ©nements (mÃªme date, mÃªme salle) portent la mÃªme
    affiche : tous les mots de l'un se retrouvent dans l'autre (prÃ©fixe de
    4 lettres minimum, mots gÃ©nÃ©riques Ã©cartÃ©s). 'Bernard Lavilliers' ~
    'Bernard Lavilliers Tour 2027' ; deux concerts distincts le mÃªme soir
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
    """Un mÃªme concert annoncÃ© par plusieurs sources (ZÃ©nith + Label LN +
    See You Soon...) ne doit donner qu'une ligne Notion : champs de la source
    la plus fiable, complÃ©tÃ©s par les autres ; toutes les origines sont
    retenues ('_sources', Ã©crites dans la colonne Source multi-select).
    IdentitÃ© : mÃªme date + mÃªme tÃªte d'affiche + mÃªme salle canonique.
    Les Ã©vÃ©nements sans titre NI artistes (fragments de parse) sont jetÃ©s :
    ils polluaient le log de fusions Â« (vide) -> X Â» sans rien apporter."""
    groupes: dict[tuple, dict] = {}
    resultat: list[dict] = []
    for ev in evenements:
        titre = (ev.get("titre") or "").strip()
        artistes = (ev.get("artistes_brut") or "").strip()
        titre_ok = bool(titre) and not TITRES_CORBEILLE.match(normaliser(titre))
        artistes_ok = bool(artistes) and not TITRES_CORBEILLE.match(normaliser(artistes))
        if not titre_ok and not artistes_ok:
            continue  # rien d'exploitable ('Infos Ã  venir...', parse ratÃ©)
        # L'un des deux champs est vide ou gÃ©nÃ©rique : l'autre sert d'affiche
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
            # Pas la mÃªme tÃªte d'affiche exacte : mÃªme date + mÃªme salle et
            # affiches compatibles ('Bernard Lavilliers' vs 'Bernard Lavilliers
            # Tour 2027' venus de deux sources) -> mÃªme concert, on fusionne.
            for cle_autre, cand in groupes.items():
                if (cle_autre[0] == cle[0] and cle_autre[2] == cle[2]
                        and _meme_affiche(cand, ev)):
                    meilleur = cand
                    break
        if meilleur is None:
            groupes[cle] = ev
            continue
        # La source la plus fiable fournit l'identitÃ© et ses champs ; les
        # vides sont complÃ©tÃ©s par l'autre source.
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
    """Renvoie (ligne, mode) si l'Ã©vÃ©nement existe dÃ©jÃ , sinon (None, None).

    Les lignes ÃcartÃ©es sont incluses : un Ã©vÃ©nement rejetÃ© ne doit pas
    Ãªtre recrÃ©Ã© par le scraping.
    """
    cle_forte = ev.get("url_evenement")
    empreinte = empreinte_artistes(ev["artistes_brut"])
    premier = premier_artiste(ev)
    for ligne in lignes:
        if cle_forte and cle_forte == ligne["url"]:
            return ligne, "id"
    for ligne in lignes:
        if ligne["date"] == ev["date"] and ligne["lieu_norm"] == normaliser(ev["lieu"]):
            # MÃªme tÃªte d'affiche (ex : 'Feldup' vs 'Feldup & The Showerheads')
            # OU empreinte suffisamment proche. Pour les lignes venues de
            # l'agenda Google (souvent notÃ©es diffÃ©remment des sites), le
            # titre de l'Ã©vÃ©nement scrapÃ© peut aussi rattraper.
            if (similarite(empreinte, ligne["empreinte"]) >= SEUIL_SIMILARITE
                    or (premier and premier == ligne.get("premier"))
                    or (ligne["lien_agenda"] and ev["titre"]
                        and similarite(normaliser(ev["titre"]),
                                       normaliser(ligne["titre"])) >= SEUIL_SIMILARITE)):
                return ligne, "flou"
    # Passe 'artistes' : mÃªme date + mÃªme salle, et tous les noms d'artistes
    # de l'un apparaissent dans le titre/artistes de l'autre. Cas visÃ©s :
    # titre de tournÃ©e vs nom d'artiste ('Bernard Lavilliers Tour 2027' vs
    # 'BERNARD LAVILLIERS', 'Bigflo Oli Karma Tour' vs 'BigFlo & Oli') et
    # variantes du mÃªme nom ('The Beatles Symphony Club The Bestbeat' vs
    # '"THE BEST BEAT SYMPHONY CLUB" (Beatles Tribute)'). Les noms sont
    # comparÃ©s mot Ã  mot (les noms multi-mots sont aplatis), avec tolÃ©rance
    # de prÃ©fixe Ã  partir de 4 lettres ('beat' ~ 'beatles', 'best' ~
    # 'bestbeat') ; les mots gÃ©nÃ©riques ('the', 'tribute', 'tour', 'live')
    # ne comptent pas dans l'exigence du "tous prÃ©sents".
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
    parseur.add_argument("--envoyer", action="store_true", help="Ã©crire dans Notion (sinon, simple rapport)")
    parseur.add_argument("--dump", nargs="?", const="Laiterie", metavar="SOURCE",
                         help="afficher le texte brut d'une source (ex : --dump Grillen)")
    parseur.add_argument("--dump-url", metavar="URL",
                         help="afficher le texte d'une page prÃ©cise (fiche Ã©vÃ©nement), "
                              "ex : --dump-url https://www.lamaisonbleue-stbg.com/evenements/...")
    args = parseur.parse_args()

    if args.dump_url:
        # Diagnostic d'une fiche (faux statut, billetterie, prix) sans
        # relancer toute la collecte. Motif '<' : le GET direct est
        # considÃ©rÃ© insuffisant s'il ne contient pas de HTML -> on passe
        # par le navigateur/relais comme pour une vraie fiche.
        from bs4 import BeautifulSoup
        from sources import _get_rendu
        print(f"---- DEBUT DUMP {args.dump_url} ----")
        print(BeautifulSoup(_get_rendu(args.dump_url, r"<"), "html.parser")
              .get_text("\n", strip=True)[:8000])
        print("---- FIN DUMP ----")
        return

    evenements = collecter_toutes_sources()
    print(f"[collecte] {len(evenements)} Ã©vÃ©nement(s) trouvÃ©(s) dans les sources.")

    # Les Ã©vÃ©nements dÃ©jÃ  passÃ©s ne sont plus considÃ©rÃ©s du tout (grisÃ© sur
    # certains sites comme les Tanzmatten) : ni crÃ©Ã©s, ni fusionnÃ©s.
    aujourdhui = date.today().isoformat()
    passes = [ev for ev in evenements if ev["date"] < aujourdhui]
    if passes:
        print(f"[collecte] {len(passes)} Ã©vÃ©nement(s) dÃ©jÃ  passÃ©(s) ignorÃ©(s).")
    evenements = [ev for ev in evenements if ev["date"] >= aujourdhui]

    # Horizon de confiance par source ('horizon_max_jours' en config) : les
    # petits sites locaux listent leurs anciennes Ã©ditions sans annÃ©e, et la
    # date roule alors sur l'annÃ©e Ã  venir ('6/12' en 2027...). Au-delÃ  de
    # l'horizon, c'est une ancienne Ã©dition : on Ã©carte.
    for ev in list(evenements):
        horizon = (SOURCES.get(ev["source"], {}) or {}).get("horizon_max_jours")
        if horizon and ev["date"] > (date.today() + timedelta(days=horizon)).isoformat():
            print(f" [Ã©cartÃ©] {ev['date']} {ev['titre'] or ev['artistes_brut']} : "
                  f"au-delÃ  de l'horizon de {horizon} jours de {ev['source']} "
                  "(ancienne Ã©dition probable).")
            evenements.remove(ev)

    # ComplÃ©ment automatique : pour les Ã©vÃ©nements dont le listing ne donne
    # pas prix / description / billetterie / visuel / statut, on lit leur
    # fiche (mÃ©tadonnÃ©es OpenGraph + texte), sans service externe.
    enrichir_avec_fiches(evenements)

    # Un mÃªme concert annoncÃ© par plusieurs sources (ZÃ©nith + Label LN +
    # See You Soon...) : une seule ligne, champs de la source la plus fiable.
    # APRÃS l'enrichissement : celui-ci corrige le titre Label LN depuis la
    # fiche ('Bigflo Oli Karma Tour' -> h1 'BigFlo & Oli'), ce qui fait
    # reconnaÃ®tre les doublons inter-sources Ã  la fusion.
    avant_fusion = len(evenements)
    evenements = fusionner_sources(evenements)
    if len(evenements) < avant_fusion:
        print(f"[collecte] {avant_fusion - len(evenements)} doublon(s) "
              "inter-sources fusionnÃ©(s).")

    if args.dump:
        # NB : SOURCES est dÃ©jÃ  importÃ© en tÃªte de fichier ; un import local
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
        print("[collecte] mode rapport : rien n'a Ã©tÃ© Ã©crit dans Notion (relancer avec --envoyer).")
        return

    notion = Notion()
    notion.assurer_colonnes()
    lignes = notion.lignes_existantes()
    print(f"[notion] {len(lignes)} ligne(s) existante(s) chargÃ©e(s).")

    # Nettoyage : lignes crÃ©Ã©es par le robot SANS titre (ancien bug) -> corbeille
    # Notion (rÃ©cupÃ©rables), sauf si validÃ©es ou liÃ©es Ã  l'agenda.
    for ligne in lignes:
        if (not ligne["titre"].strip() and not ligne["lien_agenda"]
                and ligne["validation"] not in ("ValidÃ©", "ÃcartÃ©")):
            notion.archiver(ligne["page_id"])
            print(f" [nettoyage] ligne sans titre archivÃ©e ({ligne['date']}).")

    creees, mises_a_jour = 0, 0
    for ev in evenements:
        # Garde renforcÃ© : un titre/artiste sans AUCUNE lettre (lignes
        # '[cree] 2026-12-15' venues de cartes au texte vide) n'atteint
        # jamais Notion.
        if not re.search(r"[a-zÃ -Ã¿]", f"{ev['titre']} {ev['artistes_brut']}", re.IGNORECASE):
            print(f" [ignore] Ã©vÃ©nement sans titre ni artiste ({ev['date']}, {ev['source']}).")
            continue
        ligne, mode = trouver_correspondance(ev, lignes)
        if ligne is None:
            try:
                notion.creer(ev)
                creees += 1
                print(f" [cree] {ev['date']} {ev['artistes_brut']}")
            except RuntimeError as erreur:
                # Une ligne refusÃ©e par Notion n'arrÃªte plus toute la collecte.
                print(f" [ECHEC] {ev['date']} {ev['artistes_brut']} : {erreur}")
        else:
            # Fusion douce : on ne touche pas aux champs dÃ©jÃ  validÃ©s, on complÃ¨te.
            if ligne["validation"] != "ÃcartÃ©":
                # 'ð¢ Date' est rÃ©Ã©crit sans horaire : normalise les anciennes
                # lignes dont la Date portait encore l'heure (l'horaire vit
                # dans 'ð¢ Heure').
                champs = {"ð¢ CatÃ©gorie", "ð¢ Source", "ð¢ Statut", "ð¢ Lien Ã©vÃ©nement",
                          "ð¢ Billetterie", "ð¢ Prix", "ð¢ Description",
                          "ð¢ Date", "ð¢ Groupes",
                          # Lieu/ville suivent le site (changement de salle,
                          # dÃ©placement...) : colonnes gÃ©rÃ©es par les scripts.
                          "ð¢ Lieu / Salle", "ð¢ Ville / Pays"}
                if ev.get("heure"):
                    # On n'Ã©crit l'Heure que si le scraping en a trouvÃ© une :
                    # jamais de vidage d'une Heure remplie Ã  la main.
                    champs.add("ð¢ Heure")
                if ev.get("heure_fin"):
                    # MÃªme rÃ¨gle pour l'heure de fin (colonne 'ð¢ Heure de fin').
                    champs.add("ð¢ Heure de fin")
                if ev.get("salle"):
                    # PrÃ©cision de salle quand le site en donne une.
                    champs.add("ð¢ Salle / Espace")
                # Origines : la ligne accumule toutes ses sources (multi-select).
                sources_ligne = list(ligne.get("sources") or [])
                if ligne.get("source") and ligne.get("source") not in sources_ligne:
                    sources_ligne.append(ligne["source"])
                ev["_sources"] = list(dict.fromkeys(sources_ligne + [ev["source"]]))
                # Arbitrage de fiabilitÃ© : une source moins fiable n'Ã©crase pas
                # le contenu (lien, billetterie, prix, description, groupes)
                # d'une ligne portÃ©e par une source plus fiable ; elle complÃ¨te
                # seulement les champs vides. Date, heure, lieu, ville, statut
                # et catÃ©gorie restent suivis (des faits, pas des avis).
                moins_fiable = (rang_source(ev["source"])
                                > min((rang_source(s) for s in sources_ligne), default=99))
                if moins_fiable:
                    for col, valeur in {"ð¢ Lien Ã©vÃ©nement": ligne.get("lien", ""),
                                        "ð¢ Billetterie": ligne.get("billetterie", ""),
                                        "ð¢ Prix": ligne.get("prix", ""),
                                        "ð¢ Description": ligne.get("description", ""),
                                        "ð¢ Salle / Espace": ligne.get("salle", ""),
                                        "ð¢ Groupes": ligne.get("groupes", "")}.items():
                        if valeur:
                            champs.discard(col)
                # Ãtiquettes 'X modifiÃ©e' dans 'ðµ Modifications Ã  vÃ©rifier'
                # (multi-select) : une Ã©tiquette simple par colonne dont la
                # valeur CHANGE rÃ©ellement (rÃ©Ã©crite Ã  l'identique = silencieux).
                etiquettes = []
                if ev["date"] != ligne.get("date", ""):
                    etiquettes.append("Date modifiÃ©e")
                if ev.get("heure") and ev["heure"] != ligne.get("heure", ""):
                    etiquettes.append("Heure modifiÃ©e")
                elif not ev.get("heure") and ligne.get("heure"):
                    # L'horaire a disparu du site : ne pas Ã©craser l'heure de
                    # la ligne, mais le signaler pour vÃ©rification.
                    etiquettes.append("Heure Ã  vÃ©rifier")
                if (ev.get("heure_fin") or "") and \
                        ev.get("heure_fin") != ligne.get("heure_fin", ""):
                    etiquettes.append("Heure de fin modifiÃ©e")
                if normaliser(ev.get("lieu") or "") != normaliser(ligne.get("lieu", "")):
                    etiquettes.append("Lieu modifiÃ©")
                if normaliser(ev.get("ville") or "") != normaliser(ligne.get("ville", "")):
                    etiquettes.append("Ville modifiÃ©e")
                if (ev.get("prix") or "") != ligne.get("prix", "") and "ð¢ Prix" in champs:
                    etiquettes.append("Prix modifiÃ©")
                if ((ev.get("url_billetterie") or "") != ligne.get("billetterie", "")
                        and "ð¢ Billetterie" in champs):
                    etiquettes.append("Billetterie modifiÃ©e")
                if ((ev.get("url_evenement") or "") != ligne.get("lien", "")
                        and "ð¢ Lien Ã©vÃ©nement" in champs):
                    etiquettes.append("Lien Ã©vÃ©nement modifiÃ©")
                if ev.get("categorie") and ev["categorie"] != ligne.get("categorie", ""):
                    etiquettes.append("CatÃ©gorie modifiÃ©e")
                groupes_nouveaux = " ; ".join(
                    [g.strip() for g in re.split(r"\s+\+\s+", ev["artistes_brut"]) if g.strip()][:5])
                if (groupes_nouveaux and groupes_nouveaux != ligne.get("groupes", "")
                        and "ð¢ Groupes" in champs):
                    etiquettes.append("Groupes modifiÃ©s")
                # Rappel 'annulÃ©/report/complet' : 'Statut Ã  vÃ©rifier' sauf si
                # la case vaut dÃ©jÃ  'TraitÃ©' ; retirÃ© quand le doute est levÃ©.
                # Ne touche jamais ð¢ Statut ni ðµ Validation.
                manuels = [s for s in (ligne.get("a_verifier") or [])
                           if s in ("Statut Ã  vÃ©rifier", "TraitÃ©")]
                doute = re.search(r"annul|cancel|report[Ã©e]|complet",
                                  f"{ev.get('description', '')} {ev.get('complement', '')}", re.I)
                if doute and not ev.get("statut_billetterie") and "TraitÃ©" not in manuels \
                        and "Statut Ã  vÃ©rifier" not in manuels:
                    etiquettes.append("Statut Ã  vÃ©rifier")
                elif (not doute or ev.get("statut_billetterie")) and "Statut Ã  vÃ©rifier" in manuels:
                    manuels.remove("Statut Ã  vÃ©rifier")  # rÃ©solu : Ã©tiquette retirÃ©e
                if etiquettes or any("modifi" in s for s in (ligne.get("a_verifier") or [])):
                    # RÃ©Ã©crit la case : nouvelles Ã©tiquettes + statuts manuels
                    # conservÃ©s ('TraitÃ©' n'est jamais Ã©crasÃ©) ; les vieilles
                    # Ã©tiquettes 'modifiÃ©e' pÃ©rimÃ©es disparaissent.
                    champs.add("ðµ Modifications Ã  vÃ©rifier")
                    ev["_verifier"] = manuels + etiquettes
                if not ligne.get("image"):
                    # ComplÃ¨te l'affiche uniquement si la ligne n'en a pas encore
                    # (jamais d'Ã©crasement d'un visuel choisi Ã  la main).
                    champs.add("ðµ Image / visuel")
                try:
                    notion.mettre_a_jour(ligne["page_id"], ev, champs)
                    mises_a_jour += 1
                except Exception as erreur:  # un refus Notion n'arrÃªte plus la collecte
                    print(f" [ECHEC] mise Ã  jour {ev['date']} {ev['artistes_brut']} : {erreur}")
            print(f" [doublon {mode}] {ev['artistes_brut']} -> {ligne['titre'] or ligne['page_id']}")

    # Lignes Laiterie Ã  venir devenues introuvables sur le site : on signale.
    cles_collectees = {(ev["date"], premier_artiste(ev)) for ev in evenements}
    a_signaler = [l for l in lignes
                  if l["source"] == "Laiterie" and not l["lien_agenda"]
                  and l["date"] >= date.today().isoformat()
                  and l["validation"] != "ÃcartÃ©"
                  and (l["date"], l["premier"]) not in cles_collectees]
    if len(a_signaler) > 10:
        print(f"[collecte] {len(a_signaler)} ligne(s) introuvable(s) : trop pour de simples "
              "annulations, le site a probablement changÃ©. Rien n'a Ã©tÃ© signalÃ©.")
    else:
        for ligne in a_signaler:
            notion.signaler_disparition(ligne["page_id"])
            print(f" [disparu] {ligne['date']} {ligne['titre']} -> Statut 'VÃ©rifier annulation'")

    print(f"[collecte] terminÃ© : {creees} crÃ©Ã©e(s), {mises_a_jour} doublon(s) fusionnÃ©(s).")


if __name__ == "__main__":
    main()
