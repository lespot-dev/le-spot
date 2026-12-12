"""Lecture/écriture de la base Notion Le Spot via l'API officielle.

Préfixes de colonnes : 🟢 = géré par les scripts (ne pas modifier dans Notion),
🔵 = modifiable directement dans Notion.
"""
import os
import re
import time

import requests

from config import NOTION_VERSION

API = "https://api.notion.com/v1"
API_DEEZER = "https://api.deezer.com"  # (plus utilisé : colonne Deezer abandonnée)

# Renommage automatique des colonnes existantes (une seule fois, idempotent).
RENOMMAGES = {
    "Artiste / Groupe": "🟢 Artiste / Groupe",
    "Catégorie": "🟢 Catégorie",
    "Date": "🟢 Date",
    "Type": "🟢 Type",
    "Lieu / Salle": "🟢 Lieu",
    "🟢 Lieu / Salle": "🟢 Lieu",
    "Salle / Espace": "🟢 Précision lieu",
    "🟢 Salle / Espace": "🟢 Précision lieu",
    "Ville / Pays": "🟢 Ville / Pays",
    "Département / Pays": "🟢 Département / Pays",
    "Source": "🟢 Source",
    "Lien source": "🟢 Lien événement",
    "🟢 Lien source": "🟢 Lien événement",
    "Lien agenda": "🟢 Lien Google Agenda",
    "🟢 Lien agenda": "🟢 Lien Google Agenda",
    "🔵 Statut à vérifier": "🔵 Modifications à vérifier",
    "Commentaires / Notes": "🔵 Commentaires / Notes",
    "Lien Deezer / Playlist": "🔵 Lien Deezer / Playlist",
    "Image / visuel": "🔵 Image / visuel",
    "Validation": "🔵 Validation",
}

