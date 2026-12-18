#!/usr/bin/env python3
"""Veille RSS -> Discord.

- Récupère une liste de flux RSS/Atom configurables.
- Compare les éléments à la dernière capture (state.json).
- Envoie uniquement les nouveautés dans un channel Discord via un bot.
- Menu console + capture manuelle + surveillance à intervalle configurable.

Dépendance : requests (déjà installé sur la machine).
"""

from __future__ import annotations

import argparse
import copy
import getpass
import hashlib
import html
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import requests

APP_NAME = "Veille RSS -> Discord"
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = "Mozilla/5.0 (compatible; RSS-Discord-Bot/1.0; +https://github.com/)"
SEEN_LIMIT = 1000
EMBEDS_PER_MESSAGE = 10
MAX_EMBED_CHARS = 5500

COMMAND_HELP = (
    "**Commandes RSS**\n"
    "\n"
    "`!rss list`\n"
    "Affiche les flux surveillés : numéro, nom, personne associée, statut (actif/inactif) et URL.\n"
    "\n"
    "`!rss add <url> [personne] [nom]`\n"
    "Ajoute un flux après avoir vérifié que l'URL est un RSS/Atom valide. "
    "`personne` est le pseudo/prénom affiché en auteur des embeds "
    "(par défaut : pseudo Letterboxd ou domaine) ; `nom` est le nom du flux "
    "(par défaut : `Letterboxd` pour une URL Letterboxd, sinon le domaine).\n"
    "Exemple : `!rss add https://letterboxd.com/pseudo/rss/ Prénom`\n"
    "\n"
    "`!rss remove <numéro|url|personne>`\n"
    "Supprime un flux par son numéro de la liste, son URL exacte, ou son nom/sa personne s'il est unique.\n"
    "Exemple : `!rss remove 2`\n"
    "\n"
    "`!rss capture`\n"
    "Force une capture immédiate de tous les flux actifs : seuls les nouveaux éléments sont envoyés, comme pour une capture automatique. Le compte à rebours de la prochaine capture est relancé.\n"
    "Exemple : `!rss capture`\n"
    "\n"
    "`!rss interval [minutes]`\n"
    "Sans argument, affiche l'intervalle actuel entre deux captures. Avec un nombre de minutes (décimal accepté, minimum 0.1), modifie l'intervalle et l'enregistre ; la nouvelle valeur s'applique immédiatement.\n"
    "Exemple : `!rss interval 10`\n"
    "\n"
    "`!rss help`\n"
    "Affiche cette aide.\n"
    "\n"
    "Alias français acceptés : `liste`, `ajouter`, `supprimer`, `capturer`, `intervalle`, `aide`."
)

DEFAULT_CONFIG: dict[str, Any] = {
    "discord": {
        "bot_token": "",
        "channel_id": "",
        "test_channel_id": "",
        "status_text": "!rss help",
        "command_poll_seconds": 5,
        "command_user_ids": [],
    },
    "poll_interval_minutes": 15,
    "send_existing_on_first_run": False,
    "request_timeout_seconds": 20,
    "embed_color": "#00E054",
    "feeds": [
        {
            "name": "Letterboxd",
            "person": "Edgar",
            "url": "https://letterboxd.com/esp_edgar/rss/",
            "enabled": True,
        }
    ],
    "state_file": "state.json",
    "log_file": "bot.log",
}

log = logging.getLogger("rss-discord")


# ---------------------------------------------------------------------------
# Utilitaires fichiers / configuration
# ---------------------------------------------------------------------------


def atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def merge_defaults(config: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in config.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key].update(value)
        else:
            result[key] = value
    feeds = []
    for feed in result.get("feeds", []):
        if not isinstance(feed, dict):
            continue
        url = str(feed.get("url", "")).strip()
        if not url:
            continue
        name = str(feed.get("name") or url).strip()
        feeds.append(
            {
                "name": name,
                "person": str(feed.get("person") or name).strip(),
                "url": url,
                "enabled": bool(feed.get("enabled", True)),
            }
        )
    result["feeds"] = feeds
    return result


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        atomic_write_json(path, DEFAULT_CONFIG)
        print(f"\nFichier de configuration créé : {path}")
        print("Renseignez le token du bot et l'ID du channel (menu 4).")
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Configuration illisible ({path}) : {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"Configuration invalide ({path}) : objet JSON attendu.")
    return merge_defaults(raw)


def save_config(path: Path, config: dict[str, Any]) -> None:
    atomic_write_json(path, config)


def resolve_path(value: str, config_path: Path) -> Path:
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return candidate
    return config_path.parent / candidate


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "feeds": {}}
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("État illisible (%s) : %s. Un état vide est utilisé.", path, exc)
        return {"version": 1, "feeds": {}}
    if not isinstance(data, dict):
        return {"version": 1, "feeds": {}}
    data.setdefault("version", 1)
    data.setdefault("feeds", {})
    return data


# ---------------------------------------------------------------------------
# Journalisation
# ---------------------------------------------------------------------------


def setup_logging(log_file: Path | None) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter(
        "%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)
    if log_file is not None:
        try:
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
        except OSError as exc:
            print(f"Journal fichier indisponible ({log_file}) : {exc}")
        else:
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)


# ---------------------------------------------------------------------------
# Parsing RSS / Atom
# ---------------------------------------------------------------------------


class FeedError(Exception):
    """Erreur de récupération ou de parsing d'un flux."""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(value: str) -> str:
    if not value:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        text = " ".join(parser.parts)
    except Exception:  # HTML exotique : repli sur une regex
        text = re.sub(r"<[^>]+>", " ", value)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def first_image(value: str) -> str:
    if not value:
        return ""
    match = re.search(r"""<img[^>]+src=["']([^"']+)["']""", value, re.IGNORECASE)
    return html.unescape(match.group(1)) if match else ""


def parse_date(value: str) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError, IndexError):
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if local_name(child.tag) == name:
            return (child.text or "").strip()
    return ""


def child_html(element: ET.Element, *names: str) -> str:
    best = ""
    for child in element:
        if local_name(child.tag) in names:
            text = child.text or ""
            if len(text) > len(best):
                best = text
    return best


def atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if local_name(child.tag) != "link":
            continue
        href = (child.get("href") or "").strip()
        if not href:
            continue
        if child.get("rel", "alternate") == "alternate":
            return href
        fallback = fallback or href
    return fallback


