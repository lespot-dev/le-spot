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
# Les catégories sont scorées par nombre de mots-clés trouvés (un mot-clé peut
# être une expression comme "musique du monde").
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

# Mots qui comptent pour plusieurs catégories : "hip hop" -> Flow, "rock" seul -> Echo.
# ("dark" volontairement absent : "Dark Music" peut être Revolt ou Neon -> choix manuel.)
PSEUDO_MOTS = {"hip": "Flow", "hop": "Flow", "rnb": "Flow", "rock": "Echo", "groove": "Vibes", "world": "Vibes"}

# Styles composés écrits par les sites ('#Métalcore' à la Laiterie, genres
# PMC, Z7...) : chaque style reconnu dans les genres INJECTE ses mots-clés
# avant le scoring de detecter_categorie (clé = style tel qu'affiché, valeur
# = mots-clés déjà connus de MOTS_CLES_CATEGORIE). Un style manquant se
# règle ICI (une ligne), pas dans MOTS_CLES_CATEGORIE. Exemple : sans la
# 1re ligne, 'Métalcore' (I Prevail) ne donnait aucune catégorie.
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

# Soirées multi-artistes à typer "Festival" alors qu'aucun mot "festival"
# n'apparaît dans leur titre (le début du titre est retiré avant la
# séparation des artistes, ex. 'XPRESSION DUB #4 BRAIN DAMAGE...' ->
# artistes = 'BRAIN DAMAGE X SIR JEAN + ...').
FESTIVALS_TITRES = ("xpression dub", "x-mas party")

