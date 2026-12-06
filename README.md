# Bot de draft pour ligue de hockey simulée

Bot Discord qui gère le draft de ligues EHM / SHM. Ce projet est indépendant du site de la ligue : il ne partage aucun fichier avec lui. Un même bot peut servir plusieurs ligues : chaque serveur Discord a son propre draft, complètement séparé.

## Fonctionnement

Le bot est fait pour rester simple : les DG cliquent sur des boutons, et les admins font tout depuis un seul panneau.

- Chaque équipe a un **rôle Discord du même nom** (ex. rôle « Laval » pour l'équipe Laval). Les majuscules et les accents ne comptent pas.
- Le salon **liste** affiche les joueurs disponibles dans des messages du bot.
- Quand c'est le tour d'une équipe, le bot mentionne son rôle dans le salon **sélections**, avec un bouton vert **🏒 Faire mon choix**.
- Le DG clique sur le bouton, choisit le joueur dans le menu, puis clique sur **Confirmer**. S'il y a plus de 25 joueurs, une petite fenêtre lui demande quelques lettres du nom, puis le bot montre les joueurs trouvés.
- Le joueur disparaît de la liste et le choix est annoncé : « 🏒 **Les Bruins de Boston** sont fiers de sélectionner **David Pastrnak** (Boston · AD) au **5e rang** (ronde 1, choix 5). » L'équipe suivante est mentionnée, avec le bouton. Le bouton est retiré de l'annonce précédente : un seul bouton reste en vue.
- L'annonce reprend le nom du rôle tel quel. Un nom qui commence par « Les », « Le », « La » ou « L' » est accordé (« Le Canadien de Montréal est fier »). Un nom d'un seul mot donne « Laval est fier », et un nom de plusieurs mots sans article reçoit « Les » devant.
- Avec un délai, le temps limite s'affiche pour chaque choix. Une fois le délai écoulé, le bot mentionne le rôle admin, qui peut choisir depuis le panneau.

Les réponses du bot sont privées : les salons restent propres. Après un choix réussi, la réponse privée « ✅ repêché » s'efface toute seule après quelques secondes.

## Commandes

| Commande | Qui | Rôle |
| --- | --- | --- |
| `/admin` | Admin | Ouvre le panneau de la ligue : draft, transactions, annonces SHM |
| `/aide` | Tous | Explique en quelques lignes comment faire son choix (et le panneau de la ligue, pour les admins) |
| `/statut` | Tous | Qui est au tour, le temps limite et les prochains choix. L'équipe au tour y trouve aussi le bouton **Faire mon choix** |
| `/draft joueur` | Équipe au tour | Pour ceux qui préfèrent taper : repêcher un joueur par son nom |
| `/roue choix titre` | Tous | Tirer au sort une option, chances égales (ex. : `ott, stl`, titre `gambrell`). Une roue animée tourne une seule fois et s'arrête sur le gagnant (tiré et noté au journal avant l'animation). Résultat public |
| `/joueur nom` | Tous | La **fiche d'un joueur** de la ligue en image, aux couleurs de son équipe : position, âge, contrat et toutes ses cotes de la page **Effectifs** de SHM (en texte si l'image ne peut pas être faite). Le bot propose les noms pendant qu'on écrit. Seulement sur un serveur branché sur SHM. Résultat public |

« Admin » veut dire la permission *Gérer le serveur*, revérifiée à chaque clic. Toute action qui change le draft demande une confirmation par bouton.

### Le panneau de la ligue (`/admin`)

Le bot ne sert pas qu'au draft : il anime la ligue toute la saison. `/admin` s'ouvre sur un menu avec deux boutons, et l'état de chaque partie :

```
🏒 Panneau de la ligue
🏒 Draft : en cours (12 choix faits sur 64)
🔄 Annonces SHM : transactions, signatures, rachats, ballottages, mouvements AHL/NHL et classement publiés tout seuls
   État : ligue lnhs_2 (✅ lu il y a 3 min)
[🏒 Draft] [🔄 Annonces SHM auto]
```

