"""
The daily publishing cap and its counter, shared by the bot and publish_from_urls.py.

Both write the same file (daily_publish_count.json: {"YYYY-MM-DD": {"ru": 2, "en": 1}}),
so a manual batch counts against the same ceiling as the bot's own uploads instead
of bypassing it. Writes are atomic and re-read the file first, so a run of the CLI
beside the running bot does not wipe the bot's counts.
"""

import json
import os
from datetime import datetime
from pathlib import Path

DAILY_VIDEO_CAP = 3                                   # videos per channel (language) per day
DAILY_PUBLISH_COUNT_FILE = Path("daily_publish_count.json")
PUBLISHED_URLS_FILE = Path("published_urls.json")     # URLs the CLI has already published


def today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write(path: Path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def publishes_today(lang: str, path: Path = None) -> int:
    return (_read(path or DAILY_PUBLISH_COUNT_FILE, {}).get(today_key(), {}) or {}).get(lang, 0)


def record_publish(lang: str, path: Path = None):
    path = path or DAILY_PUBLISH_COUNT_FILE
    counts = _read(path, {})
    day = counts.setdefault(today_key(), {})
    day[lang] = day.get(lang, 0) + 1
    for old in sorted(counts)[:-30]:
        del counts[old]
    _write(path, counts)


def already_published(url: str, path: Path = None) -> bool:
    return url in _read(path or PUBLISHED_URLS_FILE, {})


def mark_published(url: str, path: Path = None):
    path = path or PUBLISHED_URLS_FILE
    done = _read(path, {})
    done[url] = datetime.now().isoformat(timespec="seconds")
    _write(path, done)
