"""Lecture/Ã©criture de la base Notion Le Spot via l'API officielle.

PrÃ©fixes de colonnes : ð¢ = gÃ©rÃ© par les scripts (ne pas modifier dans Notion),
ðµ = modifiable directement dans Notion.
"""
import os
import re
import time

import requests

from config import NOTION_VERSION

API = "https://api.notion.com/v1"
API_DEEZER = "https://api.deezer.com"  # (plus utilisÃ© : colonne Deezer abandonnÃ©e)

# Renommage automatique des colonnes existantes (une seule fois, idempotent).
RENOMMAGES = {
    "Artiste / Groupe": "ð¢ Artiste / Groupe",
    "CatÃ©gorie": "ð¢ CatÃ©gorie",
    "Date": "ð¢ Date",
    "Type": "ð¢ Type",
    "Lieu / Salle": "ð¢ Lieu / Salle",
    "Ville / Pays": "ð¢ Ville / Pays",
    "DÃ©partement / Pays": "ð¢ DÃ©partement / Pays",
    "Source": "ð¢ Source",
    "Lien source": "ð¢ Lien Ã©vÃ©nement",
    "ð¢ Lien source": "ð¢ Lien Ã©vÃ©nement",
    "Lien agenda": "ð¢ Lien Google Agenda",
    "ð¢ Lien agenda": "ð¢ Lien Google Agenda",
    "ðµ Statut Ã  vÃ©rifier": "ðµ Modifications Ã  vÃ©rifier",
    "Commentaires / Notes": "ðµ Commentaires / Notes",
    "Lien Deezer / Playlist": "ðµ Lien Deezer / Playlist",
    "Image / visuel": "ðµ Image / visuel",
    "Validation": "ðµ Validation",
}

class SessionLimitee(requests.Session):
    """Session API Notion avec dÃ©bit limitÃ© (~3 requÃªtes/seconde en moyenne)
    et une relance automatique quand l'API rÃ©pond 429 'Too Many Requests' :
    le header Retry-After est respectÃ©, puis une seule nouvelle tentative."""

    def request(self, methode, url, **kwargs):
        time.sleep(0.35)
        reponse = super().request(methode, url, **kwargs)
        if reponse.status_code == 429:
            attente = int(reponse.headers.get("Retry-After", "2") or 2)
            print(f"[notion] limite de dÃ©bit atteinte, nouvelle tentative dans {attente + 1}s...")
            time.sleep(attente + 1)
            reponse = super().request(methode, url, **kwargs)
        return reponse


