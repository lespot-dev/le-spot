# Configuration centrale du projet Le Spot.
NOTION_VERSION = "2022-06-28"
# Seuil de similarité des empreintes d'artistes pour déclarer un doublon.
# 0.80 = équilibré ; monter vers 0.9 si trop de fusions abusives, baisser si des doublons passent.
SEUIL_SIMILARITE = 0.80
# ColorIds Google Calendar -> catégories Le Spot (reprend ta table, corrigée).
COLORID_VERS_CATEGORIE = {
"11": "Revolt", # rouge tomato
"7": "Neon", # bleu peacock
"2": "Echo", # vert sage
"4": "Glow", # rose flamingo
"3": "Flow", # violet grape
"5": "Harmony", # jaune banana
"6": "Vibes", # orange tangerine
"8": "Ritual", # graphite (pas de marron chez Google)
}
# Détection de catégorie à partir des genres affichés sur les sites.
# Les catégories sont scorées par nombre de mots-clés trouvés.
MOTS_CLES_CATEGORIE = {
"Revolt": ["metal", "metallique", "punk", "hardcore", "stoner", "doom", "grunge", "heavy", "rage"],
"Neon": ["electro", "techno", "house", "trance", "psytrance", "drum", "dnb", "idm", "club", "cyb"],
"Echo": ["indie", "folk", "acoustic", "singer", "songwriter", "shoegaze", "dream"],
"Glow": ["pop", "chanson"],
"Flow": ["rap", "hip", "hop", "drill", "trap", "rnb"],
"Harmony": ["classique", "classical", "jazz", "baroque", "avant-prog"],
"Vibes": ["reggae", "soul", "funk", "dub", "blues", "afrobeat", "groove"],
"Ritual": ["pagan", "neo-folk", "medieval", "ritual", "dark"],
}
# Mots qui comptent pour plusieurs catégories : "hip hop" -> Flow, "rock" seul -> Echo.
PSEUDO_MOTS = {"hip": "Flow", "hop": "Flow", "rnb": "Flow", "rock": "Echo", "groove": "Vibes", "dark": "Ritual", "world": "Vibes"}
# Sources de scraping. Le lieu/ville sont fixes par source : plus fiables que le parsing.
SOURCES = {
"Laiterie": {"url": "https://www.artefact.org/la-laiterie/programmation/", "lieu": "La Laiterie", "ville": "StFrance"},
# Prochaines à ajouter une fois la Laiterie validée :
# "Molodoi": {"url": "https://molodoi.net/...", "lieu": "Le Molodoï", "ville":
"Strasbourg, France"},
# "Grillen": {"url": "https://legrillen.com/...", "lieu": "Le Grillen", "ville":
"Colmar, France"},
# "Noumatrouff":{"url": "https://noumatrouff.fr/...", "lieu": "Le Noumatrouff",
"ville": "Mulhouse, France"},
}

