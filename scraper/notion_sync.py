"""Lecture/écriture de la base Notion Le Spot via l'API officielle.

Préfixes de colonnes : 🟢 = géré par les scripts (ne pas modifier dans Notion),
🔵 = modifiable directement dans Notion.
"""
import os
import re
import time
from urllib.parse import quote

import requests

from config import NOTION_VERSION

API = "https://api.notion.com/v1"
API_DEEZER = "https://api.deezer.com"

# Renommage automatique des colonnes existantes (une seule fois, idempotent).
RENOMMAGES = {
    "Artiste / Groupe": "🟢 Artiste / Groupe",
    "Catégorie": "🟢 Catégorie",
    "Date": "🟢 Date",
    "Type": "🟢 Type",
    "Lieu / Salle": "🟢 Lieu / Salle",
    "Ville / Pays": "🟢 Ville / Pays",
    "Département / Pays": "🟢 Département / Pays",
    "Source": "🟢 Source",
    "Lien source": "🟢 Lien événement",
    "🟢 Lien source": "🟢 Lien événement",
    "Lien agenda": "🟢 Lien Google Agenda",
    "🟢 Lien agenda": "🟢 Lien Google Agenda",
    "Commentaires / Notes": "🔵 Commentaires / Notes",
    "Lien Deezer / Playlist": "🔵 Lien Deezer / Playlist",
    "Image / visuel": "🔵 Image / visuel",
    "Validation": "🔵 Validation",
}

_dernier_appel_deezer = 0.0


def lien_deezer(type_recherche: str, requete: str) -> tuple[str, bool]:
    """(url, trouve) via l'API publique Deezer, avec limiteur d'appels."""
    global _dernier_appel_deezer
    attente = 0.25 - (time.time() - _dernier_appel_deezer)
    if attente > 0:
        time.sleep(attente)
    _dernier_appel_deezer = time.time()
    try:
        reponse = requests.get(f"{API_DEEZER}/search/{type_recherche}",
                               params={"limit": 1, "q": requete}, timeout=10)
        donnees = reponse.json().get("data") or []
        if donnees:
            return donnees[0].get("link") or "", True
    except (requests.RequestException, ValueError):
        pass
    return "https://www.deezer.com/search/" + quote(requete), False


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
            patch["🟢 Source"] = {"select": {"options": [
                {"name": "Laiterie"}, {"name": "Molodoï"},
                {"name": "Grillen"}, {"name": "Noumatrouff"},
            ]}}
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
        if "🟢 Groupes" not in existantes:
            patch["🟢 Groupes"] = {"rich_text": {}}  # 'A ; B ; C' (fléchage Artistes)
        if "🔵 Statut à vérifier" not in existantes:
            patch["🔵 Statut à vérifier"] = {"select": {"options": [
                {"name": "À vérifier"}, {"name": "Traité"},
            ]}}
        if "🔵 Lien Deezer / Playlist" not in existantes:
            patch["🔵 Lien Deezer / Playlist"] = {"url": {}}
        if patch:
            rep = self.session.patch(f"{API}/databases/{self.db}", json={"properties": patch})
            rep.raise_for_status()
            print("[notion] structure mise à jour (renommages + colonnes).")
        # Colonnes remplacées ou abandonnées : on les supprime automatiquement.
        # - Groupe 1-5 -> la colonne unique '🟢 Groupes' ('A ; B ; C') ;
        # - Lien Deezer 1-5 -> les pages artiste seront récupérées par le site
        #   et l'appli Le Spot via MusicBrainz, sans passer par Notion.
        # (échec non bloquant : à faire à la main sinon)
        for cle in ("🟢 Groupe 1", "🟢 Groupe 2", "🟢 Groupe 3", "🟢 Groupe 4", "🟢 Groupe 5",
                    "🔵 Lien Deezer 1", "🔵 Lien Deezer 2", "🔵 Lien Deezer 3",
                    "🔵 Lien Deezer 4", "🔵 Lien Deezer 5",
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
                    "date": self._date_debut(props.get("🟢 Date")),
                    "lieu_norm": normaliser(self._texte(props.get("🟢 Lieu / Salle"))),
                    "empreinte": empreinte_artistes(titre),
                    "lien_agenda": (props.get("🟢 Lien Google Agenda") or {}).get("url") or "",
                    "url": ((props.get("🟢 Lien événement") or props.get("🟢 Billetterie")) or {}).get("url") or "",
                    "image": (props.get("🔵 Image / visuel") or {}).get("url") or "",
                    "validation": self._select(props.get("🔵 Validation")),
                    "source": self._select(props.get("🟢 Source")),
                    "a_verifier": self._select(props.get("🔵 Statut à vérifier")),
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
            "🟢 Lieu / Salle": {"rich_text": [{"text": {"content": ev.get("lieu", "")}}]},
            "🟢 Ville / Pays": {"rich_text": [{"text": {"content": ev.get("ville", "")}}]},
            "🟢 Type": {"select": {"name": ev.get("type", "Concert")}},
            "🔵 Validation": {"select": {"name": ev.get("validation", "À vérifier")}},
            "🟢 Source": {"select": {"name": ev.get("source", "")}},
        }
        # Horaire dans une colonne séparée ('20:30') ; vide -> champ vidé.
        proprietes["🟢 Heure"] = {"rich_text": ([{"text": {"content": heure}}] if heure else [])}
        if ev.get("departement"):
            proprietes["🟢 Département / Pays"] = {"rich_text": [{"text": {"content": ev["departement"]}}]}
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
        # Rappel non bloquant : description/complément parlent d'annulation,
        # de report ou de complet alors que 🟢 Statut est vide -> 'À vérifier'.
        # (La fusion ne réécrit jamais une case passée à 'Traité' à la main.)
        a_verifier = bool(re.search(r"annul|cancel|report|complet",
                                    f"{ev.get('description', '')} {ev.get('complement', '')}",
                                    re.I)) and not ev.get("statut_billetterie")
        proprietes["🔵 Statut à vérifier"] = ({"select": {"name": "À vérifier"}}
                                               if a_verifier else {"select": None})
        # Deezer : playlist (festival + année) uniquement. Les pages artiste
        # seront récupérées par le site et l'appli Le Spot via MusicBrainz.
        if ev.get("type") == "Festival":
            url, trouve = lien_deezer("playlist", f"{ev['artistes_brut']} {debut[:4]}")
            proprietes["🔵 Lien Deezer / Playlist"] = {"url": url}
            if not trouve:
                proprietes["🔵 Commentaires / Notes"] = {"rich_text": [
                    {"text": {"content": "Playlist Deezer à compléter : rien trouvé automatiquement."}}]}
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