class Notion:
    def __init__(self):
        self.token = os.environ["NOTION_TOKEN"]
        self.db = os.environ["NOTION_DATABASE_ID"]
        self.session = SessionLimitee()
        self.session.headers.update({
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        })

    # ---------- structure ----------
    def assurer_colonnes(self):
        """Renomme les colonnes existantes et crÃ©e les manquantes."""
        print(f"[notion] base utilisÃ©e : {self.db[:4]}...{self.db[-4:]} (longueur {len(self.db)})")
        reponse = self.session.get(f"{API}/databases/{self.db}")
        reponse.raise_for_status()
        existantes = reponse.json().get("properties", {})
        patch = {}
        cibles_prises = set(existantes)  # Ã©vite de renommer vers un nom dÃ©jÃ  pris (erreur 400)
        for ancien, nouveau in RENOMMAGES.items():
            if ancien in existantes and nouveau not in cibles_prises:
                patch[ancien] = {"name": nouveau}
                cibles_prises.add(nouveau)
        if "ðµ Validation" not in existantes and "Validation" not in existantes:
            patch["ðµ Validation"] = {"select": {"options": [
                {"name": "Ã vÃ©rifier"}, {"name": "ValidÃ©"},
                {"name": "ÃcartÃ©"},
            ]}}
        if "ð¢ Source" not in existantes and "Source" not in existantes:
            patch["ð¢ Source"] = {"multi_select": {}}
        elif existantes.get("ð¢ Source", {}).get("type") == "select":
            # Passage en sÃ©lection multiple : un concert peut Ãªtre annoncÃ© par
            # plusieurs sources (ZÃ©nith + Label LN + See You Soon) ; chaque
            # origine reste visible sur la ligne. Tentative sÃ©parÃ©e et non
            # bloquante : si Notion refuse, Ã  faire Ã  la main (menu colonne).
            try:
                rep = self.session.patch(
                    f"{API}/databases/{self.db}",
                    json={"properties": {"ð¢ Source": {"multi_select": {}}}})
                rep.raise_for_status()
                print("[notion] colonne Source passÃ©e en sÃ©lection multiple.")
            except requests.RequestException:
                print("[notion] Source n'a pas pu Ãªtre convertie en multi-select "
                      "automatiquement : changer le type de la colonne Ã  la main.")
        if "ð¢ DÃ©partement / Pays" not in existantes and "DÃ©partement / Pays" not in existantes:
            patch["ð¢ DÃ©partement / Pays"] = {"rich_text": {}}
        if not any(k in existantes for k in ("ð¢ Lien Ã©vÃ©nement", "Lien source", "ð¢ Lien source")):
            patch["ð¢ Lien Ã©vÃ©nement"] = {"url": {}}
        if "ð¢ Billetterie" not in existantes:
            patch["ð¢ Billetterie"] = {"url": {}}
        if "ð¢ Prix" not in existantes:
            patch["ð¢ Prix"] = {"rich_text": {}}
        if "ð¢ Description" not in existantes:
            patch["ð¢ Description"] = {"rich_text": {}}
        # On ne crÃ©e que si aucun ancien nom ne va le crÃ©er via un renommage
        # (sinon doublon de nom -> erreur 400).
        if "ðµ Image / visuel" not in existantes and "Image / visuel" not in existantes:
            patch["ðµ Image / visuel"] = {"url": {}}
        # On ne crÃ©e que si aucun ancien nom ne va le crÃ©er via un renommage
        # (sinon doublon de nom -> erreur 400).
        if not any(k in existantes for k in ("ð¢ Lien Google Agenda", "Lien agenda", "ð¢ Lien agenda")):
            patch["ð¢ Lien Google Agenda"] = {"url": {}}
        if "ð¢ Statut" not in existantes:
            patch["ð¢ Statut"] = {"select": {"options": [
                {"name": "Complet"}, {"name": "AnnulÃ©"}, {"name": "VÃ©rifier annulation"},
            ]}}
        if "ð¢ Heure" not in existantes:
            patch["ð¢ Heure"] = {"rich_text": {}}  # horaire sÃ©parÃ© de la date
        if "ð¢ Heure de fin" not in existantes:
            # DÃ©but et fin dans DEUX colonnes : plus simple Ã  trier, filtrer
            # et rÃ©utiliser ('ð¢ Heure' = dÃ©but, inchangÃ©e).
            patch["ð¢ Heure de fin"] = {"rich_text": {}}
        if "ð¢ Salle / Espace" not in existantes:
            # PrÃ©cision du lieu quand le site la donne : 'AmphithÃ©Ã¢tre de
            # Plein Air' (ZÃ©nith de Nancy), 'Salle Erasme' (PMC),
            # 'Grande Salle' (L'Illiade)... vide sinon.
            patch["ð¢ Salle / Espace"] = {"rich_text": {}}
        if "ð¢ Groupes" not in existantes:
            patch["ð¢ Groupes"] = {"rich_text": {}}  # 'A ; B ; C' (flÃ©chage Artistes)
        # Existe dÃ©jÃ  sous l'ancien nom 'ðµ Statut Ã  vÃ©rifier' ? Le
        # renommage est dans RENOMMAGES ; ici on ne crÃ©e que si AUCUN des
        # deux noms n'existe, sinon doublon de colonne.
        if "ðµ Modifications Ã  vÃ©rifier" not in existantes \
                and "ðµ Statut Ã  vÃ©rifier" not in existantes:
            patch["ðµ Modifications Ã  vÃ©rifier"] = {"multi_select": {"options": [
                {"name": "Statut Ã  vÃ©rifier"}, {"name": "TraitÃ©"},
            ]}}
        elif existantes.get("ðµ Statut Ã  vÃ©rifier", {}).get("type") == "select":
            # Renommage + passage en sÃ©lection multiple EN UN SEUL appel :
            # une Ã©tiquette simple par colonne modifiÃ©e par un script
            # ('Date modifiÃ©e', 'Prix modifiÃ©'...).
            patch["ðµ Statut Ã  vÃ©rifier"] = {"name": "ðµ Modifications Ã  vÃ©rifier",
                                             "multi_select": {}}
        if patch:
            rep = self.session.patch(f"{API}/databases/{self.db}", json={"properties": patch})
            rep.raise_for_status()
            print("[notion] structure mise Ã  jour (renommages + colonnes).")
        # L'option 'Ã vÃ©rifier' de cette colonne devient 'Statut Ã  vÃ©rifier'
        # (mÃªme id : les cases dÃ©jÃ  remplies suivent le renommage). Non
        # bloquant : en cas d'Ã©chec, Notion recrÃ©era l'option Ã  l'Ã©criture.
        col_verif = (existantes.get("ðµ Modifications Ã  vÃ©rifier")
                     or existantes.get("ðµ Statut Ã  vÃ©rifier") or {})
        for opt in (col_verif.get("multi_select") or {}).get("options", []):
            if opt.get("name") == "Ã vÃ©rifier":
                try:
                    rep = self.session.patch(
                        f"{API}/databases/{self.db}",
                        json={"properties": {"ðµ Modifications Ã  vÃ©rifier": {
                            "multi_select": {"options": [
                                {"id": opt["id"], "name": "Statut Ã  vÃ©rifier"}]}}}})
                    rep.raise_for_status()
                    print("[notion] option 'Ã vÃ©rifier' renommÃ©e 'Statut Ã  vÃ©rifier'.")
                except requests.RequestException:
                    print("[notion] renommage de l'option 'Ã vÃ©rifier' ignorÃ© (non bloquant).")
                break
        # L'option 'Autre spectacle' de la colonne Type : permet de taguer Ã 
        # la main ce qui n'est ni un concert ni un festival (thÃ©Ã¢tre, salon,
        # atelier...). AjoutÃ©e une fois, sans toucher aux options existantes.
        # Non bloquant : en cas d'Ã©chec, l'option peut Ãªtre crÃ©Ã©e Ã  la main.
        col_type = existantes.get("ð¢ Type") or {}
        noms_type = {o.get("name")
                     for o in (col_type.get("select") or {}).get("options", [])}
        if col_type.get("type") == "select" and "Autre spectacle" not in noms_type:
            try:
                opts = [{"id": o["id"], "name": o["name"]}
                        for o in (col_type["select"].get("options") or [])]
                opts.append({"name": "Autre spectacle"})
                rep = self.session.patch(
                    f"{API}/databases/{self.db}",
                    json={"properties": {"ð¢ Type": {"select": {"options": opts}}}})
                rep.raise_for_status()
                print("[notion] option 'Autre spectacle' ajoutÃ©e Ã  la colonne Type.")
            except requests.RequestException:
                print("[notion] ajout de l'option 'Autre spectacle' ignorÃ© (non bloquant).")
        # Colonnes remplacÃ©es ou abandonnÃ©es : on les supprime automatiquement.
        # - Groupe 1-5 -> la colonne unique 'ð¢ Groupes' ('A ; B ; C') ;
        # - Lien Deezer 1-5 -> les pages artiste seront rÃ©cupÃ©rÃ©es par le site
        #   et l'appli Le Spot via MusicBrainz, sans passer par Notion.
        # (Ã©chec non bloquant : Ã  faire Ã  la main sinon)
        for cle in ("ð¢ Groupe 1", "ð¢ Groupe 2", "ð¢ Groupe 3", "ð¢ Groupe 4", "ð¢ Groupe 5",
                    "ðµ Lien Deezer 1", "ðµ Lien Deezer 2", "ðµ Lien Deezer 3",
                    "ðµ Lien Deezer 4", "ðµ Lien Deezer 5",
                    "ðµ Lien Deezer / Playlist",
                    "ð¢ google_event_id", "google_event_id"):
            if cle in existantes:
                try:
                    self.session.patch(
                        f"{API}/databases/{self.db}",
                        json={"properties": {cle: None}},
                    ).raise_for_status()
                    print(f"[notion] colonne {cle} supprimÃ©e (remplacÃ©e ou abandonnÃ©e).")
                except requests.RequestException:
                    print(f"[notion] impossible de supprimer {cle} automatiquement (Ã  faire Ã  la main).")
        # SchÃ©ma rÃ©el APRÃS renommages/crÃ©ations : les Ã©critures ne ciblent que
        # les colonnes qui existent (jamais d'erreur 400 'is not a property').
        reponse = self.session.get(f"{API}/databases/{self.db}")
        reponse.raise_for_status()
        self.colonnes = set((reponse.json().get("properties") or {}).keys())

    # ---------- lecture ----------
    def lignes_existantes(self) -> list[dict]:
        """Toutes les lignes de la base, avec les champs utiles au dÃ©doublonnage."""
        from normalize import empreinte_artistes, noms_artistes, normaliser, tete_affiche

        lignes, cursor = [], None
        while True:
            corps = {"page_size": 100}
            if cursor:
                corps["start_cursor"] = cursor
            reponse = self.session.post(f"{API}/databases/{self.db}/query", json=corps)
            reponse.raise_for_status()
            donnees = reponse.json()
            for item in donnees.get("results", []):
                props = item.get("properties", {})
                titre = self._texte(props.get("ð¢ Artiste / Groupe"))
                tete, _ = tete_affiche(titre)
                noms = noms_artistes(tete)
                lignes.append({
                    "page_id": item["id"],
                    "titre": titre,
                    "premier": normaliser(noms[0]) if noms else "",
                    # Artistes aplatis en mots normalisÃ©s : la passe
                    # 'artistes' du dÃ©doublonnage compare mot Ã  mot
                    # ('bernard lavilliers tour' d'une source vs
                    # 'bernard lavilliers' de l'autre)
                    "noms": [w for x in noms for w in normaliser(x).split()],
                    "date": self._date_debut(props.get("ð¢ Date")),
                    "lieu_norm": normaliser(self._texte(props.get("ð¢ Lieu / Salle"))),
                    "empreinte": empreinte_artistes(titre),
                    "lien_agenda": (props.get("ð¢ Lien Google Agenda") or {}).get("url") or "",
                    "url": ((props.get("ð¢ Lien Ã©vÃ©nement") or props.get("ð¢ Billetterie")) or {}).get("url") or "",
                    "image": (props.get("ðµ Image / visuel") or {}).get("url") or "",
                    "validation": self._select(props.get("ðµ Validation")),
                    "source": self._select(props.get("ð¢ Source")),
                    "sources": self._multi(props.get("ð¢ Source")),
                    "heure": self._texte(props.get("ð¢ Heure")),
                    "heure_fin": self._texte(props.get("ð¢ Heure de fin")),
                    "salle": self._texte(props.get("ð¢ Salle / Espace")),
                    "lieu": self._texte(props.get("ð¢ Lieu / Salle")),
                    "ville": self._texte(props.get("ð¢ Ville / Pays")),
                    "prix": self._texte(props.get("ð¢ Prix")),
                    "billetterie": (props.get("ð¢ Billetterie") or {}).get("url") or "",
                    "lien": (props.get("ð¢ Lien Ã©vÃ©nement") or {}).get("url") or "",
                    "groupes": self._texte(props.get("ð¢ Groupes")),
                    "description": self._texte(props.get("ð¢ Description")),
                    "categorie": self._select(props.get("ð¢ CatÃ©gorie")),
                    "a_verifier": [s.get("name", "") for s in
                                   ((props.get("ðµ Modifications Ã  vÃ©rifier") or {})
                                    .get("multi_select") or [])],
                })
            if not donnees.get("has_more"):
                break
            cursor = donnees.get("next_cursor")
        return lignes

    # ---------- Ã©criture ----------
    def creer(self, ev: dict):
        props = self._proprietes(ev)
        if getattr(self, "colonnes", None):
            props = {k: v for k, v in props.items() if k in self.colonnes}
        corps = {"parent": {"database_id": self.db}, "properties": props}
        reponse = self.session.post(f"{API}/pages", json=corps)
        if reponse.status_code >= 300:
            raise RuntimeError(f"Notion {reponse.status_code} : {reponse.text}")
        return reponse.json()

    def mettre_a_jour(self, page_id: str, ev: dict, champs: set[str]):
        """Ne modifie que les champs listÃ©s (fusion sans Ã©craser les donnÃ©es validÃ©es)."""
        toutes = self._proprietes(ev)
        colonnes = getattr(self, "colonnes", None)
        corps = {"properties": {k: v for k, v in toutes.items()
                                if k in champs and (not colonnes or k in colonnes)}}
        reponse = self.session.patch(f"{API}/pages/{page_id}", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    def signaler_disparition(self, page_id: str):
        """Ligne Laiterie Ã  venir devenue introuvable sur le site : Ã  vÃ©rifier."""
        corps = {"properties": {"ð¢ Statut": {"select": {"name": "VÃ©rifier annulation"}}}}
        reponse = self.session.patch(f"{API}/pages/{page_id}", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    def archiver(self, page_id: str):
        """Met une ligne Ã  la corbeille Notion (rÃ©cupÃ©rable dans 'Corbeille')."""
        reponse = self.session.patch(f"{API}/pages/{page_id}", json={"archived": True})
        reponse.raise_for_status()
        return reponse.json()

    # ---------- helpers ----------
    def _proprietes(self, ev: dict) -> dict:
        from normalize import groupe_valide

        heure = ev.get("heure") or ""
        # Garde : Notion refuse une heure invalide (400). '19h30', '?'... -> pas d'heure.
        if not re.match(r"^(0[01]\d|2[0-3]):[0-5]\d$", heure):
            heure = ""
        # Date SANS heure : l'horaire vit dans la colonne 'ð¢ Heure'.
        debut = ev["date"]
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", ev["artistes_brut"]) if g.strip()]
        groupes = [g for g in artistes if groupe_valide(g)][:5]
        proprietes = {
            # Titre complet ; les Groupes sont remplis Ã  partir de la tÃªte d'affiche.
            "ð¢ Artiste / Groupe": {"title": [{"text": {"content": ev.get("titre") or ev["artistes_brut"]}}]},
            "ð¢ Date": {"date": {"start": debut}},
            "ð¢ Lieu / Salle": {"rich_text": [{"text": {"content": ev.get("lieu", "")}}]},
            "ð¢ Ville / Pays": {"rich_text": [{"text": {"content": ev.get("ville", "")}}]},
            "ð¢ Type": {"select": {"name": ev.get("type", "Concert")}},
            "ðµ Validation": {"select": {"name": ev.get("validation", "Ã vÃ©rifier")}},
            "ð¢ Source": {"multi_select": [
                {"name": s} for s in dict.fromkeys(
                    (ev.get("_sources") or ([ev["source"]] if ev.get("source") else [])))
                if s]},
        }
        # Horaire dans une colonne sÃ©parÃ©e ('20:30') ; vide -> champ vidÃ©.
        proprietes["ð¢ Heure"] = {"rich_text": ([{"text": {"content": heure}}] if heure else [])}
        heure_fin = ev.get("heure_fin") or ""
        if not re.match(r"^(0[01]\d|2[0-3]):[0-5]\d$", heure_fin):
            heure_fin = ""  # mÃªme garde que l'heure de dÃ©but
        # Fin du concert quand une source la donne ; vide -> champ vidÃ©.
        proprietes["ð¢ Heure de fin"] = {
            "rich_text": ([{"text": {"content": heure_fin}}] if heure_fin else [])}
        if ev.get("departement"):
            proprietes["ð¢ DÃ©partement / Pays"] = {"rich_text": [{"text": {"content": ev["departement"]}}]}
        if ev.get("salle"):
            # PrÃ©cision du lieu ('AmphithÃ©Ã¢tre de Plein Air'...) ; vide -> non
            # Ã©crit (une prÃ©cision remplie Ã  la main n'est pas effacÃ©e).
            proprietes["ð¢ Salle / Espace"] = {"rich_text": [{"text": {"content": ev["salle"][:200]}}]}
        if groupes:
            # Tous les groupes dans UNE colonne, sÃ©parÃ©s par ' ; '.
            proprietes["ð¢ Groupes"] = {"rich_text": [
                {"text": {"content": " ; ".join(groupes)[:2000]}}]}
        if ev.get("image") and str(ev["image"]).startswith(("http://", "https://")):
            proprietes["ðµ Image / visuel"] = {"url": ev["image"]}
        if ev.get("categorie"):
            proprietes["ð¢ CatÃ©gorie"] = {"select": {"name": ev["categorie"]}}
        if ev.get("url_evenement"):
            # Page Ã©vÃ©nement : infos du concert (souvent la page scrapÃ©e).
            proprietes["ð¢ Lien Ã©vÃ©nement"] = {"url": ev["url_evenement"]}
        if ev.get("url_billetterie"):
            # Page d'achat des places, distincte de la page Ã©vÃ©nement
            # (parfois identiques, gÃ©nÃ©ralement diffÃ©rentes).
            proprietes["ð¢ Billetterie"] = {"url": ev["url_billetterie"]}
        if ev.get("prix"):
            proprietes["ð¢ Prix"] = {"rich_text": [{"text": {"content": ev["prix"][:200]}}]}
        if ev.get("description"):
            # Limite Notion : 2000 caractÃ¨res par texte riche.
            proprietes["ð¢ Description"] = {"rich_text": [{"text": {"content": ev["description"][:2000]}}]}
        # Toujours prÃ©sent : {"select": null} VIDE le champ (format officiel
        # Notion pour nettoyer ; un null nu est refusÃ©, erreur 400). Sans Ã§a,
        # un 'AnnulÃ©' pÃ©rimÃ© (Disiz au ZÃ©nith) resterait affichÃ©.
        proprietes["ð¢ Statut"] = ({"select": {"name": ev["statut_billetterie"]}}
                                   if ev.get("statut_billetterie") else {"select": None})
        if ev.get("complement"):
            # 'Tribute to...', 'OVERTURE feat. ...' : prÃ©cieux pour la suite.
            proprietes["ðµ Commentaires / Notes"] = {"rich_text": [{"text": {"content": ev["complement"]}}]}
        # 'ðµ Modifications Ã  vÃ©rifier' en multi-select : statuts manuels
        # ('Statut Ã  vÃ©rifier', 'TraitÃ©') + une Ã©tiquette simple par colonne
        # modifiÃ©e par un script (liste ev['_verifier'] fournie par la fusion ;
        # sans elle, rÃ¨gle du doute description/complÃ©ment pour les nouvelles
        # lignes).
        if "_verifier" in ev:
            etats = list(ev["_verifier"])
        else:
            # CRÃATION : jamais d'Ã©tiquette ('Statut Ã  vÃ©rifier' compris) ;
            # la colonne reste vide, seule ðµ Validation est posÃ©e. Le doute
            # annulation/report n'est signalÃ© que sur les lignes EXISTANTES
            # dont le contenu change (branche main.py).
            etats = []
        proprietes["ðµ Modifications Ã  vÃ©rifier"] = {"multi_select": [{"name": s} for s in etats]}
        return proprietes

    @staticmethod
    def _texte(prop) -> str:
        if not prop:
            return ""
        for cle in ("rich_text", "title"):
            morceaux = prop.get(cle, [])
            if morceaux:
                return "".join(m.get("plain_text", "") for m in morceaux)
        return ""

    @staticmethod
    def _select(prop) -> str:
        if not prop:
            return ""
        select = prop.get("select")
        if not select:
            return ""
        return select.get("name", "")

    @staticmethod
    def _multi(prop) -> list:
        """Noms d'une propriÃ©tÃ© Source (multi_select, ou ancien select) -> liste."""
        if not prop:
            return []
        if prop.get("multi_select"):
            return [s.get("name", "") for s in prop["multi_select"] if s.get("name")]
        if prop.get("select"):
            return [prop["select"].get("name", "")] if prop["select"].get("name") else []
        return []

    @staticmethod
    def _date_debut(prop) -> str:
        return ((prop or {}).get("date") or {}).get("start", "")[:10] if prop else ""