class SessionLimitee(requests.Session):
    """Session API Notion avec débit limité (~3 requêtes/seconde en moyenne)
    et une relance automatique quand l'API répond 429 'Too Many Requests' :
    le header Retry-After est respecté, puis une seule nouvelle tentative."""

    def request(self, methode, url, **kwargs):
        time.sleep(0.35)
        reponse = super().request(methode, url, **kwargs)
        if reponse.status_code == 429:
            attente = int(reponse.headers.get("Retry-After", "2") or 2)
            print(f"[notion] limite de débit atteinte, nouvelle tentative dans {attente + 1}s...")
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
        """Renomme les colonnes existantes et crée les manquantes."""
        print(f"[notion] base utilisée : {self.db[:4]}...{self.db[-4:]} (longueur {len(self.db)})")
        reponse = self.session.get(f"{API}/databases/{self.db}")
        reponse.raise_for_status()
        existantes = reponse.json().get("properties", {})
        patch = {}
        cibles_prises = set(existantes)  # évite de renommer vers un nom déjà pris (erreur 400)
        for ancien, nouveau in RENOMMAGES.items():
            if ancien in existantes and nouveau not in cibles_prises:
                patch[ancien] = {"name": nouveau}
                cibles_prises.add(nouveau)
        if "🔵 Validation" not in existantes and "Validation" not in existantes:
            patch["🔵 Validation"] = {"select": {"options": [
                {"name": "À vérifier"}, {"name": "Validé"},
                {"name": "Écarté"},
            ]}}
        if "🟢 Source" not in existantes and "Source" not in existantes:
            patch["🟢 Source"] = {"multi_select": {}}
        elif existantes.get("🟢 Source", {}).get("type") == "select":
            # Passage en sélection multiple : un concert peut être annoncé par
            # plusieurs sources (Zénith + Label LN + See You Soon) ; chaque
            # origine reste visible sur la ligne. Tentative séparée et non
            # bloquante : si Notion refuse, à faire à la main (menu colonne).
            try:
                rep = self.session.patch(
                    f"{API}/databases/{self.db}",
                    json={"properties": {"🟢 Source": {"multi_select": {}}}})
                rep.raise_for_status()
                print("[notion] colonne Source passée en sélection multiple.")
            except requests.RequestException:
                print("[notion] Source n'a pas pu être convertie en multi-select "
                      "automatiquement : changer le type de la colonne à la main.")
        if "🟢 Département / Pays" not in existantes and "Département / Pays" not in existantes:
            patch["🟢 Département / Pays"] = {"rich_text": {}}
        if not any(k in existantes for k in ("🟢 Lien événement", "Lien source", "🟢 Lien source")):
            patch["🟢 Lien événement"] = {"url": {}}
        if "🟢 Billetterie" not in existantes:
            patch["🟢 Billetterie"] = {"url": {}}
        if "🟢 Prix" not in existantes:
            patch["🟢 Prix"] = {"rich_text": {}}
        if "🟢 Description" not in existantes:
            patch["🟢 Description"] = {"rich_text": {}}
        # On ne crée que si aucun ancien nom ne va le créer via un renommage
        # (sinon doublon de nom -> erreur 400).
        if "🔵 Image / visuel" not in existantes and "Image / visuel" not in existantes:
            patch["🔵 Image / visuel"] = {"url": {}}
        # On ne crée que si aucun ancien nom ne va le créer via un renommage
        # (sinon doublon de nom -> erreur 400).
        if not any(k in existantes for k in ("🟢 Lien Google Agenda", "Lien agenda", "🟢 Lien agenda")):
            patch["🟢 Lien Google Agenda"] = {"url": {}}
        if "🟢 Statut" not in existantes:
            patch["🟢 Statut"] = {"select": {"options": [
                {"name": "Complet"}, {"name": "Annulé"}, {"name": "Vérifier annulation"},
            ]}}
        if "🟢 Heure" not in existantes:
            patch["🟢 Heure"] = {"rich_text": {}}  # horaire séparé de la date
        if "🟢 Heure de fin" not in existantes:
            # Début et fin dans DEUX colonnes : plus simple à trier, filtrer
            # et réutiliser ('🟢 Heure' = début, inchangée).
            patch["🟢 Heure de fin"] = {"rich_text": {}}
        if not any(k in existantes for k in
                   ("🟢 Lieu", "Lieu", "🟢 Lieu / Salle", "Lieu / Salle")):
            patch["🟢 Lieu"] = {"rich_text": {}}
        if not any(k in existantes for k in
                   ("🟢 Précision lieu", "Salle / Espace", "🟢 Salle / Espace")):
            # Précision du lieu quand le site la donne : 'Amphithéâtre de
            # Plein Air' (Zénith de Nancy), 'Salle Erasme' (PMC),
            # 'Grande Salle' (L'Illiade)... vide sinon.
            patch["🟢 Précision lieu"] = {"rich_text": {}}
        if "🟢 Groupes" not in existantes:
            patch["🟢 Groupes"] = {"rich_text": {}}  # 'A ; B ; C' (fléchage Artistes)
        # Existe déjà sous l'ancien nom '🔵 Statut à vérifier' ? Le
        # renommage est dans RENOMMAGES ; ici on ne crée que si AUCUN des
        # deux noms n'existe, sinon doublon de colonne.
        if "🔵 Modifications à vérifier" not in existantes \
                and "🔵 Statut à vérifier" not in existantes:
            patch["🔵 Modifications à vérifier"] = {"multi_select": {"options": [
                {"name": "Statut à vérifier"}, {"name": "Traité"},
            ]}}
        elif existantes.get("🔵 Statut à vérifier", {}).get("type") == "select":
            # Renommage + passage en sélection multiple EN UN SEUL appel :
            # une étiquette simple par colonne modifiée par un script
            # ('Date modifiée', 'Prix modifié'...).
            patch["🔵 Statut à vérifier"] = {"name": "🔵 Modifications à vérifier",
                                             "multi_select": {}}
        if patch:
            rep = self.session.patch(f"{API}/databases/{self.db}", json={"properties": patch})
            rep.raise_for_status()
            print("[notion] structure mise à jour (renommages + colonnes).")
        # L'option 'À vérifier' de cette colonne devient 'Statut à vérifier'
        # (même id : les cases déjà remplies suivent le renommage). Non
        # bloquant : en cas d'échec, Notion recréera l'option à l'écriture.
        col_verif = (existantes.get("🔵 Modifications à vérifier")
                     or existantes.get("🔵 Statut à vérifier") or {})
        for opt in (col_verif.get("multi_select") or {}).get("options", []):
            if opt.get("name") == "À vérifier":
                try:
                    rep = self.session.patch(
                        f"{API}/databases/{self.db}",
                        json={"properties": {"🔵 Modifications à vérifier": {
                            "multi_select": {"options": [
                                {"id": opt["id"], "name": "Statut à vérifier"}]}}}})
                    rep.raise_for_status()
                    print("[notion] option 'À vérifier' renommée 'Statut à vérifier'.")
                except requests.RequestException:
                    print("[notion] renommage de l'option 'À vérifier' ignoré (non bloquant).")
                break
        # L'option 'Autre spectacle' de la colonne Type : permet de taguer à
        # la main ce qui n'est ni un concert ni un festival (théâtre, salon,
        # atelier...). Ajoutée une fois, sans toucher aux options existantes.
        # Non bloquant : en cas d'échec, l'option peut être créée à la main.
        col_type = existantes.get("🟢 Type") or {}
        noms_type = {o.get("name")
                     for o in (col_type.get("select") or {}).get("options", [])}
        if col_type.get("type") == "select" and "Autre spectacle" not in noms_type:
            try:
                opts = [{"id": o["id"], "name": o["name"]}
                        for o in (col_type["select"].get("options") or [])]
                opts.append({"name": "Autre spectacle"})
                rep = self.session.patch(
                    f"{API}/databases/{self.db}",
                    json={"properties": {"🟢 Type": {"select": {"options": opts}}}})
                rep.raise_for_status()
                print("[notion] option 'Autre spectacle' ajoutée à la colonne Type.")
            except requests.RequestException:
                print("[notion] ajout de l'option 'Autre spectacle' ignoré (non bloquant).")
        # Colonnes remplacées ou abandonnées : on les supprime automatiquement.
        # - Groupe 1-5 -> la colonne unique '🟢 Groupes' ('A ; B ; C') ;
        # - Lien Deezer 1-5 -> les pages artiste seront récupérées par le site
        #   et l'appli Le Spot via MusicBrainz, sans passer par Notion.
        # (échec non bloquant : à faire à la main sinon)
        for cle in ("🟢 Groupe 1", "🟢 Groupe 2", "🟢 Groupe 3", "🟢 Groupe 4", "🟢 Groupe 5",
                    "🔵 Lien Deezer 1", "🔵 Lien Deezer 2", "🔵 Lien Deezer 3",
                    "🔵 Lien Deezer 4", "🔵 Lien Deezer 5",
                    "🔵 Lien Deezer / Playlist",
                    "🟢 google_event_id", "google_event_id"):
            if cle in existantes:
                try:
                    self.session.patch(
                        f"{API}/databases/{self.db}",
                        json={"properties": {cle: None}},
                    ).raise_for_status()
                    print(f"[notion] colonne {cle} supprimée (remplacée ou abandonnée).")
                except requests.RequestException:
                    print(f"[notion] impossible de supprimer {cle} automatiquement (à faire à la main).")
        # Schéma réel APRÈS renommages/créations : les écritures ne ciblent que
        # les colonnes qui existent (jamais d'erreur 400 'is not a property').
        reponse = self.session.get(f"{API}/databases/{self.db}")
        reponse.raise_for_status()
        self.colonnes = set((reponse.json().get("properties") or {}).keys())

    # ---------- lecture ----------
    def lignes_existantes(self) -> list[dict]:
        """Toutes les lignes de la base, avec les champs utiles au dédoublonnage."""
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
                titre = self._texte(props.get("🟢 Artiste / Groupe"))
                tete, _ = tete_affiche(titre)
                noms = noms_artistes(tete)
                lignes.append({
                    "page_id": item["id"],
                    "titre": titre,
                    "premier": normaliser(noms[0]) if noms else "",
                    # Artistes aplatis en mots normalisés : la passe
                    # 'artistes' du dédoublonnage compare mot à mot
                    # ('bernard lavilliers tour' d'une source vs
                    # 'bernard lavilliers' de l'autre)
                    "noms": [w for x in noms for w in normaliser(x).split()],
                    "date": self._date_debut(props.get("🟢 Date")),
                    "lieu_norm": normaliser(self._texte(props.get("🟢 Lieu"))),
                    "empreinte": empreinte_artistes(titre),
                    "lien_agenda": (props.get("🟢 Lien Google Agenda") or {}).get("url") or "",
                    "url": ((props.get("🟢 Lien événement") or props.get("🟢 Billetterie")) or {}).get("url") or "",
                    "image": (props.get("🔵 Image / visuel") or {}).get("url") or "",
                    "validation": self._select(props.get("🔵 Validation")),
                    "source": self._select(props.get("🟢 Source")),
                    "sources": self._multi(props.get("🟢 Source")),
                    "heure": self._texte(props.get("🟢 Heure")),
                    "heure_fin": self._texte(props.get("🟢 Heure de fin")),
                    "salle": self._texte(props.get("🟢 Précision lieu")),
                    "lieu": self._texte(props.get("🟢 Lieu")),
                    "ville": self._texte(props.get("🟢 Ville / Pays")),
                    "prix": self._texte(props.get("🟢 Prix")),
                    "billetterie": (props.get("🟢 Billetterie") or {}).get("url") or "",
                    "lien": (props.get("🟢 Lien événement") or {}).get("url") or "",
                    "groupes": self._texte(props.get("🟢 Groupes")),
                    "description": self._texte(props.get("🟢 Description")),
                    "categorie": self._select(props.get("🟢 Catégorie")),
                    "a_verifier": [s.get("name", "") for s in
                                   ((props.get("🔵 Modifications à vérifier") or {})
                                    .get("multi_select") or [])],
                })
            if not donnees.get("has_more"):
                break
            cursor = donnees.get("next_cursor")
        return lignes

    # ---------- écriture ----------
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
        """Ne modifie que les champs listés (fusion sans écraser les données validées)."""
        toutes = self._proprietes(ev)
        colonnes = getattr(self, "colonnes", None)
        corps = {"properties": {k: v for k, v in toutes.items()
                                if k in champs and (not colonnes or k in colonnes)}}
        reponse = self.session.patch(f"{API}/pages/{page_id}", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    def signaler_disparition(self, page_id: str):
        """Ligne Laiterie à venir devenue introuvable sur le site : à vérifier."""
        corps = {"properties": {"🟢 Statut": {"select": {"name": "Vérifier annulation"}}}}
        reponse = self.session.patch(f"{API}/pages/{page_id}", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    def archiver(self, page_id: str):
        """Met une ligne à la corbeille Notion (récupérable dans 'Corbeille')."""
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
        # Date SANS heure : l'horaire vit dans la colonne '🟢 Heure'.
        debut = ev["date"]
        artistes = [g.strip() for g in re.split(r"\s+\+\s+", ev["artistes_brut"]) if g.strip()]
        groupes = [g for g in artistes if groupe_valide(g)][:5]
        proprietes = {
            # Titre complet ; les Groupes sont remplis à partir de la tête d'affiche.
            "🟢 Artiste / Groupe": {"title": [{"text": {"content": ev.get("titre") or ev["artistes_brut"]}}]},
            "🟢 Date": {"date": {"start": debut}},
            "🟢 Lieu": {"rich_text": [{"text": {"content": ev.get("lieu", "")}}]},
            "🟢 Ville / Pays": {"rich_text": [{"text": {"content": ev.get("ville", "")}}]},
            "🟢 Type": {"select": {"name": ev.get("type", "Concert")}},
            "🔵 Validation": {"select": {"name": ev.get("validation", "À vérifier")}},
            "🟢 Source": {"multi_select": [
                {"name": s} for s in dict.fromkeys(
                    (ev.get("_sources") or ([ev["source"]] if ev.get("source") else [])))
                if s]},
        }
        # Horaire dans une colonne séparée ('20:30') ; vide -> champ vidé.
        proprietes["🟢 Heure"] = {"rich_text": ([{"text": {"content": heure}}] if heure else [])}
        heure_fin = ev.get("heure_fin") or ""
        if not re.match(r"^(0[01]\d|2[0-3]):[0-5]\d$", heure_fin):
            heure_fin = ""  # même garde que l'heure de début
        # Fin du concert quand une source la donne ; vide -> champ vidé.
        proprietes["🟢 Heure de fin"] = {
            "rich_text": ([{"text": {"content": heure_fin}}] if heure_fin else [])}
        if ev.get("departement"):
            proprietes["🟢 Département / Pays"] = {"rich_text": [{"text": {"content": ev["departement"]}}]}
        if ev.get("salle"):
            # Précision du lieu ('Amphithéâtre de Plein Air'...) ; vide -> non
            # écrit (une précision remplie à la main n'est pas effacée).
            proprietes["🟢 Précision lieu"] = {"rich_text": [{"text": {"content": ev["salle"][:200]}}]}
        if groupes:
            # Tous les groupes dans UNE colonne, séparés par ' ; '.
            proprietes["🟢 Groupes"] = {"rich_text": [
                {"text": {"content": " ; ".join(groupes)[:2000]}}]}
        if ev.get("image") and str(ev["image"]).startswith(("http://", "https://")):
            proprietes["🔵 Image / visuel"] = {"url": ev["image"]}
        if ev.get("categorie"):
            proprietes["🟢 Catégorie"] = {"select": {"name": ev["categorie"]}}
        if ev.get("url_evenement"):
            # Page événement : infos du concert (souvent la page scrapée).
            proprietes["🟢 Lien événement"] = {"url": ev["url_evenement"]}
        if ev.get("url_billetterie"):
            # Page d'achat des places, distincte de la page événement
            # (parfois identiques, généralement différentes).
            proprietes["🟢 Billetterie"] = {"url": ev["url_billetterie"]}
        if ev.get("prix"):
            proprietes["🟢 Prix"] = {"rich_text": [{"text": {"content": ev["prix"][:200]}}]}
        if ev.get("description"):
            # Limite Notion : 2000 caractères par texte riche.
            proprietes["🟢 Description"] = {"rich_text": [{"text": {"content": ev["description"][:2000]}}]}
        # Toujours présent : {"select": null} VIDE le champ (format officiel
        # Notion pour nettoyer ; un null nu est refusé, erreur 400). Sans ça,
        # un 'Annulé' périmé (Disiz au Zénith) resterait affiché.
        proprietes["🟢 Statut"] = ({"select": {"name": ev["statut_billetterie"]}}
                                   if ev.get("statut_billetterie") else {"select": None})
        if ev.get("complement"):
            # 'Tribute to...', 'OVERTURE feat. ...' : précieux pour la suite.
            proprietes["🔵 Commentaires / Notes"] = {"rich_text": [{"text": {"content": ev["complement"]}}]}
        # '🔵 Modifications à vérifier' en multi-select : statuts manuels
        # ('Statut à vérifier', 'Traité') + une étiquette simple par colonne
        # modifiée par un script (liste ev['_verifier'] fournie par la fusion ;
        # sans elle, règle du doute description/complément pour les nouvelles
        # lignes).
        if "_verifier" in ev:
            etats = list(ev["_verifier"])
        else:
            # CRÉATION : jamais d'étiquette ('Statut à vérifier' compris) ;
            # la colonne reste vide, seule 🔵 Validation est posée. Le doute
            # annulation/report n'est signalé que sur les lignes EXISTANTES
            # dont le contenu change (branche main.py).
            etats = []
        proprietes["🔵 Modifications à vérifier"] = {"multi_select": [{"name": s} for s in etats]}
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
        """Noms d'une propriété Source (multi_select, ou ancien select) -> liste."""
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
