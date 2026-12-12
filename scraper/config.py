# Configuration centrale du projet Le Spot.
NOTION_VERSION = "2022-06-28"

# Seuil de similaritÃ© des empreintes d'artistes pour dÃ©clarer un doublon.
# 0.80 = Ã©quilibrÃ© ; monter vers 0.9 si trop de fusions abusives, baisser si des doublons passent.
SEUIL_SIMILARITE = 0.80

# ColorIds Google Calendar -> catÃ©gories Le Spot.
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

# DÃ©tection de catÃ©gorie Ã  partir des genres affichÃ©s sur les sites.
# Les catÃ©gories sont scorÃ©es par nombre de mots-clÃ©s trouvÃ©s (un mot-clÃ© peut
# Ãªtre une expression comme "musique du monde").
MOTS_CLES_CATEGORIE = {
    "Revolt": ["metal", "metallique", "punk", "hardcore", "stoner", "doom", "grunge", "heavy", "rage", "grindcore", "thrash"],
    "Neon": ["electro", "techno", "house", "trance", "psytrance", "drum", "dnb", "idm", "club", "cyb", "bass", "dubstep", "tekno", "acid", "rave"],
    "Echo": ["indie", "folk", "acoustic", "singer", "songwriter", "shoegaze", "dream", "post rock"],
    "Glow": ["pop", "chanson", "chanson francaise", "variete"],
    "Flow": ["rap", "hip", "hop", "drill", "trap", "rnb"],
    "Harmony": ["classique", "classical", "jazz", "baroque", "avant-prog", "opera"],
    "Vibes": ["reggae", "soul", "funk", "dub", "blues", "afrobeat", "groove", "gospel", "musique du monde"],
    "Ritual": ["pagan", "neo-folk", "medieval", "ritual", "dark"],
}

# Mots qui comptent pour plusieurs catÃ©gories : "hip hop" -> Flow, "rock" seul -> Echo.
# ("dark" volontairement absent : "Dark Music" peut Ãªtre Revolt ou Neon -> choix manuel.)
PSEUDO_MOTS = {"hip": "Flow", "hop": "Flow", "rnb": "Flow", "rock": "Echo", "groove": "Vibes", "world": "Vibes"}

# Styles composÃ©s Ã©crits par les sites ('#MÃ©talcore' Ã  la Laiterie, genres
# PMC, Z7...) : chaque style reconnu dans les genres INJECTE ses mots-clÃ©s
# avant le scoring de detecter_categorie (clÃ© = style tel qu'affichÃ©, valeur
# = mots-clÃ©s dÃ©jÃ  connus de MOTS_CLES_CATEGORIE). Un style manquant se
# rÃ¨gle ICI (une ligne), pas dans MOTS_CLES_CATEGORIE. Exemple : sans la
# 1re ligne, 'MÃ©talcore' (I Prevail) ne donnait aucune catÃ©gorie.
STYLES_ALIASES = {
    "metalcore": "metal hardcore",
    "post hardcore": "hardcore",
    "death metal": "metal",
    "black metal": "metal",
    "doom metal": "metal doom",
    "thrash metal": "metal thrash",
    "nu metal": "metal",
    "neo metal": "metal",
    "stoner rock": "stoner",
    "sludge": "doom",
    "mathcore": "metal hardcore",
    "screamo": "punk hardcore",
    "emo": "punk hardcore",
    "post punk": "punk",
    "punk rock": "punk",
    "hard rock": "rock",
    "rock alternatif": "rock",
    "rock progressif": "rock",
    "psych rock": "rock",
    "psychedelique": "rock",
    "electro pop": "electro pop",
    "synthpop": "electro pop",
    "electronica": "electro",
    "musique electronique": "electro",
    "drum and bass": "drum dnb",
    "jungle": "dnb",
    "breakbeat": "bass",
    "lo fi": "electro",
    "hip hop": "rap",
    "afro beat": "afrobeat",
    "afro": "afrobeat",
    "latino": "musique du monde",
    "salsa": "musique du monde",
    "cumbia": "musique du monde",
    "klezmer": "musique du monde",
    "fado": "musique du monde",
    "rai": "musique du monde",
    "vocal jazz": "jazz",
    "jazz fusion": "jazz funk",
    "electro jazz": "jazz electro",
}