def make_item(
    *,
    title: str,
    link: str,
    raw_summary: str,
    published_raw: str,
    identifier: str,
    index: int,
) -> dict[str, Any]:
    summary = strip_html(raw_summary)
    key_source = identifier or link or f"{title}|{published_raw}|{summary[:200]}"
    key = hashlib.sha1(key_source.encode("utf-8")).hexdigest()
    return {
        "key": key,
        "title": html.unescape(title or "").strip(),
        "link": link.strip(),
        "summary": summary,
        "image": first_image(raw_summary),
        "published": parse_date(published_raw),
        "published_raw": published_raw.strip(),
        "index": index,
    }


def parse_feed(content: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise FeedError(f"XML invalide : {exc}") from exc

    if local_name(root.tag) == "feed":
        entries = [child for child in root if local_name(child.tag) == "entry"]
        items = []
        for index, entry in enumerate(entries):
            items.append(
                make_item(
                    title=child_text(entry, "title"),
                    link=atom_link(entry),
                    raw_summary=child_html(entry, "content", "summary"),
                    published_raw=child_text(entry, "published")
                    or child_text(entry, "updated"),
                    identifier=child_text(entry, "id"),
                    index=index,
                )
            )
        return items

    channel = None
    for child in root:
        if local_name(child.tag) == "channel":
            channel = child
            break
    if channel is None:
        raise FeedError("Flux non reconnu : ni <channel> RSS ni <feed> Atom.")

    items = []
    rss_items = [child for child in channel if local_name(child.tag) == "item"]
    for index, entry in enumerate(rss_items):
        items.append(
            make_item(
                title=child_text(entry, "title"),
                link=child_text(entry, "link") or child_text(entry, "guid"),
                raw_summary=child_html(entry, "encoded", "description"),
                published_raw=child_text(entry, "pubDate")
                or child_text(entry, "date"),
                identifier=child_text(entry, "guid") or child_text(entry, "id"),
                index=index,
            )
        )
    return items


def sort_oldest_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    dated = [item for item in items if item["published"] is not None]
    if len(dated) == len(items) and items:
        return sorted(items, key=lambda item: item["published"])
    return list(reversed(items))


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------


class DiscordNotifier:
    def __init__(self, token: str, channel_id: str, timeout: int = 20, color: str = "#00E054"):
        token = (token or "").strip()
        if token.lower().startswith("bot "):
            token = token[4:].strip()
        self.token = token
        self.channel_id = str(channel_id or "").strip()
        self.timeout = timeout
        self.color = parse_color(color)
        self.session = requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self.token and self.channel_id)

    def _headers(self) -> dict[str, str]:
        # Ne pas mettre de User-Agent personnalisé : l'API Discord renvoie
        # « 403 internal network error » (40333) pour certains en-têtes.
        return {
            "Authorization": f"Bot {self.token}",
            "Content-Type": "application/json",
        }

    def _post_json(self, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """POST JSON vers Discord.

        curl est privilégié : certaines IP/empreintes Python sont refusées par
        l'API Discord avec « 403 internal network error » (code 40333).
        Repli sur requests si curl est absent.
        """
        data = json.dumps(payload, ensure_ascii=False)
        curl = shutil.which("curl")
        if curl:
            curl_config = (
                f'header = "Authorization: Bot {self.token}"\n'
                'header = "Content-Type: application/json"\n'
                'header = "Accept: application/json"\n'
            )
            command = [
                curl,
                "-sS",
                "--max-time",
                str(self.timeout + 10),
                "-K",
                "-",
                "-X",
                "POST",
                url,
                "--data-binary",
                data,
                "-w",
                "\n%{http_code}",
            ]
            try:
                proc = subprocess.run(
                    command,
                    input=curl_config.encode("utf-8"),
                    capture_output=True,
                    timeout=self.timeout + 15,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise OSError(f"curl : {exc}") from exc
            if proc.returncode != 0:
                message = proc.stderr.decode("utf-8", errors="replace").strip()
                raise OSError(message or f"curl a échoué (code {proc.returncode})")
            raw = proc.stdout.decode("utf-8", errors="replace")
            body, _, status_text = raw.rpartition("\n")
            try:
                status = int(status_text.strip())
            except ValueError:
                status = 0
            try:
                parsed = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                parsed = {"message": body[:300]}
            if not isinstance(parsed, dict):
                parsed = {"message": str(parsed)[:300]}
            return status, parsed

        try:
            response = self.session.post(
                url, json=payload, headers=self._headers(), timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise OSError(f"requests : {exc}") from exc
        try:
            parsed = response.json() if response.content else {}
        except ValueError:
            parsed = {"message": response.text[:300]}
        if not isinstance(parsed, dict):
            parsed = {"message": str(parsed)[:300]}
        return response.status_code, parsed

    def _post_payload(self, payload: dict[str, Any]) -> bool:
        if not self.configured:
            log.error("Discord n'est pas configuré (token ou channel_id manquant).")
            return False
        url = f"{DISCORD_API}/channels/{self.channel_id}/messages"
        for attempt in range(1, 4):
            try:
                status, data = self._post_json(url, payload)
            except OSError as exc:
                log.error("Discord : erreur réseau (%s).", exc)
                time.sleep(2 * attempt)
                continue

            if status == 429:
                try:
                    wait = float(data.get("retry_after", 2))
                except (TypeError, ValueError):
                    wait = 2.0
                wait = min(wait + 0.5, 30.0)
                log.warning("Discord : limite de débit atteinte, attente de %.1f s.", wait)
                time.sleep(wait)
                continue

            if 200 <= status < 300:
                return True

            detail = str(data.get("message", ""))
            log.error("Discord HTTP %s : %s", status, detail)
            if status in (401, 403, 404):
                if status == 401:
                    log.error("Token du bot invalide.")
                elif status == 403:
                    log.error("Accès refusé pour ce channel (permissions ou blocage réseau).")
                else:
                    log.error("Channel introuvable : vérifiez l'ID.")
                return False
            time.sleep(2 * attempt)
        return False

    def send_embeds(self, embeds: list[dict[str, Any]]) -> bool:
        return self._post_payload(
            {"embeds": embeds, "allowed_mentions": {"parse": []}}
        )

    def send_message(self, content: str) -> bool:
        return self._post_payload(
            {
                "content": truncate(content, 2000),
                "allowed_mentions": {"parse": []},
            }
        )

    def fetch_messages(self, after: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Récupère les messages du channel (pour lire les commandes !rss)."""
        if not self.configured:
            raise OSError("Discord n'est pas configuré.")
        url = f"{DISCORD_API}/channels/{self.channel_id}/messages"
        params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if after:
            params["after"] = after
        headers = {"Authorization": f"Bot {self.token}"}
        for _ in range(3):
            try:
                response = self.session.get(
                    url, headers=headers, params=params, timeout=self.timeout
                )
            except requests.RequestException as exc:
                raise OSError(f"requests : {exc}") from exc
            if response.status_code == 429:
                try:
                    wait = float(response.json().get("retry_after", 2))
                except (ValueError, AttributeError):
                    wait = 2.0
                time.sleep(min(wait + 0.5, 30.0))
                continue
            if response.ok:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise OSError(f"réponse JSON invalide : {exc}") from exc
                return data if isinstance(data, list) else []
            detail = ""
            try:
                detail = str(response.json().get("message", ""))
            except (ValueError, AttributeError):
                detail = response.text[:200]
            raise OSError(f"HTTP {response.status_code} : {detail}")
        raise OSError("limite de débit Discord persistante.")

    def build_embed(self, feed: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        feed_name = str(feed.get("name") or "").strip()
        person = str(feed.get("person") or feed_name or "Flux RSS").strip()
        raw_title = (item.get("title") or "").strip()
        link = (item.get("link") or "").strip()
        summary = escape_markdown((item.get("summary") or "").strip())

        embed: dict[str, Any] = {
            "author": {"name": truncate(person, 256)},
            "color": self.color,
        }
        if link:
            embed["url"] = link

        match = LETTERBOXD_TITLE_RE.match(raw_title)
        if match:
            film_title, year, rating = match.groups()
            embed["title"] = truncate(f"{film_title.strip()} ({year})", 256)
            description = f"# {rating}"
            if summary:
                heading = "##" if len(summary) <= 80 else "###"
                description += f"\n\n{heading} {summary}"
            embed["description"] = truncate(description, 4096)
        else:
            embed["title"] = truncate(raw_title or link or "(sans titre)", 256)
            if summary:
                heading = "##" if len(summary) <= 80 else "###"
                embed["description"] = truncate(f"{heading} {summary}", 4096)

        published = item.get("published")
        if published is not None:
            embed["timestamp"] = (
                published.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            )
        # Affiche en grand (l'image occupe toute la largeur de l'embed),
        # contrairement à "thumbnail" qui se limite à une petite vignette.
        if item.get("image"):
            embed["image"] = {"url": item["image"]}
        if feed_name:
            embed["footer"] = {"text": truncate(feed_name, 2048)}
        return embed

    def send_items(self, feed: dict[str, Any], items: list[dict[str, Any]]) -> bool:
        embeds = [self.build_embed(feed, item) for item in items]
        batches: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        current_chars = 0
        for embed in embeds:
            size = (
                len(embed.get("title", ""))
                + len(embed.get("description", ""))
                + len(embed.get("author", {}).get("name", ""))
                + len(embed.get("footer", {}).get("text", ""))
                + len(embed.get("url", ""))
            )
            if current and (
                len(current) >= EMBEDS_PER_MESSAGE
                or current_chars + size > MAX_EMBED_CHARS
            ):
                batches.append(current)
                current = []
                current_chars = 0
            current.append(embed)
            current_chars += size
        if current:
            batches.append(current)

        all_ok = True
        for index, batch in enumerate(batches, start=1):
            ok = self.send_embeds(batch)
            if not ok:
                all_ok = False
            if index < len(batches):
                time.sleep(0.4)
        return all_ok

    def send_test(self) -> bool:
        embed = {
            "title": "Test de connexion",
            "description": "Le bot peut écrire dans ce channel.",
            "color": self.color,
            "footer": {"text": "Veille RSS"},
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        return self.send_embeds([embed])


def parse_color(value: str) -> int:
    try:
        return int(str(value).lstrip("#"), 16) & 0xFFFFFF
    except (TypeError, ValueError):
        return 0x00E054


def truncate(value: str, limit: int) -> str:
    value = value or ""
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


LETTERBOXD_TITLE_RE = re.compile(r"^(.+),\s*(\d{4})\s*-\s*([★½☆]+)\s*$")


def escape_markdown(value: str) -> str:
    """Neutralise les caractères Markdown dans un texte libre (avis, résumé)."""
    return re.sub(r"([\\*_~`>#])", r"\\\1", value)


# ---------------------------------------------------------------------------
# Capture et surveillance
# ---------------------------------------------------------------------------


def fetch_feed(url: str, timeout: int) -> bytes:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise FeedError(f"récupération impossible ({exc})") from exc
    return response.content


def make_notifier(config: dict[str, Any], preview: bool = False) -> DiscordNotifier:
    discord = config.get("discord", {})
    token = os.environ.get("DISCORD_BOT_TOKEN") or str(discord.get("bot_token", ""))
    channel = os.environ.get("DISCORD_CHANNEL_ID") or str(discord.get("channel_id", ""))
    if preview:
        test_channel = str(discord.get("test_channel_id") or "").strip()
        if test_channel:
            channel = test_channel
    return DiscordNotifier(
        token=token,
        channel_id=channel,
        timeout=int(config.get("request_timeout_seconds", 20)),
        color=str(config.get("embed_color", "#00E054")),
    )


def capture_once(
    config: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    notifier: DiscordNotifier,
) -> tuple[int, int]:
    """Capture tous les flux. Retourne (nouveaux envoyés, flux en erreur)."""
    feeds = [feed for feed in config.get("feeds", []) if feed.get("enabled", True)]
    if not feeds:
        log.warning("Aucun flux actif. Ajoutez-en via le menu 3.")
        return 0, 0

    timeout = int(config.get("request_timeout_seconds", 20))
    send_existing = bool(config.get("send_existing_on_first_run", False))
    total_sent = 0
    errors = 0

    for feed in feeds:
        name = feed["name"]
        url = feed["url"]
        log.info("Lecture du flux « %s »…", name)
        try:
            content = fetch_feed(url, timeout)
            items = parse_feed(content)
        except FeedError as exc:
            errors += 1
            log.error("Flux « %s » : %s", name, exc)
            feed_state = state.setdefault("feeds", {}).setdefault(url, {})
            feed_state["last_check"] = now_iso()
            feed_state["last_error"] = str(exc)
            atomic_write_json(state_path, state)
            continue

        feed_state = state.setdefault("feeds", {}).setdefault(url, {})
        seen_list: list[str] = list(feed_state.get("seen", []))
        seen = set(seen_list)
        first_run = not bool(feed_state.get("initialized", False))
        new_items = [item for item in items if item["key"] not in seen]

        if first_run and not send_existing:
            log.info(
                "Première capture de « %s » : %d élément(s) enregistré(s) comme référence, aucun envoi.",
                name,
                len(items),
            )
            mark_seen = True
            sent_here = 0
        elif new_items:
            ordered = sort_oldest_first(new_items)
            if not notifier.configured:
                log.warning(
                    "« %s » : %d nouveauté(s) détectée(s), mais Discord n'est pas configuré. "
                    "Elles seront renvoyées à la prochaine capture.",
                    name,
                    len(ordered),
                )
                mark_seen = False
                sent_here = 0
            else:
                log.info("« %s » : %d nouveauté(s) à envoyer.", name, len(ordered))
                ok = notifier.send_items(feed, ordered)
                mark_seen = ok
                sent_here = len(ordered) if ok else 0
                if ok:
                    log.info("« %s » : %d élément(s) envoyé(s).", name, sent_here)
                else:
                    log.error(
                        "« %s » : envoi Discord incomplet ; les éléments seront réessayés.",
                        name,
                    )
        else:
            log.info("« %s » : aucun nouvel élément.", name)
            mark_seen = True
            sent_here = 0

        if mark_seen:
            seen_list.extend(item["key"] for item in items)
            feed_state["seen"] = seen_list[-SEEN_LIMIT:]
        feed_state["initialized"] = True
        feed_state["last_check"] = now_iso()
        feed_state["last_success"] = now_iso()
        feed_state["last_error"] = None
        atomic_write_json(state_path, state)
        total_sent += sent_here

    return total_sent, errors


def sort_newest_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    dated = [item for item in items if item["published"] is not None]
    if len(dated) == len(items) and items:
        return sorted(items, key=lambda item: item["published"], reverse=True)
    return list(items)


def preview_send(
    config: dict[str, Any],
    notifier: DiscordNotifier,
    limit: int,
) -> tuple[int, int]:
    """Mode test : renvoie les N éléments les plus récents de chaque flux.

    L'état des captures (state.json) n'est ni lu ni modifié : les éléments
    déjà vus peuvent donc être réaffichés sans perturber la veille normale.
    """
    feeds = [feed for feed in config.get("feeds", []) if feed.get("enabled", True)]
    if not feeds:
        log.warning("Aucun flux actif.")
        return 0, 0
    if not notifier.configured:
        log.error("Discord n'est pas configuré (token ou channel_id manquant).")
        return 0, 0

    timeout = int(config.get("request_timeout_seconds", 20))
    test_channel = str(config.get("discord", {}).get("test_channel_id") or "").strip()
    log.info(
        "Mode test : renvoi de %d élément(s) récent(s) par flux, état inchangé (channel %s).",
        limit,
        test_channel or str(config.get("discord", {}).get("channel_id", "")),
    )
    total_sent = 0
    errors = 0

    for feed in feeds:
        name = feed["name"]
        try:
            content = fetch_feed(feed["url"], timeout)
            items = parse_feed(content)
        except FeedError as exc:
            errors += 1
            log.error("Flux « %s » : %s", name, exc)
            continue

        selected = sort_newest_first(items)[:limit]
        if not selected:
            log.info("« %s » : aucun élément à envoyer.", name)
            continue
        selected = list(reversed(selected))
        log.info("« %s » : envoi de %d élément(s) en aperçu.", name, len(selected))
        if notifier.send_items(feed, selected):
            total_sent += len(selected)
            log.info("« %s » : %d élément(s) envoyé(s) en aperçu.", name, len(selected))
        else:
            errors += 1
            log.error("« %s » : échec de l'envoi de l'aperçu.", name)

    return total_sent, errors


# ---------------------------------------------------------------------------
# Commandes Discord (!rss ...)
# ---------------------------------------------------------------------------


LETTERBOXD_URL_RE = re.compile(
    r"^https?://(?:www\.)?letterboxd\.com/([^/?#]+)/rss/?$", re.IGNORECASE
)


def derive_feed_identity(url: str) -> tuple[str, str]:
    """Déduit (nom du flux, personne par défaut) à partir de l'URL."""
    match = LETTERBOXD_URL_RE.match(url)
    if match:
        return "Letterboxd", match.group(1)
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    fallback = host or "Flux RSS"
    return fallback, fallback


def format_feed_list(feeds: list[dict[str, Any]]) -> str:
    if not feeds:
        return "Aucun flux RSS configuré."
    lines = [f"**Flux RSS surveillés ({len(feeds)})**"]
    for index, feed in enumerate(feeds, start=1):
        active = "✅ actif" if feed.get("enabled", True) else "⏸️ inactif"
        person = feed.get("person") or feed.get("name") or "?"
        lines.append(
            f"`{index}.` **{feed['name']}** — {person} — {active}\n{feed['url']}"
        )
    return "\n".join(lines)


def handle_rss_command(
    content: str,
    config: dict[str, Any],
    config_path: Path,
    state: dict[str, Any] | None = None,
    notifier: DiscordNotifier | None = None,
    state_path: Path | None = None,
    control: dict[str, Any] | None = None,
) -> str:
    """Traite une commande !rss et renvoie le texte de réponse (vide = rien)."""
    try:
        parts = shlex.split(content)
    except ValueError:
        parts = content.split()
    if not parts or parts[0].lower() != "!rss":
        return ""
    if len(parts) == 1 or parts[1].lower() in ("help", "aide", "?"):
        return COMMAND_HELP

    action = parts[1].lower()
    args = parts[2:]
    feeds = config.setdefault("feeds", [])

    if action in ("list", "liste", "afficher", "show", "ls"):
        return format_feed_list(feeds)

    if action in ("add", "ajouter", "ajout"):
        if not args:
            return "Usage : `!rss add <url> [personne] [nom]`"
        url = args[0].strip()
        if not url.lower().startswith(("http://", "https://")):
            return "URL invalide : elle doit commencer par http:// ou https://."
        if any(feed["url"].rstrip("/").lower() == url.rstrip("/").lower() for feed in feeds):
            return f"Ce flux est déjà surveillé : {url}"
        default_name, default_person = derive_feed_identity(url)
        person = args[1].strip() if len(args) > 1 else default_person
        name = " ".join(args[2:]).strip() if len(args) > 2 else default_name
        timeout = int(config.get("request_timeout_seconds", 20))
        try:
            items = parse_feed(fetch_feed(url, timeout))
        except FeedError as exc:
            return f"Impossible d'ajouter le flux : {exc}"
        feeds.append(
            {
                "name": name or default_name,
                "person": person or default_person,
                "url": url,
                "enabled": True,
            }
        )
        save_config(config_path, config)
        return (
            f"Flux ajouté : **{name}** pour **{person}** — {url}\n"
            f"{len(items)} élément(s) actuellement dans le flux."
        )

    if action in ("remove", "supprimer", "rm", "del", "delete"):
        if not args:
            return "Usage : `!rss remove <numéro|url|personne>`"
        target = " ".join(args).strip()
        position: int | None = None
        if target.isdigit():
            position = int(target) - 1
        else:
            matches = []
            normalized = target.rstrip("/").lower()
            for index, feed in enumerate(feeds):
                if (
                    feed["url"].rstrip("/").lower() == normalized
                    or str(feed.get("person", "")).strip().lower() == target.lower()
                    or str(feed.get("name", "")).strip().lower() == target.lower()
                ):
                    matches.append(index)
            if len(matches) == 1:
                position = matches[0]
            elif len(matches) > 1:
                return "Plusieurs flux correspondent ; précise le numéro ou l'URL."
        if position is None or not (0 <= position < len(feeds)):
            return "Flux introuvable. Utilise `!rss list` pour voir les numéros."
        removed = feeds.pop(position)
        if state is not None:
            state.get("feeds", {}).pop(removed["url"], None)
        save_config(config_path, config)
        return (
            f"Flux supprimé : **{removed['name']}** ({removed.get('person', '?')}) — "
            f"{removed['url']}"
        )

    if action in ("capture", "capturer", "check", "now", "scan", "run"):
        if state_path is None:
            state_path = resolve_path(
                config.get("state_file", "state.json"), config_path
            )
        if state is None:
            state = load_state(state_path)
        if notifier is None:
            notifier = make_notifier(config)
        if not notifier.configured:
            return "Impossible de lancer la capture : Discord n'est pas configuré."
        log.info("Capture instantanée demandée via Discord.")
        sent, errors = capture_once(config, state, state_path, notifier)
        if control is not None:
            control["capture_done"] = True
            control["capture_monotonic"] = time.monotonic()
        if errors:
            return (
                f"Capture instantanée terminée : {sent} nouvel(s) élément(s) envoyé(s), "
                f"{errors} flux en erreur."
            )
        return f"Capture instantanée terminée : {sent} nouvel(s) élément(s) envoyé(s)."

    if action in ("interval", "intervalle", "delay", "frequence", "frequency"):
        current = float(config.get("poll_interval_minutes", 15))
        if not args:
            return (
                f"Intervalle actuel entre deux captures : {current:g} min.\n"
                "Usage : `!rss interval <minutes>` (ex. `!rss interval 10`)"
            )
        try:
            value = float(args[0].replace(",", "."))
        except ValueError:
            return "Intervalle invalide : nombre de minutes attendu (ex. `10` ou `2.5`)."
        if not math.isfinite(value) or value < 0.1:
            return (
                "Intervalle invalide : la valeur doit être un nombre fini "
                "supérieur ou égal à 0.1 minute."
            )
        config["poll_interval_minutes"] = value
        save_config(config_path, config)
        log.info("Intervalle de capture modifié via Discord : %g min.", value)
        return (
            f"Intervalle de capture modifié : {value:g} min. "
            "La prochaine capture automatique est reprogrammée en conséquence."
        )

    return "Commande inconnue.\n\n" + COMMAND_HELP


def poll_commands(
    config_path: Path,
    notifier: DiscordNotifier | None = None,
    control: dict[str, Any] | None = None,
) -> int:
    """Lit les nouveaux messages du channel et exécute les commandes !rss.

    Le curseur `state["discord"]["last_command_message_id"]` évite de traiter
    deux fois le même message. Au premier appel, le curseur est initialisé sur
    le dernier message existant pour ignorer l'historique.
    """
    config = load_config(config_path)
    state_path = resolve_path(config.get("state_file", "state.json"), config_path)
    state = load_state(state_path)
    if notifier is None:
        notifier = make_notifier(config)
    if not notifier.configured:
        return 0

    command_state = state.setdefault("discord", {})
    last_id = str(command_state.get("last_command_message_id") or "").strip()
    if not last_id:
        try:
            latest = notifier.fetch_messages(limit=1)
        except OSError as exc:
            log.warning("Commandes Discord : lecture impossible (%s).", exc)
            return 0
        last_id = str(latest[0].get("id")) if latest else "0"
        command_state["last_command_message_id"] = last_id
        state["discord"] = command_state
        atomic_write_json(state_path, state)
        log.info("Commandes Discord : curseur initialisé (%s).", last_id)
        return 0

    discord_cfg = config.get("discord", {})
    allowed_raw = discord_cfg.get("command_user_ids") or []
    if isinstance(allowed_raw, str):
        allowed = {allowed_raw.strip()} if allowed_raw.strip() else set()
    else:
        allowed = {str(value).strip() for value in allowed_raw if str(value).strip()}

    handled = 0
    processed_max = int(last_id) if last_id.isdigit() else 0
    for _ in range(10):  # au plus 10 lots de 50 messages par appel
        try:
            messages = notifier.fetch_messages(after=last_id, limit=50)
        except OSError as exc:
            log.warning("Commandes Discord : lecture impossible (%s).", exc)
            break
        if not messages:
            break
        messages = sorted(messages, key=lambda msg: int(msg.get("id", "0") or 0))
        for message in messages:
            message_id = str(message.get("id", "0"))
            if message_id.isdigit():
                processed_max = max(processed_max, int(message_id))
            author = message.get("author") or {}
            if author.get("bot"):
                continue
            author_id = str(author.get("id", ""))
            if allowed and author_id not in allowed:
                continue
            content = str(message.get("content") or "").strip()
            if not re.match(r"^!rss(?:\s|$)", content, re.IGNORECASE):
                continue
            log.info(
                "Commande Discord de %s : %s",
                author.get("username") or author_id,
                content,
            )
            reply = handle_rss_command(
                content,
                config,
                config_path,
                state,
                notifier=notifier,
                state_path=state_path,
                control=control,
            )
            if reply:
                notifier.send_message(reply)
                handled += 1
        last_id = str(processed_max)
        command_state = state.setdefault("discord", {})
        command_state["last_command_message_id"] = last_id
        atomic_write_json(state_path, state)
        if len(messages) < 50:
            break
    return handled


def presence_worker(config_path: Path, stop_event: threading.Event) -> None:
    """Maintient une connexion Gateway uniquement pour la présence du bot.

    Aucun événement n'est traité ici (intents = 0) : les commandes restent
    lues via l'API REST. La connexion sert à afficher le bot en ligne avec
    l'activité « !rss help » (configurable via discord.status_text).
    """
    try:
        import websocket  # paquet websocket-client
    except ImportError:
        log.warning(
            "websocket-client absent : le bot ne se connectera pas au gateway "
            "(statut en ligne désactivé). Installez requirements.txt."
        )
        return

    gateway_url = "wss://gateway.discord.gg/?v=10&encoding=json"
    backoff = 2.0
    while not stop_event.is_set():
        config = load_config(config_path)
        discord_cfg = config.get("discord", {})
        token = (
            os.environ.get("DISCORD_BOT_TOKEN")
            or str(discord_cfg.get("bot_token", ""))
        ).strip()
        if not token:
            stop_event.wait(5.0)
            continue
        if token.lower().startswith("bot "):
            token = token[4:].strip()
        status_text = str(discord_cfg.get("status_text", "!rss help") or "").strip()
        activities = (
            [{"name": status_text, "type": 0}] if status_text else []  # 0 = Playing
        )
        presence = {
            "since": 0,
            "activities": activities,
            "status": "online",
            "afk": False,
        }

        ws = None
        try:
            ws = websocket.create_connection(gateway_url, timeout=15)
            hello = json.loads(ws.recv())
            if hello.get("op") != 10:
                raise OSError(f"Hello inattendu (op {hello.get('op')})")
            interval = max(
                float(hello.get("d", {}).get("heartbeat_interval", 41250)) / 1000.0,
                5.0,
            )
            ws.send(
                json.dumps(
                    {
                        "op": 2,  # Identify
                        "d": {
                            "token": token,
                            "intents": 0,
                            "properties": {
                                "os": "linux",
                                "browser": "rss_discord_bot",
                                "device": "rss_discord_bot",
                            },
                            "presence": presence,
                        },
                    }
                )
            )
            seq: int | None = None
            last_heartbeat = time.monotonic()
            ws.settimeout(1.0)
            backoff = 2.0
            while not stop_event.is_set():
                now = time.monotonic()
                if now - last_heartbeat >= interval:
                    ws.send(json.dumps({"op": 1, "d": seq}))
                    last_heartbeat = now
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    raise OSError("connexion fermée par le gateway")
                payload = json.loads(raw)
                op = payload.get("op")
                if isinstance(payload.get("s"), int):
                    seq = payload["s"]
                if op == 1:  # Heartbeat demandé par le serveur
                    ws.send(json.dumps({"op": 1, "d": seq}))
                elif op == 7:  # Reconnect
                    log.warning("Gateway Discord : reconnexion demandée.")
                    break
                elif op == 9:  # Invalid Session
                    log.warning("Gateway Discord : session invalide, reconnexion.")
                    stop_event.wait(2.0)
                    break
                elif op == 0 and payload.get("t") == "READY":
                    user = (payload.get("d") or {}).get("user") or {}
                    log.info(
                        "Bot connecté à Discord (gateway) : %s — statut « %s ».",
                        user.get("username", "?"),
                        status_text or "sans activité",
                    )
                    # (Re)pousse explicitement la présence après READY.
                    ws.send(
                        json.dumps(
                            {
                                "op": 3,  # Presence Update
                                "d": presence,
                            }
                        )
                    )
        except Exception as exc:
            if not stop_event.is_set():
                log.warning(
                    "Gateway Discord : %s (nouvel essai dans %.0f s).", exc, backoff
                )
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if not stop_event.is_set():
            stop_event.wait(backoff)
            backoff = min(backoff * 1.6, 30.0)


def watch_loop(config_path: Path) -> None:
    log.info("Surveillance démarrée. Ctrl+C pour revenir au menu.")
    stop_event = threading.Event()
    presence_thread = threading.Thread(
        target=presence_worker,
        args=(config_path, stop_event),
        name="discord-presence",
        daemon=True,
    )
    presence_thread.start()
    try:
        while True:
            config = load_config(config_path)
            state_path = resolve_path(config.get("state_file", "state.json"), config_path)
            state = load_state(state_path)
            notifier = make_notifier(config)
            capture_once(config, state, state_path, notifier)
            last_capture = time.monotonic()

            interval = max(float(config.get("poll_interval_minutes", 15)), 0.1)
            next_run = datetime.now().astimezone() + timedelta(minutes=interval)
            poll_seconds = max(
                float(config.get("discord", {}).get("command_poll_seconds", 5)), 1.0
            )
            commands_enabled = bool(notifier.configured)
            log.info(
                "Prochaine capture à %s (dans %.1f min)%s.",
                next_run.strftime("%H:%M:%S"),
                interval,
                f" ; commandes Discord vérifiées toutes les {poll_seconds:g} s"
                if commands_enabled
                else "",
            )
            while True:
                remaining = last_capture + interval * 60 - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(poll_seconds, remaining))
                control: dict[str, Any] = {}
                try:
                    poll_commands(config_path, control=control)
                except Exception:  # ne jamais interrompre la surveillance
                    log.exception("Erreur pendant le traitement des commandes Discord.")
                if control.get("capture_done"):
                    last_capture = float(
                        control.get("capture_monotonic", time.monotonic())
                    )
                    next_remaining = max(
                        0.0, last_capture + interval * 60 - time.monotonic()
                    )
                    next_at = datetime.now().astimezone() + timedelta(
                        seconds=next_remaining
                    )
                    log.info(
                        "Prochaine capture automatique à %s (dans %.1f min).",
                        next_at.strftime("%H:%M:%S"),
                        next_remaining / 60.0,
                    )
                updated = load_config(config_path)
                new_interval = max(
                    float(updated.get("poll_interval_minutes", 15)), 0.1
                )
                if new_interval != interval:
                    interval = new_interval
                    next_at = datetime.now().astimezone() + timedelta(
                        seconds=max(0.0, last_capture + interval * 60 - time.monotonic())
                    )
                    log.info(
                        "Intervalle de capture modifié : %g min ; prochaine capture à %s.",
                        interval,
                        next_at.strftime("%H:%M:%S"),
                    )
    except KeyboardInterrupt:
        print("\nSurveillance arrêtée.")
    finally:
        stop_event.set()
        presence_thread.join(timeout=3)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Console
# ---------------------------------------------------------------------------


def pause() -> None:
    try:
        input("\nAppuyez sur Entrée pour continuer…")
    except (EOFError, KeyboardInterrupt):
        print()
        raise SystemExit(0)


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default not in (None, "") else ""
    try:
        value = input(f"{prompt}{suffix} : ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise SystemExit(0)
    if not value and default is not None:
        return default
    return value


def ask_float(prompt: str, default: float, minimum: float = 0.1) -> float:
    while True:
        raw = ask(prompt, str(default))
        try:
            value = float(raw.replace(",", "."))
        except ValueError:
            print("  Valeur numérique attendue.")
            continue
        if value < minimum:
            print(f"  La valeur doit être supérieure ou égale à {minimum}.")
            continue
        return value


def masked_token(token: str) -> str:
    if not token:
        return "non renseigné"
    if len(token) <= 8:
        return "••••"
    return f"{token[:4]}…{token[-4:]}"


def print_header(config: dict[str, Any]) -> None:
    feeds = config.get("feeds", [])
    active = sum(1 for feed in feeds if feed.get("enabled", True))
    notifier = make_notifier(config)
    discord_state = "configuré" if notifier.configured else "non configuré"
    print()
    print("=" * 62)
    print(f"  {APP_NAME}")
    print("=" * 62)
    print(
        f"  Flux : {active}/{len(feeds)} actif(s)   |   "
        f"Intervalle : {config.get('poll_interval_minutes', 15)} min"
    )
    print(f"  Discord : {discord_state}")
    print("-" * 62)


def menu_feeds(config_path: Path) -> None:
    while True:
        config = load_config(config_path)
        feeds = config.get("feeds", [])
        print("\n--- Flux RSS ---")
        if not feeds:
            print("  (aucun flux)")
        for index, feed in enumerate(feeds, start=1):
            state = "ON " if feed.get("enabled", True) else "OFF"
            person = feed.get("person", feed["name"])
            print(
                f"  {index:>2}. [{state}] {feed['name']} — {person} — {feed['url']}"
            )
        print("\n  1. Ajouter un flux")
        print("  2. Supprimer un flux")
        print("  3. Activer / désactiver un flux")
        print("  0. Retour")
        choice = ask("Votre choix", "0")
        if choice == "0":
            return
        if choice == "1":
            name = ask("Nom du flux")
            person = ask("Personne associée (pseudo/prénom)", name or None)
            url = ask("URL du flux RSS/Atom")
            if not url.lower().startswith(("http://", "https://")):
                print("  URL invalide : elle doit commencer par http:// ou https://")
                pause()
                continue
            if any(feed["url"] == url for feed in feeds):
                print("  Ce flux existe déjà.")
                pause()
                continue
            feeds.append(
                {
                    "name": name or url,
                    "person": person or name or url,
                    "url": url,
                    "enabled": True,
                }
            )
            config["feeds"] = feeds
            save_config(config_path, config)
            print("  Flux ajouté.")
            pause()
        elif choice == "2":
            if not feeds:
                pause()
                continue
            raw = ask("Numéro du flux à supprimer")
            try:
                position = int(raw) - 1
                feed = feeds[position]
            except (ValueError, IndexError):
                print("  Numéro invalide.")
                pause()
                continue
            if ask(f"Confirmer la suppression de « {feed['name']} » ? (o/N)", "N").lower() != "o":
                continue
            feeds.pop(position)
            config["feeds"] = feeds
            save_config(config_path, config)
            print("  Flux supprimé.")
            pause()
        elif choice == "3":
            if not feeds:
                pause()
                continue
            raw = ask("Numéro du flux à basculer")
            try:
                feed = feeds[int(raw) - 1]
            except (ValueError, IndexError):
                print("  Numéro invalide.")
                pause()
                continue
            feed["enabled"] = not feed.get("enabled", True)
            config["feeds"] = feeds
            save_config(config_path, config)
            print(f"  « {feed['name']} » est maintenant {'actif' if feed['enabled'] else 'inactif'}.")
            pause()


def menu_discord(config_path: Path) -> None:
    while True:
        config = load_config(config_path)
        discord = config.get("discord", {})
        token = str(discord.get("bot_token", ""))
        channel = str(discord.get("channel_id", ""))
        test_channel = str(discord.get("test_channel_id", ""))
        print("\n--- Configuration Discord ---")
        print(f"  Token du bot    : {masked_token(token)}")
        print(f"  Channel ID      : {channel or 'non renseigné'}")
        print(
            "  Channel de test : "
            f"{test_channel or 'aucun (les aperçus vont dans le channel principal)'}"
        )
        print("\n  1. Modifier le token du bot")
        print("  2. Modifier l'ID du channel")
        print("  3. Modifier l'ID du channel de test (aperçus)")
        print("  4. Envoyer un message de test")
        print("  0. Retour")
        choice = ask("Votre choix", "0")
        if choice == "0":
            return
        if choice == "1":
            try:
                new_token = getpass.getpass("Nouveau token (vide pour conserver) : ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            if new_token:
                discord["bot_token"] = new_token
                config["discord"] = discord
                save_config(config_path, config)
                print("  Token enregistré.")
            else:
                print("  Token inchangé.")
            pause()
        elif choice == "2":
            new_channel = ask("Nouvel ID de channel (vide pour conserver)")
            if new_channel:
                if not new_channel.isdigit():
                    print("  Un ID de channel Discord est un nombre.")
                    pause()
                    continue
                discord["channel_id"] = new_channel
                config["discord"] = discord
                save_config(config_path, config)
                print("  Channel enregistré.")
            else:
                print("  Channel inchangé.")
            pause()
        elif choice == "3":
            new_test = ask(
                "ID du channel de test (vide pour conserver, '-' pour désactiver)"
            )
            if new_test:
                if new_test in ("-", "0", "aucun"):
                    discord["test_channel_id"] = ""
                    config["discord"] = discord
                    save_config(config_path, config)
                    print("  Channel de test désactivé.")
                elif not new_test.isdigit():
                    print("  Un ID de channel Discord est un nombre.")
                else:
                    discord["test_channel_id"] = new_test
                    config["discord"] = discord
                    save_config(config_path, config)
                    print("  Channel de test enregistré.")
            else:
                print("  Channel de test inchangé.")
            pause()
        elif choice == "4":
            notifier = make_notifier(config)
            if not notifier.configured:
                print("  Configurez d'abord le token et le channel.")
            else:
                print("  Envoi du message de test…")
                if notifier.send_test():
                    print("  Message envoyé.")
                else:
                    print("  Échec : consultez les messages ci-dessus.")
            pause()


def menu_interval(config_path: Path) -> None:
    config = load_config(config_path)
    current = float(config.get("poll_interval_minutes", 15))
    value = ask_float("Intervalle entre deux captures (minutes)", current)
    config["poll_interval_minutes"] = value
    save_config(config_path, config)
    print(f"  Intervalle enregistré : {value} min.")


def menu_state(config_path: Path) -> None:
    config = load_config(config_path)
    state_path = resolve_path(config.get("state_file", "state.json"), config_path)
    state = load_state(state_path)
    print("\n--- État des captures ---")
    print(f"  Fichier d'état : {state_path}")
    feeds = config.get("feeds", [])
    if not feeds:
        print("  (aucun flux)")
    for feed in feeds:
        data = state.get("feeds", {}).get(feed["url"], {})
        initialized = "oui" if data.get("initialized") else "non"
        seen = len(data.get("seen", []))
        print(f"\n  {feed['name']} ({'actif' if feed.get('enabled', True) else 'inactif'})")
        print(f"    URL           : {feed['url']}")
        print(f"    Initialisé    : {initialized}")
        print(f"    Éléments vus  : {seen}")
        print(f"    Dernière vérif: {data.get('last_check', 'jamais')}")
        print(f"    Dernier succès: {data.get('last_success', 'jamais')}")
        if data.get("last_error"):
            print(f"    Dernière erreur: {data['last_error']}")
    pause()


def main_menu(config_path: Path) -> None:
    while True:
        config = load_config(config_path)
        print_header(config)
        print("  1. Capturer les flux maintenant")
        print("  2. Démarrer la surveillance automatique")
        print("  3. Gérer les flux RSS")
        print("  4. Configurer Discord")
        print("  5. Modifier l'intervalle")
        print("  6. Afficher l'état des captures")
        print("  7. Envoyer un message de test Discord")
        print("  8. Tester l'apparence des embeds (renvoyer des éléments déjà vus)")
        print("  0. Quitter")
        choice = ask("Votre choix", "0")

        if choice == "0":
            print("Au revoir.")
            return
        if choice == "1":
            state_path = resolve_path(config.get("state_file", "state.json"), config_path)
            state = load_state(state_path)
            notifier = make_notifier(config)
            if not notifier.configured:
                print("\n  Attention : Discord n'est pas configuré. Les nouveautés seront")
                print("  conservées et renvoyées après configuration.")
            print()
            sent, errors = capture_once(config, state, state_path, notifier)
            print(f"\n  Capture terminée : {sent} élément(s) envoyé(s), {errors} flux en erreur.")
            pause()
        elif choice == "2":
            watch_loop(config_path)
            pause()
        elif choice == "3":
            menu_feeds(config_path)
        elif choice == "4":
            menu_discord(config_path)
        elif choice == "5":
            menu_interval(config_path)
            pause()
        elif choice == "6":
            menu_state(config_path)
        elif choice == "7":
            notifier = make_notifier(config)
            if not notifier.configured:
                print("  Configurez d'abord le token et le channel (menu 4).")
            elif notifier.send_test():
                print("  Message de test envoyé.")
            else:
                print("  Échec de l'envoi : consultez les messages ci-dessus.")
            pause()
        elif choice == "8":
            count = int(
                ask_float("Nombre d'éléments récents à renvoyer par flux", 3, minimum=1)
            )
            notifier = make_notifier(config, preview=True)
            if not notifier.configured:
                print("  Discord n'est pas configuré (menu 4).")
            else:
                print("\n  Mode test : l'état des captures n'est pas modifié.")
                sent, errors = preview_send(config, notifier, count)
                print(
                    f"\n  Aperçu terminé : {sent} élément(s) envoyé(s), "
                    f"{errors} erreur(s)."
                )
            pause()


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Surveille des flux RSS/Atom et envoie les nouveautés sur Discord."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Fichier de configuration (défaut : {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument("--once", action="store_true", help="capturer une fois puis quitter")
    parser.add_argument("--daemon", action="store_true", help="surveiller en continu")
    parser.add_argument(
        "--add-feed",
        nargs="+",
        metavar="VALEUR",
        help="ajouter un flux : --add-feed NOM URL [PERSONNE]",
    )
    parser.add_argument("--list-feeds", action="store_true", help="lister les flux")
    parser.add_argument(
        "--poll-commands",
        action="store_true",
        help="lire et traiter une fois les commandes !rss du channel",
    )
    parser.add_argument(
        "--test-discord", action="store_true", help="envoyer un message de test"
    )
    parser.add_argument(
        "--preview",
        nargs="?",
        type=int,
        const=3,
        metavar="N",
        help=(
            "mode test : renvoyer les N éléments les plus récents par flux "
            "sans modifier l'état (défaut : 3)"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path: Path = args.config.expanduser().resolve()
    config = load_config(config_path)

    log_file_value = str(config.get("log_file", "") or "")
    log_file = resolve_path(log_file_value, config_path) if log_file_value else None
    setup_logging(log_file)

    if args.add_feed:
        if len(args.add_feed) not in (2, 3):
            print("Usage : --add-feed NOM URL [PERSONNE]", file=sys.stderr)
            return 2
        name, url = args.add_feed[0], args.add_feed[1]
        person = args.add_feed[2] if len(args.add_feed) == 3 else name
        if not url.lower().startswith(("http://", "https://")):
            print("URL invalide : elle doit commencer par http:// ou https://", file=sys.stderr)
            return 2
        feeds = config.get("feeds", [])
        if any(feed["url"] == url for feed in feeds):
            print("Ce flux existe déjà.", file=sys.stderr)
            return 2
        feeds.append(
            {
                "name": name or url,
                "person": person or name or url,
                "url": url,
                "enabled": True,
            }
        )
        config["feeds"] = feeds
        save_config(config_path, config)
        print(f"Flux ajouté : {name} ({person}) — {url}")
        return 0

    if args.list_feeds:
        feeds = config.get("feeds", [])
        if not feeds:
            print("Aucun flux configuré.")
        for index, feed in enumerate(feeds, start=1):
            state = "ON " if feed.get("enabled", True) else "OFF"
            person = feed.get("person", feed["name"])
            print(f"{index:>2}. [{state}] {feed['name']} ({person}) — {feed['url']}")
        return 0

    notifier = make_notifier(config)

    if args.test_discord:
        if not notifier.configured:
            print("Discord n'est pas configuré (token ou channel_id).", file=sys.stderr)
            return 2
        return 0 if notifier.send_test() else 1

    if args.poll_commands:
        handled = poll_commands(config_path, notifier)
        print(f"Commandes Discord traitées : {handled}.")
        return 0

    if args.preview is not None:
        if args.preview < 1:
            print("Le nombre d'éléments doit être au moins 1.", file=sys.stderr)
            return 2
        preview_notifier = make_notifier(config, preview=True)
        if not preview_notifier.configured:
            print("Discord n'est pas configuré (token ou channel_id).", file=sys.stderr)
            return 2
        sent, errors = preview_send(config, preview_notifier, args.preview)
        print(f"Aperçu terminé : {sent} élément(s) envoyé(s), {errors} erreur(s).")
        return 0 if errors == 0 else 1

    if args.once:
        state_path = resolve_path(config.get("state_file", "state.json"), config_path)
        state = load_state(state_path)
        sent, errors = capture_once(config, state, state_path, notifier)
        print(f"Capture terminée : {sent} élément(s) envoyé(s), {errors} flux en erreur.")
        return 0 if errors == 0 else 1

    if args.daemon:
        watch_loop(config_path)
        return 0

    try:
        main_menu(config_path)
    except KeyboardInterrupt:
        print("\nAu revoir.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
