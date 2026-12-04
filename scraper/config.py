# Configuration centrale du projet Le Spot.
NOTION_VERSION = "2022-06-28"

# Seuil de similarité des empreintes d'artistes pour déclarer un doublon.
# 0.80 = équilibré ; monter vers 0.9 si trop de fusions abusives, baisser si des doublons passent.
SEUIL_SIMILARITE = 0.80

# ColorIds Google Calendar -> catégories Le Spot.
COLORID_VERS_CATEGORIE = {
    "11": "Revolt",   # Tomato (rouge)
    "7": "Neon",      # Peacock (bleu)
    "2": "Echo",      # Sage (vert)
    "4": "Glow",      # Flamingo (rose)
    "3": "Flow",      # Grape (violet)
    "5": "Harmony",   # Banana (jaune)
    "6": "Vibes",     # Tangerine (orange)
    "8": "Ritual",    # Graphite (gris)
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
# ("dark" volontairement absent : "Dark Music" peut être Revolt ou Neon -> choix manuel.)
PSEUDO_MOTS = {"hip": "Flow", "hop": "Flow", "rnb": "Flow", "rock": "Echo", "groove": "Vibes", "world": "Vibes"}

# Sources de scraping : lieu/ville/département fixés par source (mêmes libellés
# canoniques que Google Agenda), plus fiables que le parsing.
SOURCES = {
    "Laiterie": {
        "url": "https://www.artefact.org/la-laiterie/programmation/",
        "lieu": "La Laiterie Strasbourg",
        "ville": "Strasbourg, France",
        "dept": "67 – Bas-Rhin",
    },
    # Prochaines à ajouter une fois la Laiterie validée :
    # "Molodoi": {"url": "https://molodoi.net/...", "lieu": "Le Molodoï", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin"},
    # "Grillen": {"url": "https://legrillen.com/...", "lieu": "Le Grillen", "ville": "Colmar, France", "dept": "68 – Haut-Rhin"},
    # "Noumatrouff": {"url": "https://noumatrouff.fr/...", "lieu": "Le Noumatrouff", "ville": "Mulhouse, France", "dept": "68 – Haut-Rhin"},
}