L'écran **Draft** ne montre qu'un seul bouton à la fois : la prochaine chose à faire, avec **⚙️ Plus d'options** et **⬅️ Menu** pour revenir au menu. Le panneau se met à jour tout seul après chaque changement.

**Préparer le draft** (un bouton bleu par étape, dans l'ordre) :

1. **Choisir les salons** : choisir dans deux menus le salon de la liste et le salon des annonces.
2. **Importer les joueurs** : envoyer le fichier des joueurs (voir plus bas).
3. **Définir l'ordre du draft** : écrire les équipes de la 1re ronde, le nombre de rondes, et si l'ordre s'inverse à chaque ronde (serpentin).
4. **▶ Lancer le draft** : le draft commence et la première équipe est avertie. Personne ne peut choisir avant.

**Pendant le draft** : **Choisir pour l'équipe au tour** et **Annuler le dernier choix**.

**Plus d'options** (toujours là dans l'écran Draft) : changer les salons, les joueurs ou l'ordre, **Délai par choix** (`8h`, `90m`, `1h30`, `0` pour aucun, et le rôle à avertir), **Échanger un choix** (numéro du choix + rôle de la nouvelle équipe) et **Journal** (fichier Excel/CSV de toutes les actions). Changer l'ordre pendant un draft le remet à zéro : il faut le relancer.

### Salons du repêchage (facultatifs)

Dans **Plus d'options**, **Changer les salons** montre le rôle de chaque salon. Seuls la liste des joueurs et les annonces des choix sont obligatoires. Un salon laissé vide veut dire que la fonction n'est pas utilisée : tout se passe alors comme avant, dans le salon des annonces.

- **Sélection des joueurs** : un tableau (qui est au tour, temps limite, prochains et derniers choix) avec le bouton **Faire mon choix**. Il est republié en bas du salon à chaque changement de tour (l'équipe au tour est mentionnée) ; les annonces n'ont alors plus de « Au tour de ».
- **Ronde 1** et **Ronde 2 et plus** : chaque choix est annoncé dans le salon de sa ronde.
- **Salons en plus** : **Fonctionnement** (guide court, épinglé, mis à jour quand le délai change), **Centrale** (les choix de chaque équipe, mis à jour à chaque choix), **Attributions** (qui possède quel choix, avec « via » l'équipe d'origine après un échange) et **Échanges de choix**.
- **Remplir automatiquement** : le bot trouve les salons d'après leur nom (ex. « ronde-1 », « fonctionnement »), en priorité dans une catégorie « Repêchage » ou « Draft », et demande de confirmer.

Le panneau se ferme après 14 minutes (limite de Discord) : refaire `/admin` pour le rouvrir.

### Emotes d'équipe

Si le serveur a une emote pour une équipe, le bot la met devant le nom de l'équipe dans les annonces de transactions et de choix au draft. L'emote doit porter le code ou le nom de l'équipe : `:PIT:`, `:pit:`, `:Penguins:` ou `:Pittsburgh_Penguins:` (pas `:PIT2:`). Rien à régler : le bot les trouve tout seul.

### Annonces SHM automatiques (transactions, ballottage, signatures, rachats, mouvements AHL/NHL, classement)

Le bot peut aussi lire lui-même les transactions sur SHM et les annoncer sans que personne n'ait rien à faire.

1. Le bot a son propre compte SHM (voir `SHM_USERNAME` et `SHM_PASSWORD` dans l'installation). Le commissaire de la ligue ajoute ce compte comme **membre de sa ligue, sans équipe**.
2. Dans le menu de `/admin` : **🔄 Annonces SHM auto**. Coller l'adresse de la ligue sur SHM (ex. `https://simulatedhockeymanager.ca/lnhs_2`) et choisir un salon pour chaque sorte d'annonce : transactions (obligatoire), ballottage, rachats et classement. Le salon des **signatures** et celui des **mouvements AHL/NHL** se choisissent juste après **Envoyer**, dans les menus sous le message « C'est branché » (la fenêtre de Discord ne peut pas avoir plus de 5 champs). Le même salon peut servir pour plusieurs. Laisser un salon vide arrête cette sorte d'annonce ; quand on la rallume, seul ce qui arrive ensuite est annoncé.
3. Le bot essaie tout de suite : s'il ne voit pas la ligue, il le dit et ne change rien. S'il la voit, les transactions déjà sur SHM ne sont **pas** réannoncées : seules les suivantes le seront.

Ensuite, le bot regarde la page **Historique des transactions** de la ligue toutes les 5 minutes et annonce chaque nouvelle transaction, de la plus ancienne à la plus récente, en mentionnant le rôle de chaque équipe :

```
🔁 Transaction
➡️ @Flames reçoit : Daniil Tarasov
➡️ @Oilers reçoit : Choix de 2e ronde 2020 (Blues)
```

Avec l'annonce, le bot joint une **image de la transaction** : un bloc par équipe, l'un sous l'autre, avec un bandeau aux couleurs de l'équipe, puis ce qu'elle reçoit. Pour chaque joueur : son nom, sa position, son âge, son contrat et toutes ses cotes de la page **Effectifs** de SHM (la cote OA ressort aux couleurs de l'équipe). Pour chaque choix de repêchage : sa ronde, son année et l'équipe d'origine.

Si l'image ne peut pas être faite ou envoyée (par exemple si le bot n'a pas la permission *Joindre des fichiers* dans le salon), l'annonce part en texte, en deux blocs : chaque équipe, puis ce qu'elle reçoit avec la ligne de chaque joueur, comme sur SHM :

