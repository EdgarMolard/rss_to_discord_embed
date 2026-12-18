# Veille RSS → Discord

Petit programme en ligne de commande qui :

- récupère une liste de flux **RSS 2.0 / Atom** configurables (ex. `https://letterboxd.com/pseudo/rss/`) ;
- les interroge à intervalle régulier configurable ;
- compare les éléments à la dernière capture (`state.json`) ;
- envoie **uniquement les nouveautés** dans un channel Discord via un bot ;
- associe chaque flux à une personne (`person`, ex. `Edgar`) affichée dans les embeds ;
- affiche les affiches en grand et met les notes/avis en valeur (Markdown Discord) ;
- propose un menu console avec une **capture à la demande** et un **mode test** pour renvoyer des éléments déjà vus sans modifier l'état.

## Prérequis

- Python 3.10 ou plus récent.
- Les paquets de `requirements.txt` : `requests` et `websocket-client`
  (`pip install -r requirements.txt`).
- Un bot Discord avec accès au channel cible.

Le parsing RSS/Atom utilise la bibliothèque standard. L'envoi des messages et la lecture des commandes passent par l'API REST de Discord ; `websocket-client` sert uniquement à maintenir une connexion Gateway légère pour que le bot apparaisse **en ligne** avec le statut `!rss help` (configurable). Les commandes restent lues par polling REST : aucun intent privilégié `Message Content` n'est nécessaire.

## 1. Créer le bot Discord

1. Ouvrir <https://discord.com/developers/applications> et créer une application.
2. Dans **Bot**, réinitialiser/copier le **token** (à garder secret, ne jamais le partager ni le committer).
3. Dans **OAuth2 → URL Generator**, cocher `bot`, puis la permission **Send Messages** (et **Embed Links**). Inviter le bot sur le serveur avec l'URL générée.
4. Récupérer l'**ID du channel** cible : dans Discord, activer le mode développeur (Paramètres → Avancé), puis clic droit sur le channel → « Copier l'identifiant ».

Le token et l'ID peuvent aussi être fournis par variables d'environnement, prioritaires sur `config.json` :

```bash
export DISCORD_BOT_TOKEN="..."
export DISCORD_CHANNEL_ID="..."
```

## 2. Configuration

Au premier lancement, `config.json` est créé automatiquement à partir de valeurs par défaut (celles de `config.example.json`, sans token). Voir aussi `config.example.json`.

| Clé | Rôle |
| --- | --- |
| `discord.bot_token` | Token du bot |
| `discord.channel_id` | ID du channel de destination |
| `discord.test_channel_id` | Channel optionnel pour les aperçus/test ; vide = channel principal |
| `discord.status_text` | Activité affichée pour le bot en ligne (défaut `!rss help`) |
| `discord.command_poll_seconds` | Fréquence (secondes) de lecture des commandes `!rss` pendant la surveillance (défaut 5) |
| `discord.command_user_ids` | Liste optionnelle d'IDs utilisateurs autorisés à utiliser `!rss` ; vide = tout membre non-bot du channel |
| `poll_interval_minutes` | Intervalle entre deux captures (minutes, accepte les décimales, min. 0.1) |
| `send_existing_on_first_run` | Si `false` (défaut), la première capture sert de référence : les éléments existants sont enregistrés mais pas envoyés |
| `request_timeout_seconds` | Délai maximum d'une requête HTTP |
| `embed_color` | Couleur des embeds Discord (`#RRGGBB`) |
| `feeds` | Liste des flux : `name`, `person` (pseudo/prénom affiché comme auteur), `url`, `enabled` |
| `state_file` | Fichier d'état mémorisant les éléments déjà vus |
| `log_file` | Journal (laisser vide pour désactiver le fichier) |

Le token et les données d'état sont écrits avec des permissions `600`. Le fichier `config.json` contient le token : ne le partagez pas.

## 3. Utilisation

Lancement du menu console :

```bash
python3 rss_discord_bot.py
```

Menu :

1. **Capturer les flux maintenant** — lance une capture immédiate (utile pour tester ou à la demande).
2. **Démarrer la surveillance automatique** — capture à intervalle régulier ; `Ctrl+C` pour revenir au menu.
3. **Gérer les flux RSS** — ajouter (avec la personne associée), supprimer, activer/désactiver un flux.
4. **Configurer Discord** — token, ID du channel, ID d'un channel de test optionnel, message de test.
5. **Modifier l'intervalle** — en minutes.
6. **Afficher l'état des captures** — dernière vérification, erreur éventuelle, nombre d'éléments vus.
7. **Envoyer un message de test Discord**.
8. **Tester l'apparence des embeds** — renvoie les N éléments les plus récents par flux (défaut 3), **sans toucher à `state.json`** : les éléments déjà vus peuvent donc être réaffichés sans perturber la veille normale.

Options sans menu (pratiques pour `cron` ou `systemd`) :

```bash
# Une capture unique (baseline la première fois, puis envoi des nouveautés)
python3 rss_discord_bot.py --once

# Surveillance en continu
python3 rss_discord_bot.py --daemon

# Gérer les flux / vérifier la configuration
python3 rss_discord_bot.py --list-feeds
python3 rss_discord_bot.py --add-feed "Nom du flux" "https://exemple.com/rss" "Prénom"

# Mode test : renvoyer les 3 derniers éléments de chaque flux (ou N)
python3 rss_discord_bot.py --preview
python3 rss_discord_bot.py --preview 5

# Envoyer un simple message de test Discord
python3 rss_discord_bot.py --test-discord

# Spécifier un autre fichier de configuration
python3 rss_discord_bot.py --config /chemin/config.json --once
```

