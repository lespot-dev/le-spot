"""Lecture/écriture de la base Notion Le Spot via l'API officielle.

Préfixes de colonnes : 🟢 = géré par les scripts (ne pas modifier dans Notion),
🔵 = modifiable directement dans Notion.
"""
import os

import requests

from config import NOTION_VERSION

API = "https://api.notion.com/v1"

# Renommage automatique des colonnes existantes (une seule fois, idempotent).
RENOMMAGES = {
    "Artiste / Groupe": "🟢 Artiste / Groupe",
    "Catégorie": "🟢 Catégorie",
    "Date": "🟢 Date",
    "Type": "🟢 Type",
    "Lieu / Salle": "🟢 Lieu / Salle",
    "Ville / Pays": "🟢 Ville / Pays",
    "Département / Pays": "🟢 Département / Pays",
    "google_event_id": "🟢 google_event_id",
    "Source": "🟢 Source",
    "Lien événement": "🟢 Lien événement",
    "Commentaires / Notes": "🔵 Commentaires / Notes",
    "Lien Deezer / Playlist": "🔵 Lien Deezer / Playlist",
    "Image / visuel": "🔵 Image / visuel",
    "Validation": "🔵 Validation",
}


class Notion:
    def __init__(self):
        self.token = os.environ["NOTION_TOKEN"]
        self.db = os.environ["NOTION_DATABASE_ID"]
        self.session = requests.Session()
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
        for ancien, nouveau in RENOMMAGES.items():
            if ancien in existantes:
                patch[ancien] = {"name": nouveau}
        if "🔵 Validation" not in existantes and "Validation" not in existantes:
            patch["🔵 Validation"] = {"select": {"options": [
                {"name": "À vérifier"}, {"name": "Vérifié"},
                {"name": "Publié"}, {"name": "Écarté"},
            ]}}
        if "🟢 Source" not in existantes and "Source" not in existantes:
            patch["🟢 Source"] = {"select": {"options": [
                {"name": "Laiterie"}, {"name": "Molodoï"},
                {"name": "Grillen"}, {"name": "Noumatrouff"},
            ]}}
        if "🟢 Département / Pays" not in existantes and "Département / Pays" not in existantes:
            patch["🟢 Département / Pays"] = {"rich_text": {}}
        for g in range(1, 6):
            if f"🟢 Groupe {g}" not in existantes:
                patch[f"🟢 Groupe {g}"] = {"rich_text": {}}
            if f"🔵 Lien Deezer {g}" not in existantes:
                patch[f"🔵 Lien Deezer {g}"] = {"url": {}}
        if patch:
            rep = self.session.patch(f"{API}/databases/{self.db}", json={"properties": patch})
            rep.raise_for_status()
            print("[notion] structure mise à jour (renommages + colonnes).")

    # ---------- lecture ----------
    def lignes_existantes(self) -> list[dict]:
        """Toutes les lignes de la base, avec les champs utiles au dédoublonnage."""
        from normalize import empreinte_artistes, normaliser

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
                lignes.append({
                    "page_id": item["id"],
                    "titre": titre,
                    "date": self._date_debut(props.get("🟢 Date")),
                    "lieu_norm": normaliser(self._texte(props.get("🟢 Lieu / Salle"))),
                    "empreinte": empreinte_artistes(titre),
                    "google_event_id": self._texte(props.get("🟢 google_event_id")),
                    "url": (props.get("🟢 Lien événement") or {}).get("url") or self._texte(props.get("🟢 Lien événement")),
                    "validation": self._select(props.get("🔵 Validation")),
                    "source": self._select(props.get("🟢 Source")),
                })
            if not donnees.get("has_more"):
                break
            cursor = donnees.get("next_cursor")
        return lignes

    # ---------- écriture ----------
    def creer(self, ev: dict):
        corps = {"parent": {"database_id": self.db}, "properties": self._proprietes(ev)}
        reponse = self.session.post(f"{API}/pages", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    def mettre_a_jour(self, page_id: str, ev: dict, champs: set[str]):
        """Ne modifie que les champs listés (fusion sans écraser les données validées)."""
        toutes = self._proprietes(ev)
        corps = {"properties": {k: v for k, v in toutes.items() if k in champs}}
        reponse = self.session.patch(f"{API}/pages/{page_id}", json=corps)
        reponse.raise_for_status()
        return reponse.json()

    # ---------- helpers ----------
    def _proprietes(self, ev: dict) -> dict:
        from normalize import noms_artistes

        noms = noms_artistes(ev["artistes_brut"])
        debut = ev["date"] + (f"T{ev['heure']}:00+01:00" if ev.get("heure") else "")
        proprietes = {
            "🟢 Artiste / Groupe": {"title": [{"text": {"content": noms[0] if noms else ev["artistes_brut"]}}]},
            "🟢 Date": {"date": {"start": debut}},
            "🟢 Lieu / Salle": {"rich_text": [{"text": {"content": ev.get("lieu", "")}}]},
            "🟢 Ville / Pays": {"rich_text": [{"text": {"content": ev.get("ville", "")}}]},
            "🟢 Type": {"select": {"name": ev.get("type", "Concert")}},
            "🔵 Validation": {"select": {"name": ev.get("validation", "À vérifier")}},
            "🟢 Source": {"select": {"name": ev.get("source", "Laiterie")}},
        }
        if ev.get("categorie"):
            proprietes["🟢 Catégorie"] = {"select": {"name": ev["categorie"]}}
        if ev.get("google_event_id"):
            proprietes["🟢 google_event_id"] = {"rich_text": [{"text": {"content": ev["google_event_id"]}}]}
        if ev.get("url_billetterie"):
            proprietes["🟢 Lien événement"] = {"url": ev["url_billetterie"]}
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
    def _date_debut(prop) -> str:
        return ((prop or {}).get("date") or {}).get("start", "")[:10] if prop else ""
