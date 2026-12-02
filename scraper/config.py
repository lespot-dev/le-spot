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
PSEUDO_MOTS = {"hip": "Flow", "hop": "Flow", "rnb": "Flow", "rock": "Echo", "groove": "Vibes", "dark": "Ritual", "world": "Vibes"}

# Sources de scraping. Le lieu/ville sont fixes par source : plus fiables que le parsing.
SOURCES = {
    "Laiterie": {"url": "https://www.artefact.org/la-laiterie/programmation/", "lieu": "La Laiterie", "ville": "Strasbourg, France"},
    # Prochaines à ajouter une fois la Laiterie validée :
    # "Molodoi": {"url": "https://molodoi.net/...", "lieu": "Le Molodoï", "ville": "Strasbourg, France"},
    # "Grillen": {"url": "https://legrillen.com/...", "lieu": "Le Grillen", "ville": "Colmar, France"},
    # "Noumatrouff": {"url": "https://noumatrouff.fr/...", "lieu": "Le Noumatrouff", "ville": "Mulhouse, France"},
}