# Sources de scraping : lieu/ville/département fixés par source (mêmes libellés
# canoniques que Google Agenda), plus fiables que le parsing.
# "parseur" choisit la fonction de scraping (sources.py) ;
# "types" filtre les familles d'événements (réseau Zénith...) ;
# "categories" / "genres_exclus" filtre les catégories affichées par le site.
SOURCES = {
    "Laiterie": {
        "nom": "Laiterie", "parseur": "laiterie",
        "url": "https://www.artefact.org/la-laiterie/programmation/",
        "lieu": "La Laiterie Strasbourg", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Grillen": {
        "nom": "Grillen", "parseur": "grillen",
        "url": "https://grillen.colmar.fr/agenda",
        # Le listing n'affiche qu'une fenêtre de cartes ; le bouton 'Voir
        # plus' charge la suite en Ajax sans changer d'URL. Sans lui, la
        # liste s'arrêtait au 5 février (The Ocean du 17 février absent
        # de la source 'Le Grillen').
        "cliques": "voir plus|load more",
        "lieu": "Le Grillen", "ville": "Colmar, France", "dept": "68 – Haut-Rhin",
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
        "lieu": "La Maison Bleue", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
        # genres à ignorer (pas des concerts) :
        "genres_exclus": ["Karaoké", "Spectacle", "Cabaret"],
    },
    "Halle Verrière": {
        "nom": "Halle Verrière", "parseur": "halle_verriere",
        "url": "https://halle-verriere.fr/programmation/?type=musique+musique-art",
        "lieu": "La Halle Verrière", "ville": "Meisenthal, France", "dept": "57 – Moselle",
    },
    "Eden Sausheim": {
        "nom": "Eden Sausheim", "parseur": "eden",
        "url": "https://www.eden-sausheim.com/",
        "lieu": "Ed&n Sausheim", "ville": "Sausheim, France", "dept": "68 – Haut-Rhin",
    },
    "Tanzmatten": {
        "nom": "Tanzmatten", "parseur": "tanzmatten",
        "url": "https://tanzmatten-billetterie.mapado.com/",
        "lieu": "Les Tanzmatten", "ville": "Sélestat, France", "dept": "67 – Bas-Rhin",
    },
    "Molodoï": {
        "nom": "Molodoï", "parseur": "molodoi",
        "url": "https://www.molodoi.net/events/programmation.html",
        "lieu": "Le Molodoï", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
        # catégories affichées par le site à retenir (correspondance souple :
        # 'Festi' compte comme 'Festival', 'Concerts' comme 'Concert') :
        "categories": ["Concert", "Festival", "DJ", "Sound System"],
    },
    "Espace Django": {
        "nom": "Espace Django", "parseur": "django",
        "url": "https://www.espacedjango.eu/programmation/",
        "lieu": "Espace Django", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Noumatrouff": {
        "nom": "Noumatrouff", "parseur": "noumatrouff",
        # agenda en JavaScript : on passe par le sitemap des pages événement
        "url": "https://noumatrouff.soticket.net/sitemap.xml",
        "lieu": "Le Noumatrouff", "ville": "Mulhouse, France", "dept": "68 – Haut-Rhin",
    },
    "Dominicains": {
        "nom": "Dominicains", "parseur": "dominicains",
        "url": "https://www.les-dominicains.com/les-spectacles",
        "lieu": "Les Dominicains", "ville": "Guebwiller, France", "dept": "68 – Haut-Rhin",
    },
    "Zénith Strasbourg": {
        "nom": "Zénith Strasbourg", "parseur": "zenith",
        "url": "https://www.zenith-strasbourg.fr/evenements/",
        "lieu": "Zénith de Strasbourg Europe", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
        "types": ["Concert", "Concert - Rap / Urbain", "Ciné-concert", "Événement", "Festival", "Spectacle musical"],
        # Réseau Zénith : le statut ne se lit QUE sur le badge/bouton dédié.
        # Le texte des fiches dit 'Complet' ou 'sold out' pour des places
        # qui existent encore (Mosimann ici, Dorothé au Galaxie) : sans ce
        # drapeau, enrichir collait un faux 'Complet' lu dans la description.
        "statut_badge": True,
    },
    "Zénith Nancy": {
        "nom": "Zénith Nancy", "parseur": "zenith",
        "url": "https://www.zenith-de-nancy.com/evenements/",
        "lieu": "Zénith de Nancy", "ville": "Maxéville, France", "dept": "54 – Meurthe-et-Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "Ciné-concert", "Événement", "Festival", "Spectacle musical"],
        # Réseau Zénith : statut lu uniquement sur le badge (voir ci-dessus).
        "statut_badge": True,
        # Festival hébergé par la salle mais absent de son agenda (son site
        # n'y expose que des PASS, produits de billetterie) : line-up et
        # tarifs lus sur le site du festival, UNE LIGNE PAR JOURNÉE
        # rattachée à cette source (les groupes de chaque jour doivent
        # ressortir, pas être noyés dans une seule ligne). Généralisable :
        # une entrée par festival.
        "festivals": [{"titre": "Heavy Week-End 2027",
                       "url": "https://www.heavyweekend.live/line-up",
                       "billetterie": "https://www.heavyweekend.live/",
                       # Fiche Zénith du festival : description ('À propos'),
                       # et lien événement de la ligne.
                       "fiche": "https://www.zenith-de-nancy.com/evenement/heavy-week-end/"}],
    },
    "Galaxie Amnéville": {
        "nom": "Galaxie Amnéville", "parseur": "zenith",
        "url": "https://www.le-galaxie.com/evenements/?type%5B%5D=concert",
        "lieu": "Le Galaxie", "ville": "Amnéville, France", "dept": "57 – Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "Ciné-concert", "Événement", "Festival", "Spectacle musical"],
        # Réseau Zénith : statut lu uniquement sur le badge (voir ci-dessus).
        "statut_badge": True,
    },
    "Arènes de Metz": {
        "nom": "Arènes de Metz", "parseur": "zenith",
        "url": "https://www.arenes-de-metz.com/evenements/?type%5B%5D=concert&type%5B%5D=evenement",
        "lieu": "Les Arènes de Metz", "ville": "Metz, France", "dept": "57 – Moselle",
        "types": ["Concert", "Concert - Rap / Urbain", "Ciné-concert", "Événement", "Festival", "Spectacle musical"],
        # Réseau Zénith : statut lu uniquement sur le badge (voir ci-dessus).
        "statut_badge": True,
    },
    # Sites avec une API JSON dédiée (pas de HTML à décoder) :
    "Point d'Eau": {
        "nom": "Point d'Eau", "parseur": "pointdeau",
        # API du plugin The Events Calendar (WordPress) : dates ISO fiables,
        # catégories ('Musique'), affiche et billetterie incluses.
        "url": "https://lepointdeau.com/la-saison-2026-2027/",
        "api": "https://lepointdeau.com/wp-json/tribe/events/v1/events",
        "lieu": "Le Point d'Eau", "ville": "Ostwald, France", "dept": "67 – Bas-Rhin",
    },
    "Zone51": {
        "nom": "Zone51", "parseur": "zone51",
        # Agenda en JavaScript : liste via l'API REST (type 'evenement'),
        # date exacte lue sur la page de chaque événement.
        "url": "https://www.zone51.net/agenda/",
        "api": "https://www.zone51.net/wp-json/wp/v2/evenement",
        # Association, pas une salle : lieu lu sur chaque page d'événement
        # (ex. 'Le Caméléon' à Sélestat), vide si inconnu.
        "lieu": "", "ville": "Sélestat, France", "dept": "67 – Bas-Rhin",
    },
    "Marché Off": {
        "nom": "Marché Off", "parseur": "marche_off",
        # L'URL 'agenda-complet-2026' change chaque année, pas l'API posts
        # (catégorie 'Concerts', date dans le titre '23/12 – ...').
        "url": "https://www.marcheoffstrasbourg.fr/agenda-complet-2026/",
        "api": "https://www.marcheoffstrasbourg.fr/wp-json/wp/v2/posts",
        "categorie_wp": 222,
        # Petites annonces locales : le site garde les éditions passées en ligne
        # ('23/12' sans année) ; au-delà de 4 mois, c'est une ancienne édition.
        "horizon_max_jours": 120,
        "lieu": "Marché Off", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    # Sites HTML classiques :
    "Salle Europe Colmar": {
        "nom": "Salle Europe Colmar", "parseur": "colmar",
        "url": "https://theatre.colmar.fr/programmation",
        # NB : les filtres par catégorie (field_categories_target_id) ne
        # renvoient plus rien depuis la refonte du site : on scrape la page
        # générale (tous les spectacles à venir, tous styles confondus).
        "lieu": "Salle Europe Colmar", "ville": "Colmar, France", "dept": "68 – Haut-Rhin",
    },
    "Illiade": {
        "nom": "Illiade", "parseur": "illiade",
        "url": "https://illiade.com/spectacles/categories/musique/",
        "lieu": "L'Illiade", "ville": "Illkirch-Graffenstaden, France", "dept": "67 – Bas-Rhin",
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
        "lieu": "PMC", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "La Grenze": {
        "nom": "La Grenze", "parseur": "grenze",
        # Tout est sur la page d'accueil (pas de page détail, le filtre
        # 'Concerts' ne change pas l'URL) : on filtre côté parseur.
        "url": "https://www.lagrenze.eu/",
        "lieu": "La Grenze", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Choucrouterie": {
        "nom": "Choucrouterie", "parseur": "chouc",
        # URL de saison : À METTRE À JOUR CHAQUE ANNÉE ('saison-2026-2027').
        "url": "https://www.theatredelachouc.com/saison-2026-2027/",
        "lieu": "Théâtre de la Choucrouterie", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Autre Canal": {
        "nom": "L'Autre Canal", "parseur": "autrecanal",
        "url": "https://lautrecanalnancy.fr/agenda",
        "lieu": "L'Autre Canal", "ville": "Nancy, France", "dept": "54 – Meurthe-et-Moselle",
    },
    "Le Gueulard Plus": {
        "nom": "Le Gueulard Plus", "parseur": "gueulard",
        "url": "https://legueulardplus.fr/agenda?category=87&intensite=All",
        "lieu": "Le Gueulard Plus", "ville": "Nilvange, France", "dept": "57 – Moselle",
    },
    "See You Soon": {
        "nom": "See You Soon", "parseur": "seeyousoon",
        "url": "https://seeyousoon.info/billetterie/",
        "api": "https://seeyousoon.info/wp-json/wp/v2/mec-events",
        # Salle de séance variable (Zénith Strasbourg, etc.) : déduite du slug
        # REST 'artiste-14-avril-2027-salle-ville', puis filtrée sur les
        # grandes salles (SALLES_SEE_YOU_SOON). Défaut si salle inconnue :
        "lieu": "Strasbourg", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Label LN": {
        "nom": "Label LN", "parseur": "labelln",
        "url": "https://www.label-ln.fr/concert.html",
        # Tournée multi-villes : lieu/ville déduits de chaque étape par le
        # parseur ; ces valeurs servent de défaut.
        "lieu": "Label LN", "ville": "Grand Est, France", "dept": "–",
        "villes_gardees": ["strasbourg", "sausheim", "colmar", "mutzig",
                           "ludres", "nancy", "metz", "amnéville", "thionville"],
    },
    # Strasbourg : associations / institutions multi-lieux.
    "Jazzdor": {
        "nom": "Jazzdor", "parseur": "jazzdor",
        "url": "https://jazzdor.com/fr/jazzdor-la-saison",
        # Association jazz : le lieu CHANGE à chaque carte (BNU, Fossé des
        # Treize, Cheval Blanc, Cité de la musique...), il est lu sur la
        # carte (span de type 'term-'), pas fixé ici.
        "lieu": "", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "BNU": {
        "nom": "BNU", "parseur": "bnu",
        "url": "https://billetterie.bnu.fr/agenda?id_categ=5",
        # Billetterie de la Bibliothèque nationale et universitaire
        # (Université de Strasbourg, plateforme Sonic) : rendu 100 % côté
        # navigateur (aucun événement dans le HTML), le parseur lit donc
        # directement l'API JSON /api/v2/shows?ids_category=5 (le 5 est
        # repris de l'URL ?id_categ=5). L'API exige les en-têtes navigateur
        # (X-Cache-Control-Key, Sonic-Tickets-App-Home) : la clé statique
        # 'cle_cache' est à re-extraire d'un nouveau HAR (F12 -> Réseau ->
        # requête /api/v2/shows) si elle change (401 au run du 14/12/2026
        # avec l'ancienne clé du 13/12).
        "cle_cache": ("a2f64126abbab14e7d0c26122e46bda1bcaabd66"
                      "fbb2972b7c092eece17ae150"),
        "lieu": "BNU", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Unistra": {
        "nom": "Unistra", "parseur": "unistra",
        "url": "https://www.unistra.fr/fr/agenda?types%5B%5D=184&listing_display=card",
        # Agenda de l'Université de Strasbourg (Drupal, filtre 'Concert') :
        # le lieu est sur la FICHE ('Eglise Saint-Pierre le vieux - Espace
        # Nootoos'...), pas sur la carte.
        "lieu": "", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Eurométropole": {
        "nom": "Agenda concerts Eurométropole", "parseur": "strasbourg",
        # API OFFICIELLE strasbourg.eu (documentation :
        # https://strasbourgeurometropole.github.io/slate/) : get-events
        # renvoie le JSON complet de l'agenda (titres, descriptions,
        # périodes/horaires, lieux, prix, images), plus de 17 pages HTML à
        # parser. Authentification Basic : compte utilisateur gratuit
        # strasbourg.eu (identifiants ci-dessous). Les identifiants sont
        # encodés en base64 par le parseur ; le mot de passe est à changer
        # s'il a été partagé ailleurs. Repli automatique sur l'ancien
        # parseur HTML si l'API échoue (refus d'autorisation, panne).
        "api_utilisateur": "lespot.musique@gmail.com",
        "api_mot_de_passe": "F$9WJf$+&tn-Q6c",
        # URL conservée pour le repli HTML et test_source.
        "url": "https://culture.strasbourg.eu/agenda/concerts/",
        # Agenda culturel de la ville et de l'Eurométropole de Strasbourg :
        # beaucoup de doublons avec les autres sources,
        # c'est voulu (le pipeline les fusionne).
        # Le lieu est lu dans le champ place de l'API ('Église Saint
        # Aloyse', ville 'Strasbourg'),
        "lieu": "", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Péniche Mécanique": {
        "nom": "La Péniche Mécanique", "parseur": "peniche",
        "url": "https://penichemecanique.com/evenements/",
        # Réactivée : la page /evenements/ est désormais exploitable en
        # direct (server-rendered). Seuls les types musicaux (DJ, Live)
        # sont gardés.
        "lieu": "La Péniche Mécanique", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Phare Citadelle": {
        "nom": "Phare Citadelle", "parseur": "phare",
        "url": "https://phare-citadelle.eu/?page_id=29",
        # Tiers-lieu (WordPress + plugin type The Events Calendar) :
        # aucun événement aujourd'hui, on enregistre la source pour
        # attraper la remontée dès qu'il y en aura une.
        "lieu": "Phare Citadelle", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Maillon": {
        "nom": "Maillon – Théâtre de l'Europe", "parseur": "maillon",
        "url": "https://maillon.eu/saison?cat=7",
        # Le paramètre cat=7 est ignoré par le site : on filtre côté
        # parseur sur les cartes à motif musical (concert, dj set,
        # musique, électro, jazz...). Peu de concerts finissent au
        # Spot, mais on garde l'œil.
        "lieu": "Maillon – Théâtre de l'Europe", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Musée Würth": {
        "nom": "Musée Würth France Erstein", "parseur": "wurth",
        "url": "https://www.musee-wurth.fr/activites-evenements/evenements/",
        # Site WordPress bloquant l'accès automatisé direct : on passe par
        # le rendu navigateur/relais. Les concerts portent la précision
        # 'Auditorium' : on ne garde que les cartes 'concert'/'Auditorium'.
        "lieu": "Auditorium du Musée Würth", "ville": "Erstein, France", "dept": "67 – Bas-Rhin",
    },
    "Kalt": {
        "nom": "Le Kalt", "parseur": "kalt",
        "url": "https://www.k-alt.com/events",
        # Club électro/techno strasbourgeois (Wix) : dates 'JJ.MM', pas
        # d'heure (ouverture 23h-7h), titres = artistes par étage
        # ('1st floor' + '2nd floor'). Cartes dupliquées (carrousel) :
        # déduplication par (date, titre).
        "lieu": "Le Kalt", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Les Savons d'Hélène": {
        "nom": "Les Savons d'Hélène", "parseur": "savons",
        "url": "https://www.lessavonsdhelene.fr/",
        # Bar à concerts (Wix) : les concerts ne sont pas annoncés sur le
        # site. Source minimale enregistrée, parseur retourne [] pour
        # l'instant.
        "lieu": "Les Savons d'Hélène", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Miro Festival": {
        "nom": "Miro Festival", "parseur": "miro",
        "url": "https://www.mirofestival.com/",
        # Festival d'Ostwald (Wix), dernière édition prévue en juin 2027 :
        # pas encore de programmation ('Plus d'infos arrivent
        # prochainement'). Parseur stub : lira la section programmation
        # dès qu'elle existera.
        "lieu": "Miro Festival", "ville": "Ostwald, France", "dept": "67 – Bas-Rhin",
    },
    "Shotgun": {
        "nom": "Shotgun", "parseur": "shotgun",
        "url": "https://shotgun.live/fr/cities/strasbourg",
        # Plateforme de billetterie (Next.js) : PAS d'API JSON exploitable,
        # mais la liste des événements est déjà dans le HTML du GET direct
        # (flux « RSC flight » embarqué, révélé par les HAR du 14/12/2026).
        # Cartes : slug, titre, salle, date ISO UTC, prix, sous-genres.
        # Pagination ?page=N (le parseur s'arrête à la première page sans
        # événement nouveau). Salles variées (Le Rafiot, Studio Saglio...)
        # : lieu lu carte par carte, ville par défaut Strasbourg. Pages à
        # couvrir au maximum : max_pages (garde-fou anti-boucle infinie).
        "max_pages": 8,
        "lieu": "", "ville": "Strasbourg, France", "dept": "67 – Bas-Rhin",
    },
    "Schiltigheim": {
        "nom": "Billetterie Schiltigheim", "parseur": "schiltigheim",
        "url": "https://billetterie.ville-schiltigheim.fr",
        # API JSON officielle de la billetterie municipale (révélée par le
        # HAR du 14/12) : /api/v2/shows?ids_category=31 (= Musique),
        # pagination offset/limit. Chaque show donne edito.title (artiste),
        # sessions[] avec start_date (timestamp unix), location, picture,
        # categories (sous-genres), infos_status ('Bientôt complet').
        # Le lien public se déduit du slug : /agenda/{slug}.
        # Clé statique exigée par l'API (en-tête X-Cache-Control-Key,
        # relevée dans le HAR du 14/12/2026) : à re-extraire d'un nouveau
        # HAR (F12 -> Réseau -> requête /api/v2/shows) si le site est
        # redéployé et que l'API répond 401.
        "cle_cache": ("f52fcd8b95121c209b72f803c552d42a7e0da64a"
                      "7282d20bf8e7dfc266b6f1f9"),
        "lieu": "", "ville": "Schiltigheim, France", "dept": "67 – Bas-Rhin",
    },
}

# Alias de salles -> (lieu, ville, département) canoniques. Utilisé quand une
# source liste plusieurs salles (Headbang) ou parle d'une autre salle
# (report du Grillen "au Nouma"). L'ordre compte : les alias les plus
# spécifiques d'abord.
LIEUX_CANONIQUES = {
    "zenith strasbourg": ("Zénith de Strasbourg Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    "zenith de nancy": ("Zénith de Nancy", "Maxéville, France", "54 – Meurthe-et-Moselle"),
    "zenith nancy": ("Zénith de Nancy", "Maxéville, France", "54 – Meurthe-et-Moselle"),
    "galaxie": ("Le Galaxie Amnéville", "Amnéville, France", "57 – Moselle"),
    "amneville": ("Le Galaxie Amnéville", "Amnéville, France", "57 – Moselle"),
    "arenes": ("Les Arènes de Metz", "Metz, France", "57 – Moselle"),
    "grillen": ("Le Grillen", "Colmar, France", "68 – Haut-Rhin"),
    "laiterie": ("La Laiterie Strasbourg", "Strasbourg, France", "67 – Bas-Rhin"),
    "molodoi": ("Le Molodoï", "Strasbourg, France", "67 – Bas-Rhin"),
    "noumatrouff": ("Le Noumatrouff", "Mulhouse, France", "68 – Haut-Rhin"),
    "nouma": ("Le Noumatrouff", "Mulhouse, France", "68 – Haut-Rhin"),
    "dominicains": ("Les Dominicains", "Guebwiller, France", "68 – Haut-Rhin"),
    "maison bleue": ("La Maison Bleue", "Strasbourg, France", "67 – Bas-Rhin"),
    "tanzmatten": ("Les Tanzmatten", "Sélestat, France", "67 – Bas-Rhin"),
    "django": ("Espace Django", "Strasbourg, France", "67 – Bas-Rhin"),
    "halle verriere": ("La Halle Verrière", "Meisenthal, France", "57 – Moselle"),
    "point d'eau": ("Le Point d'Eau", "Ostwald, France", "67 – Bas-Rhin"),
    # Pas d'alias 'zone51' : Zone51 est l'association, pas une salle.
    "salle europe": ("Salle Europe Colmar", "Colmar, France", "68 – Haut-Rhin"),
    "salle de spectacles europe": ("Salle Europe Colmar", "Colmar, France", "68 – Haut-Rhin"),
    "theatre municipal de colmar": ("Théâtre Municipal de Colmar", "Colmar, France", "68 – Haut-Rhin"),
    "theatre municipal": ("Théâtre Municipal de Colmar", "Colmar, France", "68 – Haut-Rhin"),
    "theatre colmar": ("Salle Europe Colmar", "Colmar, France", "68 – Haut-Rhin"),
    "illiade": ("L'Illiade", "Illkirch-Graffenstaden, France", "67 – Bas-Rhin"),
    "marche off": ("Marché Off", "Strasbourg, France", "67 – Bas-Rhin"),
    "z7": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "z-7": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "pratteln": ("Z7 Konzertfabrik", "Pratteln, Suisse", "Suisse"),
    "pmc": ("PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    "palais des congres": ("PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    # Eurométropole écrit le nom complet ('Palais de la Musique et des
    # Congrès') : sans cet alias, ses doublons avec les autres sources du
    # PMC restent 'lieux différents' et ne fusionnent pas.
    "palais de la musique et des congres": ("PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    "palais de la musique": ("PMC", "Strasbourg, France", "67 – Bas-Rhin"),
    "parc expo": ("Parc des Expositions", "Strasbourg, France", "67 – Bas-Rhin"),
    "cameleon": ("Le Caméléon", "Sélestat, France", "67 – Bas-Rhin"),
    "grenze": ("La Grenze", "Strasbourg, France", "67 – Bas-Rhin"),
    "choucrouterie": ("Théâtre de la Choucrouterie", "Strasbourg, France", "67 – Bas-Rhin"),
    "dolfus": ("Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    "eden": ("Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    "peniche mecanique": ("La Péniche Mécanique", "Strasbourg, France", "67 – Bas-Rhin"),
    "peniche": ("La Péniche Mécanique", "Strasbourg, France", "67 – Bas-Rhin"),
    # Nouvelles sources (Eurométropole, Phare Citadelle, Maillon, Musée
    # Würth, Kalt, Savons d'Hélène, Miro Festival).
    "kalt": ("Le Kalt", "Strasbourg, France", "67 – Bas-Rhin"),
    "phare citadelle": ("Phare Citadelle", "Strasbourg, France", "67 – Bas-Rhin"),
    "phare": ("Phare Citadelle", "Strasbourg, France", "67 – Bas-Rhin"),
    "maillon": ("Maillon – Théâtre de l'Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    "theatre maillon": ("Maillon – Théâtre de l'Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    "musee wurth": ("Musée Würth France Erstein", "Erstein, France", "67 – Bas-Rhin"),
    "auditorium du musee wurth": ("Auditorium du Musée Würth", "Erstein, France", "67 – Bas-Rhin"),
    "auditorium": ("Auditorium du Musée Würth", "Erstein, France", "67 – Bas-Rhin"),
    "savons d helene": ("Les Savons d'Hélène", "Strasbourg, France", "67 – Bas-Rhin"),
    "lessavonsdhelene": ("Les Savons d'Hélène", "Strasbourg, France", "67 – Bas-Rhin"),
    "miro festival": ("Miro Festival", "Ostwald, France", "67 – Bas-Rhin"),
    "miro": ("Miro Festival", "Ostwald, France", "67 – Bas-Rhin"),
    "nancy jazz pulsations": ("Nancy Jazz Pulsations", "Nancy, France", "54 – Meurthe-et-Moselle"),
    # Variantes vues chez les producteurs (See You Soon, Label LN) : tout le
    # monde doit retomber sur le MÊME nom canonique, sinon doublons de lignes.
    "zenith europe": ("Zénith de Strasbourg Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    "zenith de strasbourg": ("Zénith de Strasbourg Europe", "Strasbourg, France", "67 – Bas-Rhin"),
    "zenith grand nancy": ("Zénith de Nancy", "Maxéville, France", "54 – Meurthe-et-Moselle"),
    "autre canal": ("L'Autre Canal", "Nancy, France", "54 – Meurthe-et-Moselle"),
    "poirel": ("Salle Poirel", "Nancy, France", "54 – Meurthe-et-Moselle"),
    "dome": ("Le Dôme", "Mutzig, France", "67 – Bas-Rhin"),
    "grun": ("Espace Grün", "Cernay, France", "68 – Haut-Rhin"),
    "edn": ("Ed&n Sausheim", "Sausheim, France", "68 – Haut-Rhin"),
    "sinne": ("Théâtre de la Sinne", "Mulhouse, France", "68 – Haut-Rhin"),
    "salamandre": ("La Salamandre", "Strasbourg, France", "67 – Bas-Rhin"),
    # 'pierre mess' couvre 'Messmer' ET la faute 'Messner' (Saint-Avold).
    "pierre mess": ("Centre Culturel Pierre Messmer", "Saint-Avold, France", "57 – Moselle"),
    # Strasbourg : salles des sources Jazzdor / BNU / Unistra.
    "bnu": ("BNU", "Strasbourg, France", "67 – Bas-Rhin"),
    "bibliotheque nationale": ("BNU", "Strasbourg, France", "67 – Bas-Rhin"),
    "fosse des treize": ("Fossé des Treize", "Strasbourg, France", "67 – Bas-Rhin"),
    "cheval blanc": ("Le Cheval Blanc", "Strasbourg, France", "67 – Bas-Rhin"),
    "cite de la musique": ("Cité de la musique et de la danse", "Strasbourg, France", "67 – Bas-Rhin"),
    "planetarium": ("Planétarium du Jardin des Sciences", "Strasbourg, France", "67 – Bas-Rhin"),
    # Unistra : 'Eglise Saint-Pierre le vieux - Espace Nootoos' -> nom canonique.
    "nootoos": ("Nootoos - Église Saint-Pierre le Vieux", "Strasbourg, France", "67 – Bas-Rhin"),
    "eglise saint pierre": ("Nootoos - Église Saint-Pierre le Vieux", "Strasbourg, France", "67 – Bas-Rhin"),
}