# SoirÃ©es multi-artistes Ã  typer "Festival" alors qu'aucun mot "festival"
# n'apparaÃ®t dans leur titre (le dÃ©but du titre est retirÃ© avant la
# sÃ©paration des artistes, ex. 'XPRESSION DUB #4 BRAIN DAMAGE...' ->
# artistes = 'BRAIN DAMAGE X SIR JEAN + ...').
FESTIVELS_TITRES = ("xpression dub", "x-mas party")

# Sources de scraping : lieu/ville/dÃ©partement fixÃ©s par source (mÃªmes libellÃ©s
# canoniques que Google Agenda), plus fiables que le parsing.
# "parseur" choisit la fonction de scraping (sources.py) ;
# "types" filtre les familles d'Ã©vÃ©nements (rÃ©seau ZÃ©nith...) ;
# "categories" / "genres_exclus" filtre les catÃ©gories affichÃ©es par le site.
SOURCES = {
    "Laiterie": {
        "nom": "Laiterie", "parseur": "laiterie",
        "url": "https://www.artefact.org/la-laiterie/programmation/",
        "lieu": "La Laiterie Strasbourg", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "Grillen": {
        "nom": "Grillen", "parseur": "grillen",
        "url": "https://grillen.colmar.fr/agenda",
        "lieu": "Le Grillen", "ville": "Colmar, France", "dept": "68 â Haut-Rhin",
    },
    "Headbang": {
        "nom": "Headbang", "parseur": "headbang",
        "url": "https://www.headbang.eu/events/",
        "lieu": "", "ville": "", "dept": "",  # salle variable : lue sur chaque carte
    },
    "Maison Bleue": {
        "nom": "Maison Bleue", "parseur": "maison_bleue",
        "url": "https://www.lamaisonbleue-stbg.com/agenda/",
        # Bouton 'En savoir plus' qui charge la suite du listing en Ajax sans
        # changer d'URL : le navigateur clique dessus avant de rendre.
        "cliques": "en savoir plus|load more",
        "lieu": "La Maison Bleue", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
        # genres Ã  ignorer (pas des concerts) :
        "genres_exclus": ["KaraokÃ©", "Spectacle", "Cabaret"],
    },
    "Halle VerriÃ¨re": {
        "nom": "Halle VerriÃ¨re", "parseur": "halle_verriere",
        "url": "https://halle-verriere.fr/programmation/?type=musique+musique-art",
        "lieu": "La Halle VerriÃ¨re", "ville": "Meisenthal, France", "dept": "57 â Moselle",
    },
    "Eden Sausheim": {
        "nom": "Eden Sausheim", "parseur": "eden",
        "url": "https://www.eden-sausheim.com/",
        "lieu": "Ed&n Sausheim", "ville": "Sausheim, France", "dept": "68 â Haut-Rhin",
    },
    "Tanzmatten": {
        "nom": "Tanzmatten", "parseur": "tanzmatten",
        "url": "https://tanzmatten-billetterie.mapado.com/",
        "lieu": "Les Tanzmatten", "ville": "SÃ©lestat, France", "dept": "67 â Bas-Rhin",
    },
    "MolodoÃ¯": {
        "nom": "MolodoÃ¯", "parseur": "molodoi",
        "url": "https://www.molodoi.net/events/programmation.html",
        "lieu": "Le MolodoÃ¯", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
        # catÃ©gories affichÃ©es par le site Ã  retenir (correspondance souple :
        # 'Festi' compte comme 'Festival', 'Concerts' comme 'Concert') :
        "categories": ["Concert", "Festival", "DJ", "Sound System"],
    },
    "Espace Django": {
        "nom": "Espace Django", "parseur": "django",
        "url": "https://www.espacedjango.eu/programmation/",
        "lieu": "Espace Django", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "Noumatrouff": {
        "nom": "Noumatrouff", "parseur": "noumatrouff",
        # agenda en JavaScript : on passe par le sitemap des pages Ã©vÃ©nement
        "url": "https://noumatrouff.soticket.net/sitemap.xml",
        "lieu": "Le Noumatrouff", "ville": "Mulhouse, France", "dept": "68 â Haut-Rhin",
    },
    "Dominicains": {
        "nom": "Dominicains", "parseur": "dominicains",
        "url": "https://www.les-dominicains.com/les-spectacles",
        "lieu": "Les Dominicains", "ville": "Guebwiller, France", "dept": "68 â Haut-Rhin",
    },
    "ZÃ©nith Strasbourg": {
        "nom": "ZÃ©nith Strasbourg", "parseur": "zenith",
        "url": "https://www.zenith-strasbourg.fr/evenements/",
        "lieu": "ZÃ©nith de Strasbourg Europe", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
        "types": ["Concert", "Concert - Rap / Urbain", "CinÃ©-concert", "ÃvÃ©nement", "Festival", "Spectacle musical"],
    },
    "ZÃ©nith Nancy": {
        "nom": "ZÃ©nith Nancy", "parseur": "zenith",
        "url": "https://www.zenith-de-nancy.com/evenements/",
        "lieu": "ZÃ©nith de Nancy", "ville": "MaxÃ©ville, France", "dept": "54 â Meurthe-et-Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "CinÃ©-concert", "ÃvÃ©nement", "Festival", "Spectacle musical"],
        # Festival hÃ©bergÃ© par la salle mais absent de son agenda (son site
        # n'y expose que des PASS, produits de billetterie) : line-up et
        # tarifs lus sur le site du festival, UNE ligne unique rattachÃ©e Ã 
        # cette source. GÃ©nÃ©ralisable : une entrÃ©e par festival.
        "festivals": [{"titre": "Heavy Week-End 2027",
                       "url": "https://www.heavyweekend.live/line-up",
                       "billetterie": "https://www.heavyweekend.live/",
                       # Fiche ZÃ©nith du festival : description ('Ã propos'),
                       # et lien Ã©vÃ©nement de la ligne.
                       "fiche": "https://www.zenith-de-nancy.com/evenement/heavy-week-end/"}],
    },
    "Galaxie AmnÃ©ville": {
        "nom": "Galaxie AmnÃ©ville", "parseur": "zenith",
        "url": "https://www.le-galaxie.com/evenements/?type%5B%5D=concert",
        "lieu": "Le Galaxie", "ville": "AmnÃ©ville, France", "dept": "57 â Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "CinÃ©-concert", "ÃvÃ©nement", "Festival", "Spectacle musical"],
    },
    "ArÃ¨nes de Metz": {
        "nom": "ArÃ¨nes de Metz", "parseur": "zenith",
        "url": "https://www.arenes-de-metz.com/evenements/?type%5B%5D=concert&type%5B%5D=evenement",
        "lieu": "Les ArÃ¨nes de Metz", "ville": "Metz, France", "dept": "57 â Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "CinÃ©-concert", "ÃvÃ©nement", "Festival", "Spectacle musical"],
    },
    # Sites avec une API JSON dÃ©diÃ©e (pas de HTML Ã  dÃ©coder) :
    "Point d'Eau": {
        "nom": "Point d'Eau", "parseur": "pointdeau",
        # API du plugin The Events Calendar (WordPress) : dates ISO fiables,
        # catÃ©gories ('Musique'), affiche et billetterie incluses.
        "url": "https://lepointdeau.com/la-saison-2026-2027/",
        "api": "https://lepointdeau.com/wp-json/tribe/events/v1/events",
        "lieu": "Le Point d'Eau", "ville": "Ostwald, France", "dept": "67 â Bas-Rhin",
    },
    "Zone51": {
        "nom": "Zone51", "parseur": "zone51",
        # Agenda en JavaScript : liste via l'API REST (type 'evenement'),
        # date exacte lue sur la page de chaque Ã©vÃ©nement.
        "url": "https://www.zone51.net/agenda/",
        "api": "https://www.zone51.net/wp-json/wp/v2/evenement",
        # Association, pas une salle : lieu lu sur chaque page d'Ã©vÃ©nement
        # (ex. 'Le CamÃ©lÃ©on' Ã  SÃ©lestat), vide si inconnu.
        "lieu": "", "ville": "SÃ©lestat, France", "dept": "67 â Bas-Rhin",
    },
    "MarchÃ© Off": {
        "nom": "MarchÃ© Off", "parseur": "marche_off",
        # L'URL 'agenda-complet-2026' change chaque annÃ©e, pas l'API posts
        # (catÃ©gorie 'Concerts', date dans le titre '23/12 â ...').
        "url": "https://www.marcheoffstrasbourg.fr/agenda-complet-2026/",
        "api": "https://www.marcheoffstrasbourg.fr/wp-json/wp/v2/posts",
        "categorie_wp": 222,
        # Petites annonces locales : le site garde les Ã©ditions passÃ©es en ligne
        # ('23/12' sans annÃ©e) ; au-delÃ  de 4 mois, c'est une ancienne Ã©dition.
        "horizon_max_jours": 120,
        "lieu": "MarchÃ© Off", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    # Sites HTML classiques :
    "Salle Europe Colmar": {
        "nom": "Salle Europe Colmar", "parseur": "colmar",
        "url": "https://theatre.colmar.fr/programmation",
        # NB : les filtres par catÃ©gorie (field_categories_target_id) ne
        # renvoient plus rien depuis la refonte du site : on scrape la page
        # gÃ©nÃ©rale (tous les spectacles Ã  venir, tous styles confondus).
        "lieu": "Salle Europe Colmar", "ville": "Colmar, France", "dept": "68 â Haut-Rhin",
    },
    "Illiade": {
        "nom": "Illiade", "parseur": "illiade",
        "url": "https://illiade.com/spectacles/categories/musique/",
        "lieu": "L'Illiade", "ville": "Illkirch-Graffenstaden, France", "dept": "67 â Bas-Rhin",
    },
    "Z7 Pratteln": {
        "nom": "Z7 Pratteln", "parseur": "z7",
        # Calendrier en bas de la page d'accueil (ancre #event-calendar).
        "url": "https://z-7.ch/fr/",
        "lieu": "Z7 Konzertfabrik", "ville": "Pratteln, Suisse", "dept": "Suisse",
    },
    "PMC Strasbourg": {
        "nom": "PMC Strasbourg", "parseur": "pmc",
        "url": "https://www.strasbourg-events.com/fr/spectacles-concerts",
        "lieu": "PMC", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "La Grenze": {
        "nom": "La Grenze", "parseur": "grenze",
        # Tout est sur la page d'accueil (pas de page dÃ©tail, le filtre
        # 'Concerts' ne change pas l'URL) : on filtre cÃ´tÃ© parseur.
        "url": "https://www.lagrenze.eu/",
        "lieu": "La Grenze", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "Choucrouterie": {
        "nom": "Choucrouterie", "parseur": "chouc",
        # URL de saison : Ã METTRE Ã JOUR CHAQUE ANNÃE ('saison-2026-2027').
        "url": "https://www.theatredelachouc.com/saison-2026-2027/",
        "lieu": "ThÃ©Ã¢tre de la Choucrouterie", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "Autre Canal": {
        "nom": "L'Autre Canal", "parseur": "autrecanal",
        "url": "https://lautrecanalnancy.fr/agenda",
        "lieu": "L'Autre Canal", "ville": "Nancy, France", "dept": "54 â Meurthe-et-Moselle",
    },
    "Le Gueulard Plus": {
        "nom": "Le Gueulard Plus", "parseur": "gueulard",
        "url": "https://legueulardplus.fr/agenda?category=87&intensite=All",
        "lieu": "Le Gueulard Plus", "ville": "Nilvange, France", "dept": "57 â Moselle",
    },
    "See You Soon": {
        "nom": "See You Soon", "parseur": "seeyousoon",
        "url": "https://seeyousoon.info/billetterie/",
        "api": "https://seeyousoon.info/wp-json/wp/v2/mec-events",
        # Salle de sÃ©ance variable (ZÃ©nith Strasbourg, etc.) : dÃ©duite du slug
        # REST 'artiste-14-avril-2027-salle-ville', puis filtrÃ©e sur les
        # grandes salles (SALLES_SEE_YOU_SOON). DÃ©faut si salle inconnue :
        "lieu": "Strasbourg", "ville": "Strasbourg, France", "dept": "67 â Bas-Rhin",
    },
    "Label LN": {
        "nom": "Label LN", "parseur": "labelln",
        "url": "https://www.label-ln.fr/concert.html",
        # TournÃ©e multi-villes : lieu/ville dÃ©duits de chaque Ã©tape par le
        # parseur ; ces valeurs servent de dÃ©faut.
        "lieu": "Label LN", "ville": "Grand Est, France", "dept": "â",
        "villes_gardees": ["strasbourg", "sausheim", "colmar", "mutzig",
                           "ludres", "nancy", "metz", "amnÃ©ville", "thionville"],
    },
    # Ã reprendre plus tard : "Shotgun" (shotgun.live : SPA derriÃ¨re un mur de
    # cookies RGPD, mÃªme rendu navigateur ne sort que la politique de
    # cookies), "PÃ©niche MÃ©canique" (pas d'infos exploitables), "Nancy Jazz
    # Pulsations" et "Schiltigheim"
    # (https://www.ville-schiltigheim.fr/agenda/?categorie=culture : agenda
    # 100 % JS, timeout mÃªme avec rendu, Ã  coder via l'API de l'onglet RÃ©seau).
}

# Alias de salles -> (lieu, ville, dÃ©partement) canoniques. UtilisÃ© quand une
# source liste plusieurs salles (Headbang) ou parle d'une autre salle
# (report du Grillen "au Nouma"). L'ordre compte : les alias les plus
# spÃ©cifiques d'abord.
LIEUX_CANONIQUES = {
    "zenith strasbourg": ("ZÃ©nith de Strasbourg Europe", "Strasbourg, France", "67 â Bas-Rhin"),
    "zenith de nancy": ("ZÃ©nith de Nancy", "MaxÃ©ville, France", "54 â Meurthe-et-Moselle"),
    "zenith nancy": ("ZÃ©nith de Nancy", "MaxÃ©ville, France", "54 â Meurthe-et-Moselle"),
    "galaxie": ("Le Galaxie AmnÃ©ville", "AmnÃ©ville, France", "57 â Moselle"),
    "amneville": ("Le Galaxie AmnÃ©ville", "AmnÃ©ville, France", "57 â Moselle"),
    "arenes": ("Les ArÃ¨nes de Metz", "Metz, France", "57 â Moselle"),
    "grillen": ("Le Grillen", "Colmar, France", "68 â Haut-Rhin"),
    "laiterie": ("La Laiterie Strasbourg", "Strasbourg, France", "67 â Bas-Rhin"),
    "molodoi": ("Le MolodoÃ¯", "Strasbourg, France", "67 â Bas-Rhin"),
    "noumatrouff": ("Le Noumatrouff", "Mulhouse, France", "68 â Haut-Rhin"),
    "nouma": ("Le Noumatrouff", "Mulhouse, France", "68 â Haut-Rhin"),
    "dominicains": ("Les Dominicains", "Guebwiller, France", "68 â Haut-Rhin"),
    "maison bleue": ("La Maison Bleue", "Strasbourg, France", "67 â Bas-Rhin"),
    "tanzmatten": ("Les Tanzmatten", "SÃ©lestat, France", "67 â Bas-Rhin"),
    "django": ("Espace Django", "Strasbourg, France", "67 â Bas-Rhin"),
    "halle verriere": ("La Halle VerriÃ¨re", "Meisenthal, France", "57 â Moselle"),
    "point d'eau": ("Le Point d'Eau", "Ostwald, France", "67 â Bas-Rhin"),
    # Pas d'alias 'zone51' : Zone51 est l'association, pas une salle.
    "salle europe": ("Salle Europe Colmar", "Colmar, France", "68 â Haut-Rhin"),
    "salle de spectacles europe": ("Salle Europe Colmar", "Colmar, France", "68 â Haut-Rhin"),
    "theatre municipal de colmar": ("ThÃ©Ã¢tre Municipal de Colmar", "Colmar, France", "68 â Haut-Rhin"),
    "theatre municipal": ("ThÃ©Ã¢tre Municipal de Colmar", "Colmar, France", "68 â Haut-Rhin"),
    "theatre colmar": ("Salle Europe Colmar", "Colmar, France", "68 â Haut-Rhin"),
    "illiade": ("L'Illiade", "Illkirch-Graffenstaden, France", "67 â Bas-Rhin"),
    "marche off": ("MarchÃ© Off", "Strasbourg, France", "67 â Bas-Rhin"),
    "z7": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "z-7": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "pratteln": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "pmc": ("PMC", "Strasbourg, France", "67 â Bas-Rhin"),
    "palais des congres": ("PMC", "Strasbourg, France", "67 â Bas-Rhin"),
    "parc expo": ("Parc des Expositions", "Strasbourg, France", "67 â Bas-Rhin"),
    "cameleon": ("Le CamÃ©lÃ©on", "SÃ©lestat, France", "67 â Bas-Rhin"),
    "grenze": ("La Grenze", "Strasbourg, France", "67 â Bas-Rhin"),
    "choucrouterie": ("ThÃ©Ã¢tre de la Choucrouterie", "Strasbourg, France", "67 â Bas-Rhin"),
    "dolfus": ("Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    "eden": ("Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    "peniche mecanique": ("La PÃ©niche MÃ©canique", "Strasbourg, France", "67 â Bas-Rhin"),
    "nancy jazz pulsations": ("Nancy Jazz Pulsations", "Nancy, France", "54 â Meurthe-et-Moselle"),
    # Variantes vues chez les producteurs (See You Soon, Label LN) : tout le
    # monde doit retomber sur le MÃME nom canonique, sinon doublons de lignes.
    "zenith europe": ("ZÃ©nith de Strasbourg Europe", "Strasbourg, France", "67 â Bas-Rhin"),
    "zenith de strasbourg": ("ZÃ©nith de Strasbourg Europe", "Strasbourg, France", "67 â Bas-Rhin"),
    "zenith grand nancy": ("ZÃ©nith de Nancy", "MaxÃ©ville, France", "54 â Meurthe-et-Moselle"),
    "autre canal": ("L'Autre Canal", "Nancy, France", "54 â Meurthe-et-Moselle"),
    "poirel": ("Salle Poirel", "Nancy, France", "54 â Meurthe-et-Moselle"),
    "dome": ("Le DÃ´me", "Mutzig, France", "67 â Bas-Rhin"),
    "grun": ("Espace GrÃ¼n", "Cernay, France", "68 â Haut-Rhin"),
    "edn": ("Ed&n Sausheim", "Sausheim, France", "68 â Haut-Rhin"),
    "sinne": ("ThÃ©Ã¢tre de la Sinne", "Mulhouse, France", "68 â Haut-Rhin"),
    "salamandre": ("La Salamandre", "Strasbourg, France", "67 â Bas-Rhin"),
    # 'pierre mess' couvre 'Messmer' ET la faute 'Messner' (Saint-Avold).
    "pierre mess": ("Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 â Moselle"),
}