Exemple de tâche cron toutes les 15 minutes :

```cron
*/15 * * * * cd /home/toxi/rss-discord-bot && /usr/bin/python3 rss_discord_bot.py --once >> cron.log 2>&1
```

## Apparence des embeds

- **Auteur** : la personne associée au flux (`person`, ex. `Edgar`).
- **Titre** : le film et l'année (pour les titres Letterboxd du type `Film, 2024 - ★★★★`), cliquable vers l'élément.
- **Description** : la note en très grand (`# ★★★★`) et l'avis en plus grand (`##` / `###`), avec échappement du Markdown saisi dans l'avis.
- **Image** : l'affiche est envoyée dans `image` (grande image pleine largeur de l'embed) et non plus en `thumbnail` (petite vignette).
- **Pied de page** : nom du flux + date de publication.
- Les flux hors format Letterboxd gardent leur titre d'origine et leur résumé en grand.

## Commandes Discord

En mode surveillance (`--daemon` ou menu 2), le bot se connecte au Gateway Discord pour apparaître en ligne avec l'activité `!rss help`, lit régulièrement le channel principal via REST et répond aux commandes envoyées par les membres (messages de bots ignorés) :

```text
!rss list
!rss add <url> [personne] [nom]
!rss remove <numéro|url|personne>
!rss capture
!rss interval [minutes]
!rss help
```

- `!rss help` affiche le détail de chaque commande, ses arguments, ses exemples et les alias.
- `!rss list` affiche les flux numérotés avec leur nom, la personne associée, l'état actif/inactif et l'URL.
- `!rss add` vérifie d'abord que l'URL est un flux RSS/Atom valide avant de l'ajouter. Sans personne, le pseudo Letterboxd (ou le domaine) est utilisé ; sans nom, `Letterboxd` pour une URL Letterboxd, sinon le domaine. Le nouveau flux est pris en compte à la capture suivante.
- `!rss remove` accepte le numéro affiché par `!rss list`, l'URL exacte, ou le nom/la personne s'il est unique.
- `!rss capture` force une capture immédiate de tous les flux actifs (mêmes règles que la capture automatique : seuls les nouveaux éléments sont envoyés) et relance le compte à rebours de la prochaine capture.
- `!rss interval` sans argument affiche l'intervalle actuel ; avec un nombre de minutes (décimal accepté, minimum `0.1`), modifie `poll_interval_minutes`, l'enregistre dans `config.json` et reprogramme immédiatement la prochaine capture.
- Les commandes sont aussi disponibles en français (`liste`, `ajouter`, `supprimer`, `capturer`, `intervalle`, `aide`).
- Le bot a besoin des permissions **View Channel** et **Read Message History** dans le channel pour lire les commandes, en plus de **Send Messages** pour répondre.
- Lecture ponctuelle sans lancer la surveillance : `python3 rss_discord_bot.py --poll-commands`.
- Le premier passage après démarrage initialise un curseur sur le dernier message du channel : l'historique n'est pas rejoué. Chaque message n'est traité qu'une fois.
- Pour restreindre l'usage à certains comptes : renseigner `discord.command_user_ids` (liste d'IDs numériques Discord). Vide par défaut = tout membre non-bot du channel.

## Mode test

Le mode test (`--preview [N]` ou menu 8) ne lit ni ne modifie `state.json` : il récupère les N éléments les plus récents de chaque flux actif et les envoie avec exactement le même rendu que la veille normale. Si `discord.test_channel_id` est renseigné, l'aperçu part dans ce channel ; sinon dans le channel principal.

## Fonctionnement

- Chaque élément est identifié par son `guid`/`id` (ou son lien, ou un hachage de son contenu), et mémorisé par flux dans `state.json` (dans la limite des 1000 derniers identifiants par flux).
- Lors de la capture :
  - premier passage : les éléments présents deviennent la référence (aucun envoi par défaut) ;
  - passages suivants : seuls les éléments inconnus sont envoyés, du plus ancien au plus récent, sous forme d'embeds (titre, lien, résumé, image d'illustration si présente, date de publication) ;
  - si l'envoi Discord échoue (token/channel absent, panne réseau, limite de débit), les éléments ne sont **pas** marqués comme vus et seront retentés à la capture suivante ;
  - en cas d'erreur de récupération d'un flux, l'erreur est journalisée et les autres flux continuent.
- Les messages sont envoyés par lots (10 embeds max, ~5500 caractères max par message) et les réponses HTTP 429 (`retry_after`) sont gérées avec réessai.

## Limites connues

- Formats supportés : RSS 2.0 (`<channel>`) et Atom (`<feed>`). Les flux RDF/RSS 1.0 ne sont pas reconnus.
- La comparaison repose sur les identifiants fournis par le flux ; un flux qui change d'`id` à chaque passage renverra des doublons.
- Le programme est séquentiel : chaque flux est récupéré l'un après l'autre.
- Le bot lit les commandes `!rss` du channel par polling REST (toutes les `command_poll_seconds` secondes) ; la connexion Gateway sert uniquement à afficher sa présence en ligne.