```
➡️ @Canadiens reçoit :
Kevin Fiala · AG/AD · 24 ans · 4 250 000 $ · 1 an
POT FI SH PL ST CH PO HI SK EN PE FA LE SR OFF DEF OA
 88 32 89 90 83 83 83 81 87 90 80 70 60 80  87  82 82
➡️ @Oilers reçoit :
Choix de 1re ronde 2027
```

Le bot lit pour ça la page **Effectifs** des deux équipes, seulement quand il y a une transaction à annoncer. Si SHM ne répond pas, ou si un joueur n'est pas trouvé, la transaction est annoncée quand même, sans ses cotes. Rien n'empêche jamais l'annonce.

Le rôle d'une équipe est trouvé par son nom, son surnom, sa ville ou son code (« Bruins », « Les Bruins de Boston », « Boston », « BOS »). Une transaction déjà annoncée n'est pas répétée (même celles annoncées autrefois avec une capture d'écran), et renommer un rôle ne fait jamais réannoncer d'anciennes transactions. Après une longue panne du bot, il lit jusqu'à 3 pages pour rattraper son retard.

Le bot suit aussi le **ballottage** de la ligue, dans le même salon :

- ⚠️ un joueur **soumis** au ballottage (équipe, position, âge, salaire, années de contrat, fin du ballottage), sans notification, car plusieurs joueurs sont souvent soumis en même temps ;
- ✅ un joueur **réclamé** : l'équipe qui l'obtient et celle qui l'a soumis, avec notification des deux rôles ;
- ↩️ un joueur **pas réclamé** (il devient joueur autonome ou va dans la LAH).

Il lit pour ça la page **Ballottage** et les **Changements par équipe** de l'accueil de la ligue. L'accueil ne montre que les 30 dernières actions : si plus de 30 actions ont eu lieu entre deux lectures, le bot ne peut pas être sûr qu'un joueur n'a pas été réclamé à la dernière minute, alors il n'annonce pas « pas réclamé » (il ne devine jamais). Les joueurs déjà au ballottage quand on branche la ligue ne sont pas annoncés.

Le bot annonce aussi les **rachats** (💸 l'équipe, le joueur et le montant du rachat), lus dans les **Changements par équipe** de l'accueil, sans notification. SHM y montre parfois le logo du club-école (ex. Bridgeport) au lieu de l'équipe LNH : le bot retrouve l'équipe grâce à une autre ligne sur le même joueur (ex. « descendu en AHL » par les Islanders). Sinon, il lit les pages **Effectifs** des équipes jusqu'à trouver à qui appartient ce club-école (une seule fois par équipe tant que le bot tourne). Il retient ce club-école pour la suite. S'il ne le trouve nulle part, il nomme le club-école sans deviner. Les rachats déjà sur l'accueil quand on branche la ligue ne sont pas annoncés, et un rachat n'est jamais annoncé deux fois. Comme l'accueil ne montre que les 30 dernières actions, un rachat peut être manqué si plus de 30 actions ont lieu en 5 minutes.

Le bot annonce aussi les **signatures de contrat** (✍️ l'équipe, le joueur, la durée et le salaire par saison, et s'il joue dans la LNH ou la LAH), lues sur la même boîte de l'accueil (« X (NHL) a signé un nouveau contrat de 1 000 000$ d'une durée de 2 ans. »). SHM écrit de la même façon une signature et une prolongation. L'annonce va dans le salon des **signatures** (choisi dans le menu qui suit la fenêtre des annonces SHM ; sans salon, rien n'est annoncé), sans notification, avec une image aux couleurs de l'équipe : le nouveau contrat, la position, l'âge et les cotes du joueur (lues sur la page **Effectifs** de l'équipe). Si l'image ne peut pas être faite ou envoyée, l'annonce part en texte. Les signatures déjà sur l'accueil quand on branche la ligue (ou à la mise à jour du bot) ne sont pas annoncées.

Le bot annonce aussi les **mouvements de personnel** (🔄 « X a été monté en NHL », « X a été descendu en AHL » sur la même boîte de l'accueil) : un message par équipe avec une ligne par joueur (⬆️ rappelé de la LAH, ⬇️ renvoyé dans la LAH), sans notification, dans le salon des **mouvements AHL/NHL** (choisi dans le menu qui suit la fenêtre des annonces SHM ; sans salon, rien n'est annoncé). Les juniors montés dans la LAH ne sont pas annoncés. Seules les lignes apparues depuis la lecture d'avant sont annoncées : un joueur qui monte et descend plusieurs fois est annoncé chaque fois, et rien n'est réannoncé après un redémarrage. Si plus de 30 actions arrivent entre deux lectures, un mouvement déjà annoncé depuis moins de 24 heures n'est pas répété.

**Fiche de joueur (`/joueur`)** : pour proposer les noms, le bot fait la liste des joueurs de la ligue en lisant une fois la page **Effectifs** de chaque équipe du menu de SHM (le nombre d'équipes vient de SHM), à la première utilisation seulement, puis la garde 6 heures. La toute première fois, ça prend environ une minute. Pour chaque fiche, il relit seulement la page de l'équipe du joueur (gardée 5 minutes), pour un contrat et des cotes à jour. Un joueur échangé depuis est retrouvé dans sa nouvelle équipe. Si SHM ne répond pas, le bot le dit et ne réessaie pas avant 10 minutes.

Le bot peut aussi publier le **classement** de la ligue (Association de l'Est et de l'Ouest) dans un salon, avec une flèche 🟢 ▲ ou 🔴 ▼ pour les places gagnées ou perdues depuis la simulation d'avant. Il modifie ensuite le même message quand le classement change sur SHM, donc après chaque simulation : le salon reste propre. Si le message est effacé à la main, il est republié ; si on change de salon, l'ancien est effacé.

Le menu de `/admin` montre l'état : la ligue suivie, le salon de chaque annonce et la dernière lecture réussie, ou l'erreur. Si SHM ne répond plus pendant une heure, le bot le dit une fois dans le salon, puis dit quand ça remarche. Laisser l'adresse vide arrête les annonces automatiques.

Le bot se présente à SHM dans chaque requête (en-têtes `User-Agent` et `X-Bot` : nom, version et compte SHM du bot), pour que les admins de SHM le reconnaissent. Si les admins de SHM veulent laisser passer le bot dans Cloudflare, on convient avec eux d'une clé secrète, mise dans la variable `SHM_BOT_KEY` : le bot l'envoie dans l'en-tête `X-Bot-Key`, et leur règle Cloudflare laisse passer les requêtes qui ont cette clé (plus sûr que le User-Agent, que n'importe qui peut copier). Il demande au plus une page SHM toutes les 2 secondes (d’habitude 3 pages par ligue toutes les 5 minutes), et une ligue suivie par plusieurs serveurs n'est lue qu'une fois. Si SHM refuse le mot de passe, le bot n'insiste pas (nouvel essai après 30 minutes), pour ne pas faire bloquer le compte.

### Fichier des joueurs

Un fichier CSV ou texte, une ligne par joueur : nom, équipe actuelle, position. La virgule, le point-virgule et la tabulation fonctionnent, et une ligne d'en-tête est ignorée.

```
Nom;Équipe;Position
Patrick Roy;Granby;G
Mario Lemieux;Laval;C
```

### Ordre avec des choix échangés

Dans **Définir l'ordre du draft** (ou **Draft**, **Plus d'options**, **Changer l'ordre**), écrire tous les choix du draft dans l'ordre, une équipe par ligne, et mettre **1** ronde. Les choix échangés sont simplement écrits au nom de leur nouveau propriétaire.

```
Laval
Granby
Granby
Laval
```

Un choix peut aussi être échangé plus tard avec **Échanger un choix**.

Réimporter la liste ou redéfinir l'ordre remet le draft à zéro. Le bot le dit, demande une confirmation et fait une sauvegarde avant.

## Nouveaux serveurs : tout passe par le créateur du bot

N'importe qui peut inviter le bot, mais c'est le créateur du bot (le propriétaire de l'application Discord) qui configure chaque ligue :

- **Quand un serveur invite le bot**, le bot écrit un mot de bienvenue dans ce serveur (le salon des messages système, sinon le premier salon où il peut écrire) : la configuration se fait avec le créateur du bot, qui a été prévenu, et comment le joindre (lien `SUPPORT_URL` s'il est rempli).
- **Le créateur reçoit un message privé « Nouveau client ! »** : nom du serveur, nombre de membres, propriétaire du serveur, qui a ajouté le bot (si le bot peut lire le journal du serveur) et un lien de 7 jours pour rejoindre le serveur (si le bot peut créer une invitation), avec un bouton **✅ Activer ce serveur**.
- **Tant que le serveur n'est pas activé**, `/admin` montre seulement ce message aux admins du serveur. Le créateur active le serveur avec le bouton du message privé, ou en faisant `/admin` dans ce serveur (il lui faut alors la permission « Gérer le serveur » là-bas) : le panneau s'ouvre aussitôt. `/draft`, `/statut`, `/roue` et `/aide` ne sont pas bloqués.
- **Annonces SHM** (transactions, ballottage, signatures, rachats, mouvements AHL/NHL, classement) : seul le créateur du bot peut les brancher, les changer ou les arrêter (bouton **Annonces SHM auto**). Les admins du serveur voient un message qui leur dit de le contacter.
- Les serveurs où le bot était déjà au premier démarrage de cette version sont activés tout seuls, une seule fois. Un serveur qui invite le bot pendant qu'il est éteint est accueilli au démarrage suivant. Le créateur est aussi prévenu quand un serveur retire le bot ou le réinvite.

**Les bugs arrivent aussi en message privé chez le créateur** : dès que le bot écrit une erreur dans son journal, il envoie « 🐞 Le bot a eu un problème » avec ce qui a raté (ex. « Annonces SHM impossibles sur le serveur … ») et le type d'erreur, jamais le détail technique (qui pourrait contenir une adresse ou un mot de passe : il reste dans `bot journal`). Pour ne pas inonder : la même erreur au plus une fois par heure, et au plus 5 messages par heure en tout.

Pour savoir qui a ajouté le bot et recevoir un lien d'invitation, ajouter au lien d'invitation public les permissions *Voir les logs du serveur* et *Créer une invitation* (facultatif : sans elles, le message privé le dit, et il suffit de leur demander un lien).

## Fiabilité

- **Un choix à la fois** : le bot revérifie, au moment du clic sur Confirmer, que c'est encore le tour de ce choix, que le membre a encore le rôle et que le joueur est encore disponible. Deux confirmations en même temps ne peuvent pas prendre le même joueur ni sauter un tour.
- **Rien ne se perd au redémarrage** : le draft, le chrono et le journal sont dans la base `draft.db`. Une alerte de délai manquée pendant que le bot était éteint part dès son retour.
- **Sauvegardes automatiques** dans le dossier `sauvegardes` : au démarrage, chaque heure, et avant chaque import de joueurs ou nouvel ordre. Les 48 plus récentes sont gardées. Pour revenir en arrière, arrêter le bot, remplacer `draft.db` par une sauvegarde renommée `draft.db`, puis relancer.
- **Plusieurs serveurs** : le bot marche sur tout serveur où il est invité, sans rien modifier. Chaque serveur a son propre draft. Les commandes sont publiées serveur par serveur (au démarrage et dès qu'il arrive sur un nouveau serveur), et les anciennes commandes globales sont effacées pour éviter les doublons. Avec *Public Bot* décoché, seul son propriétaire peut l'inviter ; coché, n'importe qui peut l'inviter, et chaque nouveau serveur doit être activé par le créateur du bot (voir « Nouveaux serveurs »).

## Installation

1. Sur le [portail des développeurs Discord](https://discord.com/developers/applications), créer une application, puis un bot, et copier son jeton. Décocher *Public Bot*.
2. Inviter le bot avec les portées `bot` et `applications.commands`, et les permissions *Voir les salons*, *Envoyer des messages*, *Lire l'historique des messages*, *Joindre des fichiers* (images des transactions et de la roue), *Gérer les messages* et *Mentionner @everyone, @here et tous les rôles* (pour mentionner les rôles d'équipe).
3. Dans le salon de la liste, retirer *Envoyer des messages* aux membres mais leur laisser *Utiliser les commandes de l'application*.
4. Créer un rôle par équipe, au nom exact de l'équipe, et le donner à son DG.
5. Installer et lancer (Python 3.10 ou plus) :

```
pip install -r requirements.txt
copy .env.example .env        # puis remplir DISCORD_TOKEN
python -m draft_bot
```

6. Dans Discord : `/admin`, puis suivre les étapes 1, 2, 3 (et 4 pour un délai).
7. Facultatif, pour les transactions SHM automatiques : créer un compte SHM pour le bot, puis écrire son nom d'utilisateur et son mot de passe dans `.env` (`SHM_USERNAME` et `SHM_PASSWORD`) et relancer le bot.

### Mettre à jour le bot

Après avoir remplacé le dossier `draft_bot` et le fichier `requirements.txt` par la nouvelle version, mettre à jour les bibliothèques une fois (le panneau admin demande discord.py 2.7 ou plus), puis relancer :

```
pip install -U -r requirements.txt
python -m draft_bot
```

Garder `.env` et `draft.db` : le draft en cours est conservé.

### Ajouter un serveur

Inviter le bot sur le serveur avec le même lien d'invitation (portées `bot` et `applications.commands`). Les commandes apparaissent en quelques secondes, sans redémarrer ni modifier `.env`. Si elles n'apparaissent pas, le bot a été invité sans la portée `applications.commands` : le réinviter avec le bon lien.

## Hébergement sur un serveur (DigitalOcean ou autre Ubuntu 24.04)

Le dossier `hebergement` installe le bot sur un serveur Ubuntu 24.04 neuf (ex. un Droplet DigitalOcean à 6 $/mois, 1 Go de mémoire). Il est séparé du code du bot.

1. Arrêter le bot sur le PC : un même jeton ne doit tourner qu'à un seul endroit.
2. Ouvrir la console du serveur (sur DigitalOcean : bouton **Web Console**), puis coller cette commande et appuyer sur Entrée :

```
curl -fsSL https://raw.githubusercontent.com/wdaraiche84-del/hockey-draft-bot/main/hebergement/installer.sh | bash
```

3. Le script demande le jeton Discord (il vérifie auprès de Discord qu'il est bon), puis le compte SHM du bot. Ces secrets restent sur le serveur (`/etc/hockey-bot/secrets.env`, lisible seulement par root) : ils ne vont jamais dans GitHub.
4. Il installe tout, lance les tests, démarre le bot et attend qu'il soit connecté à Discord (5 à 10 minutes la première fois).

Ce que le serveur fait ensuite tout seul :

- **Mises à jour** : toutes les 3 minutes, il regarde si `main` a changé. Une nouvelle version est copiée à côté de l'ancienne, tous les tests sont lancés, puis le bot redémarre dessus. Si un test échoue, la version est refusée et le bot n'est pas touché. Si le bot ne se connecte pas à Discord dans les 2 minutes, le serveur remet tout seul la version d'avant. Une version refusée n'est pas réessayée : il faut une nouvelle PR. Avant chaque changement de version, la base est copiée dans `/data/sauvegardes` (fichiers `avant-maj_…`, les 10 plus récents sont gardés).
- **Revenir en arrière** depuis le téléphone : sur GitHub, ouvrir la PR fusionnée et cliquer **Revert**, puis fusionner la PR créée. Le serveur installe la version d'avant en quelques minutes.
- Le bot redémarre s'il plante et quand le serveur redémarre. La base du draft et ses sauvegardes sont dans `/data`.
- Fuseau horaire America/Toronto, mémoire d'appoint de 2 Go, pare-feu (seul SSH entre), fail2ban, mises à jour de sécurité d'Ubuntu chaque nuit entre 3 h 30 et 4 h (redémarrage du serveur à 5 h seulement si une mise à jour l'exige).
- **Le bot n'est jamais relancé en pleine journée par Ubuntu.** Avant, Ubuntu faisait ses mises à jour entre 6 h et 7 h et relançait le bot tout de suite : une fenêtre ouverte dans `/admin` donnait « Une erreur s'est produite ». Maintenant Ubuntu ne relance plus le bot lui-même (réglage `needrestart`) ; juste après les mises à jour de la nuit, `hockey-bot-nuit` relance le bot seulement si une bibliothèque qu'il utilise a été remplacée, et le note dans l'historique (`bot etat`).

Commandes sur le serveur (taper `bot` pour la liste) :

| Commande | Rôle |
| --- | --- |
| `bot etat` | Le bot marche-t-il ? Sa version, la dernière mise à jour et ses derniers messages |
| `bot journal` | Voir ce que fait le bot en direct (Ctrl+C pour sortir) |
| `bot redemarrer` | Redémarrer le bot |
| `bot secrets` | Changer le jeton Discord ou le compte SHM du bot |
| `bot retour` | Revenir tout de suite à la version d'avant ; les mises à jour automatiques se mettent en pause |
| `bot reprendre` | Relancer les mises à jour automatiques et installer la dernière version |

Relancer la commande d'installation est sans danger : elle garde les secrets et la base, et met à jour les outils du serveur.

## Hébergement sur Railway

Le dépôt est prêt pour Railway : `railway.json` donne la commande de démarrage (`python -m draft_bot`) et redémarre le bot s'il plante, et `.python-version` fixe Python 3.12.

1. Sur Railway : **New Project** > **Deploy from GitHub repo** > `hockey-draft-bot`.
2. Dans le service : **Variables** > ajouter `DISCORD_TOKEN` (le jeton du bot), et `SHM_USERNAME` et `SHM_PASSWORD` pour les transactions SHM automatiques. `GUILD_IDS` n'est plus nécessaire : elle peut être supprimée, elle ne gêne pas.
3. Clic droit sur le service (ou **Ctrl+K**) > **Attach volume**, chemin de montage : `/data`. La base du draft, son journal et les sauvegardes y sont gardés entre les redéploiements.
4. Arrêter le bot sur le PC avant que Railway le démarre : un même jeton ne doit tourner qu'à un seul endroit.

Sans volume, le bot refuse de démarrer sur Railway, pour ne jamais perdre un draft au redéploiement. Une deuxième copie du bot ne peut pas ouvrir la même base : pendant un redéploiement, la nouvelle copie attend que l'ancienne s'arrête.

Chaque merge sur `main` redéploie le bot automatiquement.

## Tests

```
pip install pytest
python -m pytest
```
