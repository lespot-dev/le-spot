/**
* Canal manuel : agenda Google du Spot -> Notion.
* Installation : voir guide. Nécessite le service avancé Calendar API v3
* et la Script Property NOTION_TOKEN.
*/
const AGENDA_ID = 'METTRE_ICI_ID_AGENDA_LE_SPOT';
const DATABASE_ID = 'METTRE_ICI_ID_BASE_NOTION';
const VERSION_NOTION = '2022-06-28';
// ColorId Google -> catégories Le Spot (identique à scraper/config.py).
const COULEURS_CATEGORIE = {
'11': 'Revolt', '7': 'Neon', '2': 'Echo', '4': 'Glow',
'3': 'Flow', '5': 'Harmony', '6': 'Vibes', '8': 'Ritual',
};
function syncAgenda() {
const maintenant = new Date();
const dansSixMois = new Date(maintenant.getTime() + 180 * 24 * 60 * 60 * 1000);
const reponse = Calendar.Events.list(AGENDA_ID, {
timeMin: maintenant.toISOString(),
timeMax: dansSixMois.toISOString(),
singleEvents: true,
showDeleted: true,
maxResults: 250,
});
let crees = 0, maj = 0;
(reponse.items || []).forEach(function (ev) {
const categorie = COULEURS_CATEGORIE[String(ev.colorId)];
if (!categorie && ev.status !== 'cancelled') return; // pas un événement
catégorisé -> on ignore
if (ev.status === 'cancelled') { marquerAnnule(ev); return; }
if (synchroniserEvenement(ev, categorie)) maj++; else crees++;
});
Logger.log('Sync agenda terminée : ' + crees + ' créée(s), ' + maj + ' mise(s) à
jour.');
}
/** Installe le déclencheur quotidien à 5h. À exécuter une seule fois. */
function installerDeclencheur() {
ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
ScriptApp.newTrigger('syncAgenda').timeBased().everyDays(1).atHour(5).create();
}
// ---------- Notion ----------
function synchroniserEvenement(ev, categorie) {
const existant = chercherParGoogleId(ev.id);
const titre = ev.summary || '(sans titre)';
const noms = titre.split(/\s*[+&,]\s*|\s+avec\s+/i);
const debut = (ev.start && (ev.start.dateTime || ev.start.date)) || '';
const heure = debut.indexOf('T') > 0 ? debut.substring(11, 16) : '';
const lieu = decouperLieu(ev.location || '');
const props = {
'Artiste / Groupe': { title: [{ text: { content: noms[0] || titre } }] },
'Groupes': { rich_text: [{ text: { content: titre } }] },
'Date': { date: { start: debut } },
'Lieu / Salle': { rich_text: [{ text: { content: lieu.salle } }] },
'Ville / Pays': { rich_text: [{ text: { content: lieu.ville } }] },
'Catégorie': { select: { name: categorie } },
'Type': { select: { name: /festival/i.test(titre) ? 'Festival' : 'Concert' } },
'Validation': { select: { name: 'À vérifier' } },
'Source': { select: { name: 'Agenda Le Spot' } },
'google_event_id': { rich_text: [{ text: { content: ev.id } }] },
};
if (existant) {
// Fusion : on complète seulement ce qui manque côté Notion.
const patch = {};
if (!existant.proprietes['Catégorie'] && categorie) patch['Catégorie'] =
props['Catégorie'];
if (!existant.proprietes['Lieu / Salle'] && lieu.salle) patch['Lieu / Salle'] =
props['Lieu / Salle'];
if (!existant.proprietes['Ville / Pays'] && lieu.ville) patch['Ville / Pays'] =
props['Ville / Pays'];
if (Object.keys(patch).length) appelNotion('/pages/' +
existant.id, 'PATCH', { properties: patch });
return true;
}
appelNotion('/pages', 'POST', { parent: { database_id: DATABASE_ID }, properties:
props });
return false;
}
function marquerAnnule(ev) {
const existant = chercherParGoogleId(ev.id);
if (existant && existant.proprietes['Validation'] &&
 existant.proprietes['Validation'].select &&
existant.proprietes['Validation'].select.name !== 'Publié') {
appelNotion('/pages/' + existant.id, 'PATCH', {
properties: { 'Validation': { select: { name: 'Écarté' } } },
});
}
}
function chercherParGoogleId(googleId) {
const corps = {
filter: { property: 'google_event_id', rich_text: { equals: googleId } },
page_size: 1,
};
const donnees = appelNotion('/databases/' + DATABASE_ID + '/query', 'POST',
corps);
if (!donnees.results || !donnees.results.length) return null;
const page = donnees.results[0];
return { id: page.id, proprietes: page.properties };
}
function decouperLieu(location) {
// "Salle, Ville, Pays" -> { salle, ville } (même logique que ton scénario Make).
const morceaux = (location || '').split(',').map(function (m) { return
m.trim(); });
return { salle: morceaux[0] || '', ville:
morceaux.slice(1).filter(Boolean).join(', ') };
}
function appelNotion(chemin, methode, corps) {
const token = PropertiesService.getScriptProperties().getProperty('NOTION_TOKEN');
const reponse = UrlFetchApp.fetch('https://api.notion.com/v1' + chemin, {
method: methode,
contentType: 'application/json',
headers: { 'Authorization': 'Bearer ' + token, 'Notion-Version': VERSION_NOTION },
payload: JSON.stringify(corps || {}),
muteHttpExceptions: true,
});
const code = reponse.getResponseCode();
if (code >= 300) throw new Error('Notion ' + code + ' : ' +
reponse.getContentText());
return JSON.parse(reponse.getContentText() || '{}');
}
