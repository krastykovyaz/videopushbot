"""
NotebookLM Clone — Telethon userbot
Принимает PDF в личку, автоматически определяет тему и язык(и),
генерирует видео и публикует его на YouTube/VK без ручных шагов.
"""

import asyncio
import json
import os
import re
import hashlib
import shutil
import logging
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlparse

from dotenv import load_dotenv
from telethon import TelegramClient, events, helpers as tl_helpers
from telethon.tl.functions.channels import JoinChannelRequest

import config_en
import config_ru2
from common.gemini_client import GeminiContentGenerator, append_footer, subscribe_link
from common.metadata import load_script_title_and_points
from common.patreon_post import format_patreon_post
from common import rutube_outbox
from common.story_mode import is_story
from common.djvu import DjvuError, djvu_to_pdf
from common.ebook import (
    EbookError, article_to_pdf, ebook_articles, ebook_kind, ebook_to_pdf, is_collection, pick_articles,
)
from common.pdf_source import download_pdf, is_suitable_pdf_url, get_pdf_change_marker
from common.vk_uploader import VKUploader
from common.webpage_extract import (
    extract_webpage, find_article_links, find_ru_auto_links, extract_page_title,
    find_quarterly_digest_candidates,
)
from common.youtube_uploader import YouTubeUploader
from pipeline.step01_extract import extract_pdf
from queue_worker import JobQueue, Job

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("bot")

# ── Конфиг ──────────────────────────────────────────────────────────────────
OWNER_ID = 8591956842
# Companion channels posting the SAME daily papers in different languages —
# each triggers generation of ONLY its own language (not both), since they
# cover the same paper and would otherwise duplicate every upload.
ARXIV_CHANNEL_EN = "arxivpaper"
ARXIV_CHANNEL_RU = "arxivpaperu"
# Digest posts ("Top N papers of the Week/Month") re-list papers already
# covered by earlier daily posts. Tracked per-language (not globally) — RU
# and EN each need their own video for the same paper, only reprocessing
# within the SAME language should be prevented.
PROCESSED_ARXIV_FILE = Path("processed_arxiv_papers.json")
# Catch-up after a long outage replays every channel post from the gap. Papers
# older than this are not worth a video any more, and one job per missed post
# would flood the queue (and the Gemini quota) in one go.
ARXIV_MAX_POST_AGE_HOURS = 72

# Daily crypto-newsletter check: new articles get BOTH ru+en videos (this
# content is never automotive, so the usual ru-only exception never applies).
COINDESK_NEWSLETTERS = [
    "https://www.coindesk.com/newsletters/crypto-long-short",
    "https://www.coindesk.com/newsletters/state-of-crypto",
]
COINDESK_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
PROCESSED_COINDESK_FILE = Path("processed_coindesk_articles.json")

# Besides the group's video section, every RU video is also posted on the wall of its group.
VK_WALL_POSTS_ENABLED = os.getenv("VK_WALL_POSTS", "1") != "0"

# Daily RU auto-news pick: one story a day, chosen by Gemini from fresh
# candidates across za rulem / kolesa.ru / autonews.ru. RU-only, always
# routed to Auto Detail (matches the existing automotive routing rule).
RU_AUTO_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
PROCESSED_RU_AUTO_FILE = Path("processed_ru_auto_stories.json")

# Quarterly all-countries car-import digest ("итоги квартала"): rare,
# event-driven articles, so checked every few days rather than daily —
# frequent enough to catch one within a few days of publication.
QUARTERLY_DIGEST_CHECK_INTERVAL_SECONDS = 3 * 24 * 60 * 60
PROCESSED_QUARTERLY_DIGEST_FILE = Path("processed_quarterly_digests.json")

# Weekly JPMorgan Asset Management market brief: a stable URL whose PDF is
# replaced in place each week (not a new URL per report like the other
# sources), so dedup compares an ETag/Last-Modified marker instead of a URL.
# Finance content, never automotive, so it always gets both ru+en videos.
JPMORGAN_WEEKLY_BRIEF_URL = (
    "https://am.jpmorgan.com/content/dam/jpm-am-aem/emea/regional/en/insights/"
    "market-insights/the-weekly-brief/mi-weekly-market-brief-en.pdf"
)
JPMORGAN_CHECK_INTERVAL_SECONDS = 24 * 60 * 60
PROCESSED_JPMORGAN_FILE = Path("processed_jpmorgan_brief.json")

# Hard cap on how many videos actually get uploaded per channel per day —
# protects against bursts (e.g. several auto-sources catching up on a
# backlog at once after downtime) flooding a channel in a short window.
# Applies to every source, manual PDFs included.
from common.publish_state import (
    DAILY_VIDEO_CAP, DAILY_PUBLISH_COUNT_FILE, MIN_GAP_HOURS, next_slot, record_upload, slot_open,
)

API_ID       = int(config_ru2._required("API_ID"))
API_HASH     = os.getenv("API_HASH")
PHONE_NUMBER = os.getenv("PHONE_NUMBER")
WORKSPACE    = Path(os.getenv("WORKSPACE_DIR", "./workspace"))
DEFAULT_LANG = os.getenv("DEFAULT_LANG", "ru")
MAX_WORKERS  = int(os.getenv("MAX_WORKERS", 1))

_raw = os.getenv("ALLOWED_USERS", "").strip()
ALLOWED_USERS = set(int(x) for x in _raw.split(",") if x) if _raw else None

WORKSPACE.mkdir(parents=True, exist_ok=True)

# ── Клиент и очередь ────────────────────────────────────────────────────────
# catch_up=True: messages that arrived while the bot was down (server outage,
# restart) are delivered on the next start instead of being lost.
client    = TelegramClient("notebooklm_session", API_ID, API_HASH, catch_up=True)
job_queue = JobQueue(max_workers=MAX_WORKERS)

def _atomic_write(path: Path, text: str):
    """Write-then-rename: a crash or full disk mid-write must not leave a
    truncated state file, which the loaders would silently treat as empty
    (losing the deferred backlog, or re-processing already-published items)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


HANDLED_MESSAGES_FILE = Path("handled_messages.json")
HANDLED_MESSAGES_KEEP = 500
handled_messages: list = []          # ["chat_id:msg_id", ...], oldest first


def _load_handled_messages() -> list:
    if HANDLED_MESSAGES_FILE.exists():
        try:
            return [str(x) for x in json.loads(HANDLED_MESSAGES_FILE.read_text())][-HANDLED_MESSAGES_KEEP:]
        except Exception as e:
            log.warning(f"handled_messages.json: не удалось прочитать ({e}), начинаю с пустого")
    return []


def claim_message(chat_id, msg_id) -> bool:
    """True the first time a message is seen. Catch-up after a crash can replay
    a message the bot already handled (the session's update state is only saved
    on a clean disconnect), so every incoming message is claimed before it runs."""
    key = f"{chat_id}:{msg_id}"
    if key in handled_messages:
        return False
    handled_messages.append(key)
    del handled_messages[:-HANDLED_MESSAGES_KEEP]
    _atomic_write(HANDLED_MESSAGES_FILE, json.dumps(handled_messages))
    return True


def _load_processed_arxiv() -> dict:
    if PROCESSED_ARXIV_FILE.exists():
        try:
            data = json.loads(PROCESSED_ARXIV_FILE.read_text())
            return {"en": set(data.get("en", [])), "ru": set(data.get("ru", []))}
        except Exception as e:
            log.warning(f"processed_arxiv_papers.json: не удалось прочитать ({e}), начинаю с пустого")
    return {"en": set(), "ru": set()}


def _save_processed_arxiv():
    _atomic_write(PROCESSED_ARXIV_FILE, json.dumps({
        "en": sorted(processed_arxiv_ids["en"]),
        "ru": sorted(processed_arxiv_ids["ru"]),
    }, indent=2))


def _load_processed_coindesk() -> set:
    if PROCESSED_COINDESK_FILE.exists():
        try:
            return set(json.loads(PROCESSED_COINDESK_FILE.read_text()))
        except Exception as e:
            log.warning(f"processed_coindesk_articles.json: не удалось прочитать ({e}), начинаю с пустого")
    return set()


def _save_processed_coindesk():
    _atomic_write(PROCESSED_COINDESK_FILE, json.dumps(sorted(processed_coindesk_urls), indent=2))


def _load_processed_ru_auto() -> set:
    if PROCESSED_RU_AUTO_FILE.exists():
        try:
            return set(json.loads(PROCESSED_RU_AUTO_FILE.read_text()))
        except Exception as e:
            log.warning(f"processed_ru_auto_stories.json: не удалось прочитать ({e}), начинаю с пустого")
    return set()


def _save_processed_ru_auto():
    _atomic_write(PROCESSED_RU_AUTO_FILE, json.dumps(sorted(processed_ru_auto_urls), indent=2))


def _load_processed_quarterly_digest() -> set:
    if PROCESSED_QUARTERLY_DIGEST_FILE.exists():
        try:
            return set(json.loads(PROCESSED_QUARTERLY_DIGEST_FILE.read_text()))
        except Exception as e:
            log.warning(f"processed_quarterly_digests.json: не удалось прочитать ({e}), начинаю с пустого")
    return set()


def _save_processed_quarterly_digest():
    _atomic_write(PROCESSED_QUARTERLY_DIGEST_FILE, json.dumps(sorted(processed_quarterly_digest_urls), indent=2))


def _load_processed_jpmorgan() -> dict:
    if PROCESSED_JPMORGAN_FILE.exists():
        try:
            return json.loads(PROCESSED_JPMORGAN_FILE.read_text())
        except Exception as e:
            log.warning(f"processed_jpmorgan_brief.json: не удалось прочитать ({e}), начинаю с пустого")
    return {"marker": None, "sha256": None}


def _save_processed_jpmorgan():
    _atomic_write(PROCESSED_JPMORGAN_FILE, json.dumps(processed_jpmorgan_state, indent=2))


def _load_daily_publish_count() -> dict:
    if DAILY_PUBLISH_COUNT_FILE.exists():
        try:
            return json.loads(DAILY_PUBLISH_COUNT_FILE.read_text())
        except Exception as e:
            log.warning(f"daily_publish_count.json: не удалось прочитать ({e}), начинаю с пустого")
    return {}


def _save_daily_publish_count():
    _atomic_write(DAILY_PUBLISH_COUNT_FILE, json.dumps(daily_publish_count, indent=2))


def _today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _publishes_today(lang: str) -> int:
    return daily_publish_count.get(_today_key(), {}).get(lang, 0)


def _record_publish(lang: str):
    day = daily_publish_count.setdefault(_today_key(), {})
    day[lang] = day.get(lang, 0) + 1
    for old_key in sorted(daily_publish_count)[:-30]:
        del daily_publish_count[old_key]
    _save_daily_publish_count()


# Videos that were fully rendered but couldn't publish because the daily cap
# was already hit — retried automatically by _flush_deferred_publishes()
# instead of relying on the owner remembering to run /retry.
DEFERRED_PUBLISH_FILE = Path("deferred_publishes.json")
DEFERRED_FLUSH_INTERVAL_SECONDS = 30 * 60
DEFERRED_FIRST_FLUSH_SECONDS = 60       # after a (re)start, look at the backlog soon, not in 30 minutes
flush_wakeup = asyncio.Event()          # set to run the retry loop right now


def _load_deferred_publishes() -> list:
    if DEFERRED_PUBLISH_FILE.exists():
        try:
            return json.loads(DEFERRED_PUBLISH_FILE.read_text())
        except Exception as e:
            log.warning(f"deferred_publishes.json: не удалось прочитать ({e}), начинаю с пустого")
    return []


def _save_deferred_publishes():
    _atomic_write(DEFERRED_PUBLISH_FILE, json.dumps(deferred_publishes, indent=2))


# When each periodic checker last ran. Without this every restart/deploy ran
# all of them immediately, so each restart produced an extra "story of the day".
CHECKER_STATE_FILE = Path("checker_last_run.json")


def _load_checker_state() -> dict:
    if CHECKER_STATE_FILE.exists():
        try:
            return json.loads(CHECKER_STATE_FILE.read_text())
        except Exception as e:
            log.warning(f"checker_last_run.json: не удалось прочитать ({e}), начинаю с пустого")
    return {}


async def _wait_until_due(name: str, interval: int):
    remaining = interval - (time.time() - checker_last_run.get(name, 0))
    if remaining > 0:
        await asyncio.sleep(remaining)


def _mark_checked(name: str):
    checker_last_run[name] = time.time()
    _atomic_write(CHECKER_STATE_FILE, json.dumps(checker_last_run, indent=2))


# Jobs that are queued or rendering, saved so a restart (deploy, crash, outage) does
# not lose them: the in-memory queue is rebuilt from this file at startup.
PENDING_JOBS_FILE = Path("pending_jobs.json")
MAX_JOB_STARTS = 2          # a job that began this many times without finishing is not restored again


def _load_pending_jobs() -> dict:
    if PENDING_JOBS_FILE.exists():
        try:
            data = json.loads(PENDING_JOBS_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except Exception as e:
            log.warning(f"pending_jobs.json: не удалось прочитать ({e}), начинаю с пустого")
    return {}


def _save_pending_jobs():
    _atomic_write(PENDING_JOBS_FILE, json.dumps(pending_jobs, ensure_ascii=False, indent=2))


def _remember_job(job: "Job", webpage: bool, starts: int = 0):
    base = job.job_dir.parent.name
    pending_jobs[job.job_id] = {
        "job_id": job.job_id, "base_job_id": base, "user_id": job.user_id, "chat_id": job.chat_id,
        "lang": job.lang, "job_dir": str(job.job_dir), "pdf_path": str(job.pdf_path), "webpage": webpage,
        "category": job_category.get(base), "channel_description": job_channel_description.get(base),
        "source": job_source.get(base), "starts": starts,
    }
    _save_pending_jobs()


def _job_started(job: "Job"):
    entry = pending_jobs.get(job.job_id)
    if entry is not None:
        entry["starts"] = entry.get("starts", 0) + 1
        _save_pending_jobs()


def _forget_job(job_id: str):
    if pending_jobs.pop(job_id, None) is not None:
        _save_pending_jobs()


pending_jobs: dict[str, dict] = {}     # job_id -> entry; filled from disk by _restore_pending_jobs()
checker_last_run = _load_checker_state()
handled_messages = _load_handled_messages()
processed_coindesk_urls = _load_processed_coindesk()
processed_ru_auto_urls  = _load_processed_ru_auto()
processed_quarterly_digest_urls = _load_processed_quarterly_digest()
processed_jpmorgan_state = _load_processed_jpmorgan()   # {"marker": "<etag>|<last-modified>" | None}
daily_publish_count = _load_daily_publish_count()   # {"YYYY-MM-DD": {"ru": N, "en": N}}
deferred_publishes  = _load_deferred_publishes()    # [{chat_id, user_id, base_job_id, lang, category, video_path, thumb_path, vk_only}]

# Dedup for an auto-source is only committed once its job actually renders
# successfully (in on_job_done), not the moment it's enqueued — otherwise a
# TTS/render failure marks the item "done" forever with no retry path.
# base_job_id -> zero-arg callable that commits that source's dedup state
# (add-to-set-and-save for URL-based sources, overwrite-and-save for a
# single-slot source like JPMorgan's always-same-URL weekly brief).
job_dedup_pending: dict[str, Callable[[], None]] = {}
# Source items whose job is queued or rendering. Dedup is only committed after
# a successful render, so without this a checker that fires again while the
# job is still in the queue would enqueue the same article a second time.
in_flight_items: set[str] = set()
job_in_flight: dict[str, str] = {}     # base_job_id -> its source item
job_langs_left: dict[str, int] = {}    # base_job_id -> languages still queued/rendering


job_source: dict[str, dict] = {}       # base_job_id -> where the job came from, as plain data


def _source_item_and_commit(source: dict) -> tuple[str, Callable[[], None]]:
    """(in-flight item, dedup commit) for a source description. The description is
    plain data, so a queued job saved to disk can get both back after a restart."""
    kind = source["type"]
    if kind == "arxiv":
        lang, arxiv_id = source["lang"], source["arxiv_id"]
        return f"arxiv:{lang}:{arxiv_id}", _dedup_commit(processed_arxiv_ids[lang], arxiv_id, _save_processed_arxiv)
    if kind == "coindesk":
        return source["url"], _dedup_commit(processed_coindesk_urls, source["url"], _save_processed_coindesk)
    if kind == "ru_auto":
        return source["url"], _dedup_commit(processed_ru_auto_urls, source["url"], _save_processed_ru_auto)
    if kind == "quarterly":
        return source["url"], _dedup_commit(
            processed_quarterly_digest_urls, source["url"], _save_processed_quarterly_digest)
    if kind == "jpmorgan":
        def _commit():
            processed_jpmorgan_state["marker"] = source["marker"]
            processed_jpmorgan_state["sha256"] = source["sha256"]
            _save_processed_jpmorgan()
        return JPMORGAN_WEEKLY_BRIEF_URL, _commit
    raise ValueError(f"unknown job source: {kind}")


def _track_source_item(job_id: str, item: str, commit: Callable[[], None]):
    job_dedup_pending[job_id] = commit
    job_in_flight[job_id] = item
    in_flight_items.add(item)


def _track_source(job_id: str, source: dict):
    item, commit = _source_item_and_commit(source)
    job_source[job_id] = source
    _track_source_item(job_id, item, commit)


def _untrack_job(job_id: str):
    """Forget a job's bookkeeping once all its languages are done (or it never
    got queued). An uncommitted dedup entry is dropped on purpose: if every
    language failed, the item must stay eligible for the next check."""
    job_langs_left.pop(job_id, None)
    job_dedup_pending.pop(job_id, None)
    job_source.pop(job_id, None)
    item = job_in_flight.pop(job_id, None)
    if item:
        in_flight_items.discard(item)
    job_category.pop(job_id, None)
    job_channel_description.pop(job_id, None)


def _dedup_commit(item_set: set, item: str, save_fn: Callable[[], None]) -> Callable[[], None]:
    """Binds item_set/item/save_fn as this call's own values (not a shared
    loop variable) so a commit registered inside a loop — e.g. one per arxiv
    paper — fires for the paper it was actually created for."""
    def _commit():
        item_set.add(item)
        save_fn()
    return _commit


processed_arxiv_ids = _load_processed_arxiv()  # persists across restarts

AUTOMOTIVE_CATEGORY = "Auto Detail"
# A vertical teaser of the episode goes to the VK community as a clip, with the
# link to the full video in its description. Only for these categories, RU only.
VK_SHORTS_ENABLED = os.getenv("VK_SHORTS_ENABLED", "1") != "0"
VK_SHORTS_DAILY_CAP = int(os.getenv("VK_SHORTS_DAILY_CAP", "2"))
VK_SHORTS_CATEGORIES = {AUTOMOTIVE_CATEGORY}
VK_SHORT_TIMEOUT_SECONDS = 15 * 60
job_category: dict[str, str] = {}      # base_job_id (timestamp) → classified category
# base_job_id → description text lifted straight from an arxiv channel post,
# used instead of a fresh Gemini-generated one when the job came from there.
job_channel_description: dict[str, str] = {}
last_pdf: dict[int, tuple] = {}        # user_id → (pdf_path, job_dir, category) of the MOST RECENT PDF, for /retry
last_base_job_id: dict[int, str] = {}  # user_id → base_job_id of the MOST RECENT PDF, for /retry
last_web_source: dict[int, tuple] = {}  # user_id → (source dict, category) of the MOST RECENT web-page job, for /retry
# f"{base_job_id}:{lang}" → {video_path, thumb_path, title, description, category, youtube, vk}
# Keyed per-PDF (not just per-user!) so results from different PDFs sent by the same
# user never get mixed up — e.g. video #2's YouTube upload getting skipped because
# video #1's "already published" flag was sitting in the same slot.
last_result: dict[str, dict] = {}
pending_oauth: dict[int, str] = {}  # user_id → lang ("ru"/"en"), awaiting a pasted auth code

# ── Gemini / публикация ─────────────────────────────────────────────────────
gemini_ru = GeminiContentGenerator(config_ru2.CONFIG["gemini"]["api_key"], config_ru2.CONFIG["gemini"]["model"])
gemini_en = GeminiContentGenerator(config_en.CONFIG["gemini"]["api_key"], config_en.CONFIG["gemini"]["model"])

yt_ru = yt_en = vk_uploader = None

if config_ru2.CONFIG["youtube"]["auto_upload"] and os.path.exists(config_ru2.CONFIG["youtube"]["client_secrets_file"] or ""):
    try:
        yt_ru = YouTubeUploader(
            config_ru2.CONFIG["youtube"]["client_secrets_file"],
            token_file="youtube_token_ru.pickle",
            oauth_ports=(8080, 8081),
            category_id=config_ru2.CONFIG["youtube"]["category_id"],
            privacy_status=config_ru2.CONFIG["youtube"]["privacy_status"],
        )
    except Exception as e:
        log.warning(f"⚠️ YouTube RU uploader не инициализирован: {e}")

if config_en.CONFIG["youtube"]["auto_upload"] and os.path.exists(config_en.CONFIG["youtube"]["client_secrets_file"] or ""):
    try:
        yt_en = YouTubeUploader(
            config_en.CONFIG["youtube"]["client_secrets_file"],
            token_file="youtube_token_en.pickle",
            oauth_ports=(8080, 8081),
            category_id=config_en.CONFIG["youtube"]["category_id"],
            privacy_status=config_en.CONFIG["youtube"]["privacy_status"],
        )
    except Exception as e:
        log.warning(f"⚠️ YouTube EN uploader не инициализирован: {e}")

if config_ru2.CONFIG.get("vk", {}).get("access_token"):
    try:
        vk_uploader = VKUploader(config_ru2.CONFIG["vk"]["access_token"])
    except Exception as e:
        log.warning(f"⚠️ VK uploader не инициализирован: {e}")


# ── Хелперы ─────────────────────────────────────────────────────────────────
def make_progress_tracker(chat_id: int):
    """
    Returns a progress_fn bound to one job: the first call sends a status
    message, every call after that edits the SAME message in place instead
    of sending a new one — so a 6-step pipeline run produces one message
    that updates live, not a dozen separate lines in the chat.
    """
    state = {"message_id": None}

    async def progress(_chat_id: int, text: str):
        if state["message_id"] is None:
            msg = await client.send_message(chat_id, text)
            state["message_id"] = msg.id
            return
        try:
            await client.edit_message(chat_id, state["message_id"], text)
        except Exception as e:
            log.warning(f"progress edit failed ({e}), sending a new message instead")
            msg = await client.send_message(chat_id, text)
            state["message_id"] = msg.id

    return progress


def is_allowed(user_id: int) -> bool:
    if ALLOWED_USERS is None:
        return True
    return user_id in ALLOWED_USERS


# ── Обработчик входящих сообщений ───────────────────────────────────────────
@client.on(events.NewMessage(incoming=True, from_users=[OWNER_ID]))
async def handle_message(event):
    sender  = await event.get_sender()
    user_id = sender.id

    if not is_allowed(user_id):
        await event.reply("⛔ Нет доступа.")
        return

    if not claim_message(event.chat_id, event.id):
        log.info(f"Сообщение {event.chat_id}:{event.id} уже обрабатывалось — пропускаю (повтор после перезапуска)")
        return

    # /start /help
    if event.text and event.text.strip() in ("/start", "/help"):
        await event.reply(
            "👋 Привет! Просто отправь PDF-файл статьи (или книгу в формате EPUB, MOBI, DjVu).\n\n"
            f"Также слежу за @{ARXIV_CHANNEL_EN} (EN) и @{ARXIV_CHANNEL_RU} (RU) — "
            "новый пост там сам скачивает PDF и запускает генерацию на своём языке.\n\n"
            "Дальше всё автоматически:\n"
            "🏷 Определяю тему\n"
            "🌍 Авто-детейлинг → только RU (VK+YouTube-RU); остальное → RU+EN\n"
            "🎬 Генерирую видео с озвучкой\n"
            "📤 Публикую на YouTube/VK (приватно, как в конфиге)\n\n"
            "Команды:\n"
            "/status — позиция в очереди\n"
            "/retry ru | /retry en — повторить генерацию+публикацию языка без дублей\n"
            "/retry vk — повторить только публикацию в VK (без пересборки видео)\n"
            "/publish_all — показать очередь публикации; /publish_all ok — опубликовать всё сразу\n"
            "/youtube_auth ru | /youtube_auth en — переавторизовать YouTube, если токен истёк "
            "(работает без браузера на сервере)"
        )
        return

    # /status
    if event.text and event.text.strip() == "/status":
        pos = job_queue.position(user_id)
        if pos == 0:
            await event.reply("✅ Нет активных задач.")
        else:
            await event.reply(f"⏳ Ваша задача в очереди: позиция {pos}")
        return

    # /publish_all [ok] — вся очередь публикации сейчас, в обход лимита и паузы
    if event.text and event.text.strip().lower().split()[:1] == ["/publish_all"]:
        args = event.text.strip().lower().split()[1:]
        await _handle_publish_all(event, confirmed=args[:1] in (["ok"], ["да"], ["confirm"]))
        return

    # /retry ru | en | vk
    if event.text and event.text.strip().lower().startswith("/retry"):
        parts = event.text.strip().split()
        target = parts[1].lower() if len(parts) > 1 else ""
        if target not in ("ru", "en", "vk"):
            await event.reply(
                "Использование:\n"
                "/retry ru — повторить RU (генерация+публикация, если ещё не было)\n"
                "/retry en — повторить EN\n"
                "/retry vk — повторить только публикацию последнего RU-видео в VK"
            )
            return
        await _handle_retry(event, user_id, target)
        return

    # /youtube_auth ru | en — переавторизация без браузера на сервере (copy-paste OAuth)
    if event.text and event.text.strip().lower().startswith("/youtube_auth"):
        parts = event.text.strip().split()
        lang = parts[1].lower() if len(parts) > 1 else ""
        if lang not in ("ru", "en"):
            await event.reply("Использование: /youtube_auth ru  или  /youtube_auth en")
            return
        yt = yt_ru if lang == "ru" else yt_en
        if not yt:
            await event.reply(
                f"⚠️ YouTube {lang.upper()} uploader не инициализирован — "
                f"проверь client_secrets_file в конфиге."
            )
            return
        auth_url = yt.start_manual_authorization()
        pending_oauth[user_id] = lang
        await event.reply(
            f"🔑 Открой эту ссылку в ЛЮБОМ браузере (с телефона тоже подойдёт) и войди "
            f"в {lang.upper()}-аккаунт Google:\n\n{auth_url}\n\n"
            f"После согласия браузер попробует открыть localhost и покажет ошибку — "
            f"это нормально. Скопируй ссылку целиком из адресной строки (или просто код "
            f"после code=) и пришли следующим сообщением сюда."
        )
        return

    # Ответ с кодом авторизации (если ждём)
    if event.text and user_id in pending_oauth and not event.text.strip().startswith("/"):
        lang = pending_oauth.pop(user_id)
        yt = yt_ru if lang == "ru" else yt_en
        try:
            yt.complete_manual_authorization(event.text.strip())
            waiting = _retry_deferred_now(lang)
            await event.reply(
                f"✅ YouTube {lang.upper()} авторизован! Токен сохранён."
                + ("\n📊 Доступ к аналитике (время просмотра): есть." if yt.has_analytics else
                   "\n📊 Доступа к аналитике (время просмотра) нет — на экране согласия он не был отмечен "
                   "или в Google Cloud не включён YouTube Analytics API.")
                + (f"\n▶️ Отложенных видео {lang.upper()}: {waiting}. Первое публикуется сейчас, остальные — по очереди: "
                    f"между публикациями в один канал {MIN_GAP_HOURS:g} ч, новых видео не больше {DAILY_VIDEO_CAP} в день." if waiting else ""))
        except Exception as e:
            await event.reply(f"❌ Не удалось завершить авторизацию: {e}\n\nПопробуй /youtube_auth {lang} заново.")
        return

    # PDF файл
    if event.document:
        mime  = event.document.mime_type or ""
        fname = ""
        for attr in event.document.attributes:
            if hasattr(attr, "file_name"):
                fname = attr.file_name or ""

        is_djvu = "djvu" in mime.lower() or fname.lower().endswith((".djvu", ".djv"))
        ebook = ebook_kind(mime, fname)
        if not is_djvu and not ebook and "pdf" not in mime.lower() and not fname.lower().endswith(".pdf"):
            await event.reply("❌ Пожалуйста, отправь PDF-, EPUB-, MOBI- или DjVu-файл.")
            return

        job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")  # microseconds: avoid
        job_dir = WORKSPACE / str(user_id) / job_id            # collisions across PDFs sent seconds apart
        job_dir.mkdir(parents=True, exist_ok=True)

        await event.reply("📥 Получил! Скачиваю " + ("DjVu..." if is_djvu else ebook.upper() + "..." if ebook else "PDF..."))
        pdf_path = job_dir / "input.pdf"
        if ebook:
            book_path = job_dir / f"input.{ebook}"
            await client.download_media(event.document, file=str(book_path))
            try:
                await asyncio.to_thread(ebook_to_pdf, book_path, pdf_path)
                articles = await asyncio.to_thread(ebook_articles, book_path)
            except EbookError as e:
                await event.reply(f"❌ {e}")
                return
            finally:
                book_path.unlink(missing_ok=True)
            # A magazine or a collection of essays: episodes about its best articles,
            # not one episode that skims the whole issue. "целиком" in the caption opts out.
            caption = (event.text or "").lower()
            if is_collection(articles) and not any(w in caption for w in ("целиком", "whole")):
                await _process_book_articles(event, user_id, pdf_path, job_dir, articles, ebook)
                return
            await event.reply(f"🔄 {ebook.upper()} сконвертирован в PDF.")
        elif is_djvu:
            djvu_path = job_dir / "input.djvu"
            await client.download_media(event.document, file=str(djvu_path))
            try:
                await asyncio.to_thread(djvu_to_pdf, djvu_path, pdf_path)
            except DjvuError as e:
                await event.reply(f"❌ {e}")
                return
            finally:
                djvu_path.unlink(missing_ok=True)
            await event.reply("🔄 DjVu сконвертирован в PDF.")
        else:
            await client.download_media(event.document, file=str(pdf_path))
            # A magazine as a PDF: its bookmarks list the articles, and each good one
            # gets its own episode instead of one video skimming the whole issue.
            articles = await asyncio.to_thread(ebook_articles, pdf_path)
            if is_collection(articles) and not any(w in (event.text or "").lower() for w in ("целиком", "whole")):
                await _process_book_articles(event, user_id, pdf_path, job_dir, articles, "pdf")
                return

        await process_pdf(event.chat_id, user_id, pdf_path, job_dir)
        return

    if event.text:
        await event.reply("🤔 Не понял. Отправь PDF-файл или /help")


async def _process_book_articles(event, user_id: int, book_pdf: Path, book_dir: Path, articles: list, kind: str):
    """One job per chosen article of a magazine / collection; each is classified and
    routed on its own (an issue mixes finance, science, cars...)."""
    chosen = await asyncio.to_thread(pick_articles, articles)
    listing = "\n".join(f"{n}. {a['title']}" for n, a in enumerate(chosen, 1))
    await event.reply(
        f"📚 В {kind.upper()} {len(articles)} статей — делаю выпуски по {len(chosen)} самым интересным:\n{listing}\n\n"
        f"Чтобы сделать одно видео по всей книге, пришли файл с подписью «целиком».")
    try:
        for article in chosen:
            job_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            job_dir = WORKSPACE / str(user_id) / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(article_to_pdf, book_pdf, article, job_dir / "input.pdf")
                await process_pdf(event.chat_id, user_id, job_dir / "input.pdf", job_dir)
            except Exception as e:
                log.exception(f"Статья «{article['title'][:60]}» не поставлена в очередь")
                await event.reply(f"❌ «{article['title'][:60]}»: {e}")
    finally:
        shutil.rmtree(book_dir, ignore_errors=True)        # the whole-book PDF is not needed any more


# ── Автослежение за каналами @arxivpaper (EN) и @arxivpaperu (RU) ───────────
@client.on(events.NewMessage(incoming=True, chats=ARXIV_CHANNEL_EN))
async def handle_arxiv_channel_en(event):
    await _process_arxiv_channel_post(event, ARXIV_CHANNEL_EN, forced_langs=["en"])


@client.on(events.NewMessage(incoming=True, chats=ARXIV_CHANNEL_RU))
async def handle_arxiv_channel_ru(event):
    await _process_arxiv_channel_post(event, ARXIV_CHANNEL_RU, forced_langs=["ru"])


def _arxiv_id(url: str) -> str:
    """https://arxiv.org/pdf/2609.11109v1 -> '2609.11109' (version-stripped,
    so a new version of an already-covered paper doesn't count as new)."""
    m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?", url)
    return m.group(1) if m else url


_ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}


def _arxiv_link_kind(url: str) -> str | None:
    """'abs' / 'pdf' for a genuine arxiv.org link, else None."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _ARXIV_HOSTS:
        return None
    if parsed.path.startswith("/abs/"):
        return "abs"
    if parsed.path.startswith("/pdf/"):
        return "pdf"
    return None


def _extract_papers(event) -> list[dict]:
    """
    Returns one {title, pdf_url, arxiv_id} entry per paper in the post — a
    single-paper "Paper of the Day" post has one, a "Top N of the Week/Month"
    digest has several. Pairs each arxiv.org/abs/ link with the very next
    arxiv.org/pdf/ link that shares its arxiv ID (that's the order every
    real post from this channel uses: title link immediately followed by
    its own "pdf" link before the next paper starts).
    """
    # Entity offsets are in UTF-16 code units, not Python string indices — every
    # emoji before an entity (📊, 📄, ...) is a surrogate pair in UTF-16 but a
    # single Python character, silently shifting every later offset. Telethon's
    # own add_surrogate/del_surrogate round-trip is the documented fix.
    raw = tl_helpers.add_surrogate(event.message.message)
    entities = sorted(event.message.entities or [], key=lambda e: e.offset)
    papers = []
    pending_title = pending_id = None
    for entity in entities:
        url = getattr(entity, "url", None)
        if not url:
            continue
        kind = _arxiv_link_kind(url)
        if kind == "abs":
            pending_title = tl_helpers.del_surrogate(raw[entity.offset:entity.offset + entity.length])
            pending_id = _arxiv_id(url)
        elif kind == "pdf" and pending_title and _arxiv_id(url) == pending_id:
            papers.append({"title": pending_title, "pdf_url": url, "arxiv_id": pending_id})
            pending_title = pending_id = None
    return papers


def _extract_channel_description(raw_text: str, title: str) -> str:
    """
    A single-paper "Paper of the Day" post looks like:
        <bold header>
        <title>                          (as a link)
        [RU channel repeats the title again in plain text here]
        <description paragraph>
        📊 <score line>
        📄 <download link>
        🎙️ <discussion link>
    Strips the header/title line(s) and the score+links footer, keeping only
    the description paragraph itself. (Multi-paper digests carry no
    per-paper abstract at all, so this is only called for single-paper posts.)
    """
    body = raw_text.split("\n📊")[0]           # drop the score line + trailing links
    lines = body.split("\n")[1:]               # drop the bold header line
    lines = [l for l in lines if l.strip().lower() != title.strip().lower()]  # drop duplicated title line(s)
    return "\n".join(lines).strip()


async def _process_arxiv_channel_post(event, channel_name: str, forced_langs: list):
    lang_key = forced_langs[0]  # each channel handler passes exactly one language
    posted = event.message.date
    if posted and datetime.now(timezone.utc) - posted > timedelta(hours=ARXIV_MAX_POST_AGE_HOURS):
        log.info(f"@{channel_name} пост {event.message.id}: старше {ARXIV_MAX_POST_AGE_HOURS} ч "
                 f"(догоняем после простоя), пропускаю")
        return
    papers = _extract_papers(event)
    if not papers:
        log.info(f"@{channel_name} пост {event.message.id}: PDF-ссылки не найдены, пропускаю")
        return

    for paper in papers:
        item = f"arxiv:{lang_key}:{paper['arxiv_id']}"
        if paper["arxiv_id"] in processed_arxiv_ids[lang_key] or item in in_flight_items:
            log.info(f"@{channel_name}: {paper['arxiv_id']} уже обработан для {lang_key}, пропускаю")
            continue

        suitable, reason = await asyncio.to_thread(is_suitable_pdf_url, paper["pdf_url"])
        if not suitable:
            log.warning(f"@{channel_name}: {paper['pdf_url']} не подходит ({reason})")
            continue

        # Only single-paper posts carry a real abstract paragraph to reuse.
        channel_description = (
            _extract_channel_description(event.message.message, paper["title"])
            if len(papers) == 1 else None
        )

        job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        job_dir = WORKSPACE / str(OWNER_ID) / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = job_dir / "input.pdf"

        await client.send_message(
            OWNER_ID, f"📄 Новая статья из @{channel_name}: {paper['title']}\nСкачиваю: {paper['pdf_url']}")
        try:
            await asyncio.to_thread(download_pdf, paper["pdf_url"], pdf_path)
        except Exception as e:
            await client.send_message(OWNER_ID, f"❌ Не удалось скачать {paper['pdf_url']}: {e}")
            continue

        _track_source(job_id, {"type": "arxiv", "lang": lang_key, "arxiv_id": paper["arxiv_id"]})

        # A channel post is a one-off live event: if one paper of a digest
        # fails here, the remaining papers must still be processed.
        try:
            await process_pdf(OWNER_ID, OWNER_ID, pdf_path, job_dir,
                               forced_langs=forced_langs, channel_description=channel_description)
        except Exception as e:
            log.exception(f"@{channel_name}: {paper['arxiv_id']} не удалось поставить в очередь")
            if job_id not in job_langs_left:
                _untrack_job(job_id)
            await client.send_message(OWNER_ID, f"❌ {paper['title']}: {e}")


# ── Общая обработка PDF (ручная отправка + каналы) ───────────────────────────
async def process_pdf(chat_id: int, user_id: int, pdf_path: Path, job_dir: Path,
                       forced_langs: list = None, channel_description: str = None):
    job_id = job_dir.name

    await client.send_message(chat_id, "🔎 Определяю тему и куда публиковать...")
    # Text only: classification does not look at pictures, and rendering the
    # figures of a magazine twice (here and again per language) was the slowest
    # and most memory-hungry part of taking in a manual PDF.
    blocks = await asyncio.to_thread(extract_pdf, pdf_path, job_dir / "sample", False)
    sample_text = "\n\n".join(b["text"] for b in blocks[:5])
    category = await asyncio.to_thread(
        gemini_ru.classify_topic, pdf_path.stem, sample_text, list(config_ru2.CONFIG["playlists"].keys()))
    if not category:
        category = "Other"
        log.warning(f"job {job_id}: classification failed, category='Other'")

    # A channel post already knows its own language (forced_langs); only the
    # manual-DM path derives ru/en from topic (automotive -> ru-only).
    langs = forced_langs if forced_langs is not None else (
        ["ru"] if category == AUTOMOTIVE_CATEGORY else ["ru", "en"])
    job_category[job_id] = category
    if channel_description:
        job_channel_description[job_id] = channel_description
    last_pdf[user_id] = (pdf_path, job_dir, category)
    last_base_job_id[user_id] = job_id

    await client.send_message(chat_id, f"🏷 Тема: «{category}» → {'/'.join(l.upper() for l in langs)}")
    await _enqueue_langs(chat_id, user_id, pdf_path, job_dir, langs)


async def _enqueue_langs(chat_id: int, user_id: int, pdf_path: Path, job_dir: Path, langs: list):
    for lang in langs:
        lang_dir = job_dir / lang
        lang_dir.mkdir(parents=True, exist_ok=True)
        lang_pdf = lang_dir / "input.pdf"
        await asyncio.to_thread(shutil.copy2, pdf_path, lang_pdf)

        pos  = job_queue.queue_size() + 1
        flag = "🇷🇺" if lang == "ru" else "🇺🇸"

        if pos > 1:
            await client.send_message(chat_id, f"{flag} [{lang.upper()}] В очереди: позиция {pos}")
        else:
            await client.send_message(chat_id, f"{flag} [{lang.upper()}] Начинаю обработку!")

        job = Job(
            job_id=f"{job_dir.name}_{lang}",
            user_id=user_id,
            chat_id=chat_id,
            pdf_path=lang_pdf,
            job_dir=lang_dir,
            lang=lang,
            progress_fn=make_progress_tracker(chat_id),
            story=is_story(lang, job_category.get(job_dir.name)),
        )
        job_langs_left[job_dir.name] = job_langs_left.get(job_dir.name, 0) + 1
        _remember_job(job, webpage=False)
        await job_queue.enqueue(job)


async def _enqueue_langs_webpage(chat_id: int, user_id: int, blocks: list, job_dir: Path, langs: list):
    """Same as _enqueue_langs, but for a webpage source: no PDF to copy per
    language, the already-extracted blocks (text+images) are shared as-is —
    run_pipeline skips its own extraction step when pre_extracted_blocks is set."""
    # /retry re-renders from last_pdf; a webpage job has no PDF, so a stale
    # entry from an older PDF job must not be re-rendered in its place.
    last_pdf.pop(user_id, None)
    for lang in langs:
        lang_dir = job_dir / lang
        lang_dir.mkdir(parents=True, exist_ok=True)

        pos  = job_queue.queue_size() + 1
        flag = "🇷🇺" if lang == "ru" else "🇺🇸"

        if pos > 1:
            await client.send_message(chat_id, f"{flag} [{lang.upper()}] В очереди: позиция {pos}")
        else:
            await client.send_message(chat_id, f"{flag} [{lang.upper()}] Начинаю обработку!")

        job = Job(
            job_id=f"{job_dir.name}_{lang}",
            user_id=user_id,
            chat_id=chat_id,
            pdf_path=job_dir / "source_url.txt",  # unused: pre_extracted_blocks skips step 1
            job_dir=lang_dir,
            lang=lang,
            progress_fn=make_progress_tracker(chat_id),
            pre_extracted_blocks=blocks,
            story=is_story(lang, job_category.get(job_dir.name)),
        )
        job_langs_left[job_dir.name] = job_langs_left.get(job_dir.name, 0) + 1
        _remember_job(job, webpage=True)
        await job_queue.enqueue(job)


async def _enqueue_tracked_webpage(job_id: str, blocks: list, job_dir: Path, langs: list):
    """Queues a webpage job; if queuing itself fails, the source item must not
    stay marked "in flight" forever."""
    source = job_source.get(job_id)
    if source and source.get("url"):
        last_web_source[OWNER_ID] = (dict(source), job_category.get(job_id))   # for /retry
    try:
        await _enqueue_langs_webpage(OWNER_ID, OWNER_ID, blocks, job_dir, langs)
    except Exception:
        if job_id not in job_langs_left:
            _untrack_job(job_id)
        raise


# ── Ежедневная проверка крипто-рассылок CoinDesk ─────────────────────────────
async def _process_coindesk_article(url: str):
    if url in processed_coindesk_urls or url in in_flight_items:
        return

    job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_dir = WORKSPACE / str(OWNER_ID) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    await client.send_message(OWNER_ID, f"📰 Новая статья CoinDesk, скачиваю: {url}")
    try:
        blocks = await asyncio.to_thread(extract_webpage, url, job_dir)
    except Exception as e:
        await client.send_message(OWNER_ID, f"❌ Не удалось обработать {url}: {e}")
        return

    sample_text = blocks[0]["text"][:3000]
    category = await asyncio.to_thread(
        gemini_ru.classify_topic, url.rsplit("/", 1)[-1], sample_text, list(config_ru2.CONFIG["playlists"].keys()))
    if not category:
        category = "Crypto Ideas"  # sane default given the source
        log.warning(f"coindesk {url}: classification failed, defaulting to 'Crypto Ideas'")

    langs = ["ru"] if category == AUTOMOTIVE_CATEGORY else ["ru", "en"]
    job_category[job_id] = category
    last_base_job_id[OWNER_ID] = job_id

    _track_source(job_id, {"type": "coindesk", "url": url})

    await client.send_message(OWNER_ID, f"🏷 Тема: «{category}» → {'/'.join(l.upper() for l in langs)}")
    await _enqueue_tracked_webpage(job_id, blocks, job_dir, langs)


async def _check_coindesk_newsletters():
    while True:
        await _wait_until_due("coindesk", COINDESK_CHECK_INTERVAL_SECONDS)
        for newsletter_url in COINDESK_NEWSLETTERS:
            try:
                links = await asyncio.to_thread(find_article_links, newsletter_url, 5)
                for link in reversed(links):  # process oldest-of-the-batch first
                    if link not in processed_coindesk_urls:
                        await _process_coindesk_article(link)
            except Exception as e:
                log.error(f"CoinDesk: проверка {newsletter_url} не удалась: {e}")
        _mark_checked("coindesk")


# ── Ежедневный выбор одного авто-сюжета (за рулем / kolesa.ru / autonews.ru) ─
async def _process_ru_auto_story(url: str, title: str):
    if url in processed_ru_auto_urls or url in in_flight_items:
        return

    job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_dir = WORKSPACE / str(OWNER_ID) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    await client.send_message(OWNER_ID, f"🚗 Сюжет дня (авто): {title}\n{url}")
    try:
        blocks = await asyncio.to_thread(extract_webpage, url, job_dir)
    except Exception as e:
        await client.send_message(OWNER_ID, f"❌ Не удалось обработать {url}: {e}")
        return

    # Source is automotive by construction (all 3 sites are auto-only), so no
    # classification call is needed — routes RU-only per the existing rule.
    job_category[job_id] = AUTOMOTIVE_CATEGORY
    last_base_job_id[OWNER_ID] = job_id

    _track_source(job_id, {"type": "ru_auto", "url": url})

    await client.send_message(OWNER_ID, f"🏷 Тема: «{AUTOMOTIVE_CATEGORY}» → RU")
    await _enqueue_tracked_webpage(job_id, blocks, job_dir, ["ru"])


async def _check_ru_auto_daily():
    while True:
        await _wait_until_due("ru_auto", RU_AUTO_CHECK_INTERVAL_SECONDS)
        try:
            links = await asyncio.to_thread(find_ru_auto_links, 5)
            new_links = [l for l in links if l not in processed_ru_auto_urls
                         and l not in processed_quarterly_digest_urls and l not in in_flight_items]

            candidates = []
            for url in new_links:
                try:
                    title = await asyncio.to_thread(extract_page_title, url)
                    candidates.append({"title": title, "url": url})
                except Exception as e:
                    log.warning(f"RU auto: title fetch failed for {url}: {e}")

            if candidates:
                idx = await asyncio.to_thread(gemini_ru.pick_most_interesting, candidates)
                chosen = candidates[idx]
                await _process_ru_auto_story(chosen["url"], chosen["title"])
        except Exception as e:
            log.error(f"RU auto: ежедневная проверка не удалась: {e}")
        _mark_checked("ru_auto")


# ── Квартальный обзор импорта авто по всем странам-партнёрам ─────────────────
async def _process_quarterly_digest(url: str, title: str):
    if url in processed_quarterly_digest_urls or url in in_flight_items:
        return

    job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_dir = WORKSPACE / str(OWNER_ID) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    await client.send_message(OWNER_ID, f"📊 Квартальный обзор импорта авто: {title}\n{url}")
    try:
        blocks = await asyncio.to_thread(extract_webpage, url, job_dir)
    except Exception as e:
        await client.send_message(OWNER_ID, f"❌ Не удалось обработать {url}: {e}")
        return

    job_category[job_id] = AUTOMOTIVE_CATEGORY
    last_base_job_id[OWNER_ID] = job_id

    _track_source(job_id, {"type": "quarterly", "url": url})

    await client.send_message(OWNER_ID, f"🏷 Тема: «{AUTOMOTIVE_CATEGORY}» → RU")
    await _enqueue_tracked_webpage(job_id, blocks, job_dir, ["ru"])


async def _check_quarterly_digest():
    while True:
        await _wait_until_due("quarterly_digest", QUARTERLY_DIGEST_CHECK_INTERVAL_SECONDS)
        try:
            candidates = await asyncio.to_thread(find_quarterly_digest_candidates, 20)
            for c in candidates:
                if c["url"] not in processed_quarterly_digest_urls and c["url"] not in processed_ru_auto_urls:
                    await _process_quarterly_digest(c["url"], c["title"])
        except Exception as e:
            log.error(f"Квартальный обзор: проверка не удалась: {e}")
        _mark_checked("quarterly_digest")


# ── Еженедельный обзор рынка JPMorgan Asset Management ───────────────────────
async def _process_jpmorgan_brief(marker: str):
    job_id  = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_dir = WORKSPACE / str(OWNER_ID) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = job_dir / "input.pdf"

    try:
        await asyncio.to_thread(download_pdf, JPMORGAN_WEEKLY_BRIEF_URL, pdf_path)
    except Exception as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        await client.send_message(OWNER_ID, f"❌ Не удалось скачать JPMorgan brief: {e}")
        return

    # The HEAD marker only says "maybe changed" (headers can change without
    # the PDF changing, and the file can be replaced between HEAD and GET);
    # the hash of what was actually downloaded is what identifies a brief.
    digest = await asyncio.to_thread(lambda: hashlib.sha256(pdf_path.read_bytes()).hexdigest())
    if digest == processed_jpmorgan_state.get("sha256"):
        processed_jpmorgan_state["marker"] = marker
        _save_processed_jpmorgan()
        shutil.rmtree(job_dir, ignore_errors=True)
        return

    await client.send_message(OWNER_ID, "📈 Новый еженедельный обзор рынка JPMorgan")

    _track_source(job_id, {"type": "jpmorgan", "marker": marker, "sha256": digest})

    # Self-classifies via process_pdf (should land on "GPMorgan report
    # debates"), which also auto-splits ru+en since this is never automotive.
    try:
        await process_pdf(OWNER_ID, OWNER_ID, pdf_path, job_dir)
    except Exception:
        if job_id not in job_langs_left:
            _untrack_job(job_id)
        raise


async def _check_jpmorgan_weekly():
    while True:
        await _wait_until_due("jpmorgan", JPMORGAN_CHECK_INTERVAL_SECONDS)
        try:
            marker = await asyncio.to_thread(get_pdf_change_marker, JPMORGAN_WEEKLY_BRIEF_URL)
            if (marker and marker != processed_jpmorgan_state.get("marker")
                    and JPMORGAN_WEEKLY_BRIEF_URL not in in_flight_items):
                await _process_jpmorgan_brief(marker)
        except Exception as e:
            log.error(f"JPMorgan: еженедельная проверка не удалась: {e}")
        _mark_checked("jpmorgan")


# ── Публикация (переиспользуется при обычном запуске и при /retry) ──────────
def _gap_line(platform: str, destination: str) -> str:
    at = datetime.fromtimestamp(next_slot(destination), timezone.utc).strftime("%H:%M")
    return (f"⏸ {platform}: пауза между публикациями в один канал ({MIN_GAP_HOURS:g} ч) — "
            f"опубликую автоматически после {at} UTC")


async def _publish(chat_id: int, user_id: int, base_job_id: str, lang: str, category: str,
                    video_path: Path, thumb_path: Path, vk_only: bool = False, force: bool = False,
                    quiet_unless_uploaded: bool = False):
    """Returns False only if something was held back by the daily cap.
    quiet_unless_uploaded: used by the background retry loop, which calls this
    repeatedly — it must not post "limit reached"/"upload failed" every time."""
    flag = "🇷🇺" if lang == "ru" else "🇺🇸"

    while len(last_result) > 200:          # oldest first; only recent entries are ever read
        last_result.pop(next(iter(last_result)))
    entry = last_result.setdefault(f"{base_job_id}:{lang}", {
        "video_path": None, "thumb_path": None, "title": None, "description": None,
        "category": None, "youtube": None, "vk": None,
    })
    entry["video_path"], entry["thumb_path"], entry["category"] = video_path, thumb_path, category

    if entry["title"] is None:
        title, key_points = load_script_title_and_points(video_path.parent)
        channel_desc = job_channel_description.get(base_job_id)
        if channel_desc:
            entry["description"] = append_footer(channel_desc, lang, category)
        else:
            gemini = gemini_ru if lang == "ru" else gemini_en
            entry["description"] = await asyncio.to_thread(gemini.generate_description, title, key_points, lang=lang, category=category)
        entry["title"] = title
    title, description = entry["title"], entry["description"]
    if lang == "ru":          # RuTube has no upload API: keep a copy for the browser upload
        try:
            rutube_outbox.add(WORKSPACE, base_job_id, video_path, title, description, category)
        except Exception as e:
            log.warning(f"RuTube outbox {base_job_id}: {e}")

    if lang == "ru":
        yt = yt_ru
        playlist_id = config_ru2.CONFIG["playlists"].get(category)
        vk_owner_id = config_ru2.CONFIG["vk"]["channels"].get(category)
    else:
        yt = yt_en
        playlist_id = config_en.CONFIG["playlists"].get(category)
        vk_owner_id = None

    lines = []
    youtube_url = None
    did_new_upload = False   # only true once something actually succeeds — a
                              # failed attempt must not eat into the daily cap
    deferred = False
    # A video already out on one platform was counted then; finishing it on the other one
    # is not a new video. (Before: VK uploads used up the RU cap while YouTube RU had a dead
    # token, and the videos then could not reach YouTube until the next day.)
    cap_hit = not force and not entry.get("counted") and _publishes_today(lang) >= DAILY_VIDEO_CAP
    yt_dest, vk_dest = f"youtube:{lang}", f"vk:{vk_owner_id}"

    if not vk_only:
        if entry["youtube"] and entry["youtube"].get("success"):
            youtube_url = entry["youtube"]["url"]
            lines.append(f"▶️ YouTube: {youtube_url} (уже опубликовано)")
        elif cap_hit:
            deferred = True
            lines.append(f"⏸ YouTube: дневной лимит ({DAILY_VIDEO_CAP}) на сегодня достигнут — опубликую автоматически позже")
        elif yt and yt.is_authorized and not force and not slot_open(yt_dest):
            deferred = True
            lines.append(_gap_line("YouTube", yt_dest))
        elif yt and yt.is_authorized:
            story = is_story(lang, category)      # a Short: YouTube ignores a custom thumbnail there
            yt_result = await asyncio.to_thread(
                yt.upload_video, str(video_path), title,
                description + ("\n\n#Shorts" if story and "#Shorts" not in description else ""),
                thumbnail_path=None if story else str(thumb_path), playlist_id=playlist_id)
            entry["youtube"] = yt_result
            _persist_publish_progress(base_job_id, lang)
            if yt_result.get("success"):
                record_upload(yt_dest)
                youtube_url = yt_result["url"]
                did_new_upload = True
                lines.append(f"▶️ YouTube: {youtube_url}")
            else:
                lines.append(f"⚠️ YouTube: {yt_result.get('error')} — повторю автоматически")
        elif yt:
            lines.append(f"⚠️ YouTube {lang.upper()} не авторизован — используй /youtube_auth {lang}")
        else:
            lines.append("⚠️ YouTube uploader не настроен")

    if lang == "ru" and vk_uploader and vk_owner_id:
        if entry["vk"] and entry["vk"].get("success"):
            lines.append(f"📹 VK: {entry['vk']['url']} (уже опубликовано)")
        elif cap_hit:
            deferred = True
            lines.append(f"⏸ VK: дневной лимит ({DAILY_VIDEO_CAP}) на сегодня достигнут — опубликую автоматически позже")
        elif not force and not slot_open(vk_dest):
            deferred = True
            lines.append(_gap_line("VK", vk_dest))
        else:
            vk_result = await asyncio.to_thread(
                vk_uploader.upload_video, str(video_path), title, description,
                owner_id=vk_owner_id, thumbnail_path=str(thumb_path))
            entry["vk"] = vk_result
            _persist_publish_progress(base_job_id, lang)
            if vk_result.get("success"):
                record_upload(vk_dest)
                did_new_upload = True
                lines.append(f"📹 VK: {vk_result['url']}")
            else:
                lines.append(f"⚠️ VK: {vk_result.get('error')} — повторю автоматически")

    if (VK_WALL_POSTS_ENABLED and lang == "ru" and vk_uploader and vk_owner_id
            and entry["vk"] and entry["vk"].get("success") and entry.get("vk_wall") is None):
        try:                      # one attempt per video: a wall post is a bonus and never blocks publishing
            wall = await asyncio.to_thread(
                vk_uploader.post_to_wall, vk_owner_id, entry["vk"]["owner_id"], entry["vk"]["video_id"],
                f"{title}\n\n{description}")
        except Exception as e:
            wall = {"success": False, "error": f"{type(e).__name__}: {e}"}
        entry["vk_wall"] = wall
        _persist_publish_progress(base_job_id, lang)
        lines.append(f"🧱 Стена VK: {wall['url']}" if wall.get("success")
                     else f"⚠️ Стена VK: {wall.get('error')} (видео в группе есть, пост на стене не создан)")
        did_new_upload = did_new_upload or bool(wall.get("success"))

    if did_new_upload and not entry.get("counted"):
        entry["counted"] = True
        _record_publish(lang)

    if quiet_unless_uploaded and not did_new_upload:
        return not deferred

    await client.send_file(
        chat_id,
        str(thumb_path),
        caption=f"{flag} {title}\n📂 {category}\n\n" + "\n".join(lines),
        force_document=False,
    )

    if lang == "en" and youtube_url:
        patreon_text = format_patreon_post(title, description, youtube_url)
        await client.send_message(
            chat_id,
            "📋 Готово для Patreon (нажми на блок, чтобы скопировать):\n\n"
            f"```\n{patreon_text}\n```",
            parse_mode="markdown",
        )

    return not deferred


async def _retry_webpage(event, user_id: int, lang: str):
    """/retry for the last web-page job (daily auto story, CoinDesk, quarterly digest): the page
    is downloaded again and only the asked language is rendered. A job that ran from a PDF has
    its file kept; a web page has nothing on disk to re-render from."""
    source, category = last_web_source[user_id]
    if lang == "en" and category == AUTOMOTIVE_CATEGORY:
        await event.reply("⚠️ Это сюжет «Auto Detail» — он выходит только на русском.")
        return
    url = source["url"]
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_dir = WORKSPACE / str(OWNER_ID) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    await event.reply(f"🔁 [{lang.upper()}] Скачиваю страницу заново и начинаю обработку: {url}")
    try:
        blocks = await asyncio.to_thread(extract_webpage, url, job_dir)
    except Exception as e:
        await event.reply(f"❌ Не удалось скачать {url}: {e}")
        return
    if category:
        job_category[job_id] = category
    last_base_job_id[user_id] = job_id
    item, _ = _source_item_and_commit(source)
    if item not in in_flight_items:           # the other language may still be rendering under it
        _track_source(job_id, source)
    await _enqueue_tracked_webpage(job_id, blocks, job_dir, [lang])


async def _handle_retry(event, user_id: int, target: str):
    base_job_id = last_base_job_id.get(user_id)  # most recently received PDF's job

    if target == "vk":
        entry = last_result.get(f"{base_job_id}:ru") if base_job_id else None
        if not entry or not entry.get("video_path") or not Path(entry["video_path"]).exists():
            await event.reply("⚠️ Нет готового RU-видео для повторной публикации в VK. Отправь PDF заново.")
            return
        await event.reply("🔁 Повторяю публикацию в VK (в обход дневного лимита)...")
        await _publish(event.chat_id, user_id, base_job_id, "ru", entry["category"],
                        entry["video_path"], entry["thumb_path"], vk_only=True, force=True)
        return

    lang = target
    entry = last_result.get(f"{base_job_id}:{lang}") if base_job_id else None
    if entry and entry.get("video_path") and Path(entry["video_path"]).exists():
        await event.reply(f"🔁 [{lang.upper()}] Видео уже готово, повторяю публикацию (в обход дневного лимита)...")
        await _publish(event.chat_id, user_id, base_job_id, lang, entry["category"],
                        entry["video_path"], entry["thumb_path"], force=True)
        return

    if user_id not in last_pdf and user_id in last_web_source:
        await _retry_webpage(event, user_id, lang)
        return
    if user_id not in last_pdf:
        await event.reply("⚠️ Нет сохранённого PDF для повтора. Отправь файл заново.")
        return
    pdf_path, job_dir, category = last_pdf[user_id]
    if not Path(pdf_path).exists():
        await event.reply("⚠️ Исходный PDF уже удалён (видео опубликовано или истёк срок хранения). Отправь файл заново.")
        return
    job_category[job_dir.name] = category
    await event.reply(f"🔁 [{lang.upper()}] Начинаю обработку заново...")
    await _enqueue_langs(event.chat_id, user_id, pdf_path, job_dir, [lang])


# ── Колбэк завершения задачи ─────────────────────────────────────────────────
DEFERRED_RETRY_MAX_BACKOFF_SECONDS = 6 * 60 * 60


def _sync_deferred_results(entry: dict):
    """Persist per-destination successes in the queue entry itself: last_result
    lives only in memory, so after a restart a half-published video (YouTube
    done, VK failed) would otherwise be uploaded to YouTube a second time."""
    res = last_result.get(f"{entry['base_job_id']}:{entry['lang']}") or {}
    for dest in ("youtube", "vk"):
        if res.get(dest) and res[dest].get("success"):
            entry[dest] = res[dest]
    if res.get("vk_wall") is not None:          # success or failure: one attempt per video
        entry["vk_wall"] = res["vk_wall"]


def _seed_last_result(entry: dict):
    res = last_result.setdefault(f"{entry['base_job_id']}:{entry['lang']}", {
        "video_path": None, "thumb_path": None, "title": None, "description": None,
        "category": None, "youtube": None, "vk": None,
    })
    for dest in ("youtube", "vk"):
        if entry.get(dest) and not res.get(dest):
            res[dest] = entry[dest]
            res["counted"] = True
    if entry.get("vk_wall") is not None and res.get("vk_wall") is None:
        res["vk_wall"] = entry["vk_wall"]


# (base_job_id, lang) of videos on_job_done is publishing right now: the retry loop
# must not pick the same video up from the queue in the middle of that.
publishing_now: set[tuple[str, str]] = set()


def _persist_publish_progress(base_job_id: str, lang: str):
    """Writes "this destination is done" into the video's queue entry the moment an
    upload succeeds, so a restart right after it cannot upload the same video again."""
    touched = False
    for entry in deferred_publishes:
        if entry["base_job_id"] == base_job_id and entry["lang"] == lang:
            _sync_deferred_results(entry)
            touched = True
    if touched:
        _save_deferred_publishes()


def _drop_deferred(base_job_id: str, lang: str):
    before = len(deferred_publishes)
    deferred_publishes[:] = [e for e in deferred_publishes
                             if not (e["base_job_id"] == base_job_id and e["lang"] == lang)]
    if len(deferred_publishes) != before:
        _save_deferred_publishes()


def _register_deferred(chat_id, user_id, base_job_id, lang, category, video_path, thumb_path, vk_only):
    key = f"{base_job_id}:{lang}:{vk_only}"
    if any(f"{d['base_job_id']}:{d['lang']}:{d['vk_only']}" == key for d in deferred_publishes):
        return
    entry = {
        "chat_id": chat_id, "user_id": user_id, "base_job_id": base_job_id, "lang": lang,
        "category": category, "video_path": str(video_path), "thumb_path": str(thumb_path),
        "vk_only": vk_only, "attempts": 0,
    }
    _sync_deferred_results(entry)
    deferred_publishes.append(entry)
    _save_deferred_publishes()


def _fully_published(base_job_id: str, lang: str) -> bool:
    """True only if every destination this language publishes to actually succeeded.
    _publish() returns True for "nothing deferred", which also covers a failed or
    unauthorized upload — deleting the rendered video then would destroy the only
    copy needed for /retry or a manual re-upload."""
    entry = last_result.get(f"{base_job_id}:{lang}")
    if not entry:
        return False
    if not (entry["youtube"] and entry["youtube"].get("success")):
        return False
    if lang == "ru" and vk_uploader and config_ru2.CONFIG["vk"]["channels"].get(entry["category"]):
        if not (entry["vk"] and entry["vk"].get("success")):
            return False
    return True


def _remove_published_content(lang_dir: Path):
    """Free disk as soon as a video is fully published: drop that language's working files
    (frames, audio, the final mp4), then the whole job folder once no language is left in it.
    Anything not fully published is never touched here; cleanup.py still sweeps leftovers by age."""
    try:
        lang_dir = Path(lang_dir).resolve()
        job_dir = lang_dir.parent
        root = WORKSPACE.resolve()
        if root not in lang_dir.parents or job_dir == root or job_dir.parent == root:
            return                      # must be workspace/<user>/<job>/<lang>, nothing else
        base_job_id = job_dir.name
        if any(e["base_job_id"] == base_job_id and e["lang"] == lang_dir.name for e in deferred_publishes):
            return                      # still waiting to be published
        freed = 0
        if lang_dir.is_dir():
            freed += sum(f.stat().st_size for f in lang_dir.rglob("*") if f.is_file())
            shutil.rmtree(lang_dir, ignore_errors=True)
        still_needed = any(e["base_job_id"] == base_job_id for e in deferred_publishes)
        other_langs = [d for d in job_dir.iterdir() if d.is_dir() and d.name in ("ru", "en")] if job_dir.is_dir() else []
        if job_dir.is_dir() and not other_langs and not still_needed:
            freed += sum(f.stat().st_size for f in job_dir.rglob("*") if f.is_file())
            shutil.rmtree(job_dir, ignore_errors=True)
        log.info(f"Опубликовано, рабочие файлы удалены: {base_job_id}/{lang_dir.name} ({freed / 1e6:.0f} MB)")
    except Exception as e:
        log.warning(f"Не удалось удалить рабочие файлы {lang_dir}: {e}")


async def on_job_done(job: "Job", video_path, thumb_path, error):
    flag = "🇷🇺" if job.lang == "ru" else "🇺🇸"
    base_job_id = job.job_dir.parent.name

    try:
        if error:
            await client.send_message(
                job.chat_id,
                f"❌ {flag} Ошибка:\n`{error}`\n\n"
                f"/retry {job.lang} — повторить только этот язык, без пересборки другого"
            )
            return

        # Rendering succeeded — only now is it safe to mark the source item as
        # "done" so a render failure doesn't permanently skip it.
        commit_dedup = job_dedup_pending.pop(base_job_id, None)
        if commit_dedup:
            commit_dedup()

        category = job_category.get(base_job_id, "Other")

        # The render is finished: from here the video belongs to the publish queue,
        # which is on disk. It is put there BEFORE the upload and the job leaves the
        # saved job queue, so a restart in the middle of publishing neither loses the
        # video nor renders and uploads it a second time. The entry is removed again
        # as soon as everything is published; otherwise (daily cap, failed upload,
        # no authorization) the background loop keeps retrying it.
        _register_deferred(job.chat_id, job.user_id, base_job_id, job.lang, category,
                           video_path, thumb_path, vk_only=False)
        _forget_job(job.job_id)
        publishing_now.add((base_job_id, job.lang))
        try:
            try:
                await client.send_message(job.chat_id, f"{flag} Видео готово, публикую...")
                await _publish(job.chat_id, job.user_id, base_job_id, job.lang, category, video_path, thumb_path)
            except Exception:
                log.exception(f"Публикация {base_job_id}:{job.lang} упала")

            if _fully_published(base_job_id, job.lang):
                _drop_deferred(base_job_id, job.lang)
                try:
                    await _publish_vk_short(job.chat_id, job.job_dir, base_job_id, category)
                except Exception:
                    log.exception(f"VK-шорт {base_job_id} упал (основное видео не затронуто)")
                _remove_published_content(job.job_dir)
            else:
                try:        # RU on VK but YouTube waiting for the cap: the short can already go out
                    await _publish_vk_short(job.chat_id, job.job_dir, base_job_id, category)
                except Exception:
                    log.exception(f"VK-шорт {base_job_id} упал (основное видео не затронуто)")
        finally:
            publishing_now.discard((base_job_id, job.lang))
    finally:
        _forget_job(job.job_id)
        left = job_langs_left.get(base_job_id, 1) - 1
        if left > 0:
            job_langs_left[base_job_id] = left
        else:
            _untrack_job(base_job_id)


# VK cuts a clip's description after about 200 characters ("..") - the subscribe line
# of the normal footer never showed. Clips get a short one, most important first.
VK_CLIP_DESCRIPTION_MAX = 190


def _short_description(title: str, full_urls: list[str], category: str) -> str:
    """Hook, the full episode on VK, the Telegram channel; the YouTube link only if it fits."""
    vk_url, others = full_urls[0], full_urls[1:]
    tail = f"\n\n▶ Полный выпуск: {vk_url}\nПодписывайся - {subscribe_link(category)}"
    for url in others:
        longer = tail.replace("\nПодписывайся", f"\nYouTube: {url}\nПодписывайся", 1)
        if len(title) + len(longer) <= VK_CLIP_DESCRIPTION_MAX:
            tail = longer
    room = VK_CLIP_DESCRIPTION_MAX - len(tail)
    head = title if len(title) <= room else title[:max(0, room - 1)].rstrip() + "…"
    return head + tail


async def _publish_vk_short(chat_id: int, lang_dir: Path, base_job_id: str, category: str):
    """Makes the vertical teaser of a just-published RU episode and posts it to
    the VK community. Needs the full video's VK link (that is what the teaser
    points to). lang_dir is the episode's working folder (script, pictures)."""
    lang_dir = Path(lang_dir)
    if not (VK_SHORTS_ENABLED and vk_uploader and lang_dir.name == "ru" and category in VK_SHORTS_CATEGORIES):
        return
    entry = last_result.get(f"{base_job_id}:ru")
    owner_id = config_ru2.CONFIG["vk"]["channels"].get(category)
    if not entry or not owner_id or entry.get("short"):
        return
    if not (entry.get("vk") and entry["vk"].get("success")):
        log.info(f"VK-шорт {base_job_id}: полного видео в VK ещё нет — ссылаться не на что, пропускаю")
        return
    if _publishes_today("vk_short") >= VK_SHORTS_DAILY_CAP:
        log.info(f"VK-шорт {base_job_id}: дневной лимит шортов ({VK_SHORTS_DAILY_CAP}) достигнут, пропускаю")
        return
    try:
        script = json.loads((lang_dir / "script.json").read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"VK-шорт {base_job_id}: нет скрипта эпизода ({e}), пропускаю")
        return

    from pipeline.shorts import make_short
    made = await asyncio.wait_for(asyncio.to_thread(make_short, script, lang_dir, "ru"),
                                  timeout=VK_SHORT_TIMEOUT_SECONDS)
    if not made:
        log.warning(f"VK-шорт {base_job_id}: не удалось сделать видео, пропускаю")
        return
    urls = [entry["vk"]["url"]] + ([entry["youtube"]["url"]] if entry.get("youtube") and entry["youtube"].get("success") else [])
    # The short is a post to the same community as the full video, so it waits for the
    # community's next slot. It is rendered now (the episode's files are deleted after
    # publishing) and kept until then in workspace/shorts_queue/.
    queue_dir = WORKSPACE / "shorts_queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    kept = queue_dir / f"{base_job_id}.mp4"
    shutil.move(str(made["video_path"]), kept)
    pending_shorts.append({
        "base_job_id": base_job_id, "chat_id": chat_id, "owner_id": owner_id, "video_path": str(kept),
        "title": made["title"], "description": _short_description(made["title"], urls, category),
        "seconds": made["seconds"], "attempts": 0,
    })
    _save_pending_shorts()
    entry["short"] = {"queued": True}
    at = datetime.fromtimestamp(next_slot(f"vk:{owner_id}"), timezone.utc).strftime("%H:%M")
    log.info(f"VK-шорт {base_job_id}: готов, ждёт окна публикации (после {at} UTC)")
    await _flush_pending_shorts()                     # goes out at once if the slot is already open


PENDING_SHORTS_FILE = Path("pending_shorts.json")
MAX_SHORT_ATTEMPTS = 5


def _load_pending_shorts() -> list:
    if PENDING_SHORTS_FILE.exists():
        try:
            return json.loads(PENDING_SHORTS_FILE.read_text())
        except Exception as e:
            log.warning(f"pending_shorts.json: не удалось прочитать ({e}), начинаю с пустого")
    return []


def _save_pending_shorts():
    _atomic_write(PENDING_SHORTS_FILE, json.dumps(pending_shorts, ensure_ascii=False, indent=2))


pending_shorts: list = _load_pending_shorts()


async def _flush_pending_shorts():
    """Posts rendered shorts whose community slot is open (and the daily shorts cap allows)."""
    for item in list(pending_shorts):
        dest = f"vk:{item['owner_id']}"
        label = item["base_job_id"]
        if not Path(item["video_path"]).exists():
            pending_shorts.remove(item)
            _save_pending_shorts()
            log.warning(f"VK-шорт {label}: файл удалён по сроку хранения, снимаю с очереди")
            continue
        if not vk_uploader or not slot_open(dest) or _publishes_today("vk_short") >= VK_SHORTS_DAILY_CAP:
            continue
        result = await asyncio.wait_for(asyncio.to_thread(
            vk_uploader.upload_short, item["video_path"], item["title"], item["description"],
            owner_id=item["owner_id"]), timeout=VK_SHORT_TIMEOUT_SECONDS)
        if result.get("success"):
            record_upload(dest)
            _record_publish("vk_short")
            pending_shorts.remove(item)
            _save_pending_shorts()
            Path(item["video_path"]).unlink(missing_ok=True)
            kind = "клип" if result.get("kind") == "clip" else "обычное видео (VK не сделал из него клип)"
            await client.send_message(item["chat_id"], f"🎞 VK-шорт — {kind}, {item['seconds']:.0f} с: {result['url']}")
        else:
            item["attempts"] = item.get("attempts", 0) + 1
            if item["attempts"] >= MAX_SHORT_ATTEMPTS:
                pending_shorts.remove(item)
                Path(item["video_path"]).unlink(missing_ok=True)
                log.warning(f"VK-шорт {label}: {MAX_SHORT_ATTEMPTS} неудачных попыток, снимаю с очереди")
            else:
                log.warning(f"VK-шорт {label}: загрузка не удалась ({result.get('error')}), попробую позже")
            _save_pending_shorts()


async def _flush_one_deferred(entry: dict):
    label = f"{entry['base_job_id']}:{entry['lang']}"
    key = (entry["base_job_id"], entry["lang"])
    if key in publishing_now:
        return                                    # on_job_done or /publish_all is uploading this one right now
    if entry not in deferred_publishes:
        return                                    # published or removed since this pass started

    if not Path(entry["video_path"]).exists() or not Path(entry["thumb_path"]).exists():
        # cleanup.py removes working files after RETENTION_DAYS, so there is
        # nothing left to publish — without this the entry was retried forever.
        deferred_publishes.remove(entry)
        _save_deferred_publishes()
        log.warning(f"Отложенная публикация {label}: файлы удалены по сроку хранения, снимаю с очереди")
        await client.send_message(
            entry["chat_id"], f"🗑 Отложенное видео {label} снято с очереди: файлы удалены по сроку хранения.")
        return

    already_out = any((entry.get(d) or {}).get("success") for d in ("youtube", "vk"))
    if not already_out and _publishes_today(entry["lang"]) >= DAILY_VIDEO_CAP:
        return                                    # nothing new can go out today; stay silent
    if entry.get("next_try", 0) > time.time():
        return

    _seed_last_result(entry)
    publishing_now.add(key)                       # /publish_all must not upload it at the same time
    try:
        held_by_cap = not await _publish(
            entry["chat_id"], entry["user_id"], entry["base_job_id"], entry["lang"],
            entry["category"], Path(entry["video_path"]), Path(entry["thumb_path"]),
            vk_only=entry["vk_only"], quiet_unless_uploaded=True)
        _sync_deferred_results(entry)
    finally:
        publishing_now.discard(key)

    if _fully_published(entry["base_job_id"], entry["lang"]):
        deferred_publishes.remove(entry)
        _save_deferred_publishes()
        # A video that waited for the daily cap still gets its short. This loop runs
        # beside the job queue, so only when nothing is rendering (TTS and ffmpeg are
        # heavy); otherwise the short is skipped rather than slowing a running job.
        if job_queue.is_idle():
            try:
                await _publish_vk_short(entry["chat_id"], Path(entry["video_path"]).parent,
                                        entry["base_job_id"], entry["category"])
            except Exception:
                log.exception(f"VK-шорт {label} упал (основное видео не затронуто)")
        _remove_published_content(Path(entry["video_path"]).parent)
        return

    if not held_by_cap:                           # an upload was attempted and failed: back off
        entry["attempts"] = entry.get("attempts", 0) + 1
        entry["next_try"] = time.time() + min(
            DEFERRED_RETRY_MAX_BACKOFF_SECONDS, DEFERRED_FLUSH_INTERVAL_SECONDS * 2 ** entry["attempts"])
    _save_deferred_publishes()


PUBLISH_ALL_SPACING_SECONDS = 30          # a short breath between uploads
publish_all_running = False


def _queued_for_publish() -> list:
    return [e for e in deferred_publishes if Path(e["video_path"]).exists() and Path(e["thumb_path"]).exists()]


def _queue_line(entry: dict) -> str:
    title, _ = load_script_title_and_points(Path(entry["video_path"]).parent)
    out = [name for key, name in (("youtube", "YouTube"), ("vk", "VK")) if (entry.get(key) or {}).get("success")]
    flag = "🇷🇺" if entry["lang"] == "ru" else "🇺🇸"
    return f"{flag} {title[:70]}" + (f" (уже на {', '.join(out)})" if out else "")


async def _handle_publish_all(event, confirmed: bool):
    """Publishes everything waiting in the publish queue now, ignoring the daily cap and the
    pause between uploads. Without confirmation it only shows what would go out."""
    global publish_all_running
    items = _queued_for_publish()
    if not items:
        await event.reply("✅ Очередь публикации пуста.")
        return
    if not confirmed:
        listing = "\n".join(f"{n}. {_queue_line(e)}" for n, e in enumerate(items, 1))
        await event.reply(
            f"📋 В очереди {len(items)}:\n{listing}\n\n"
            f"Публикация всех сразу обойдёт дневной лимит ({DAILY_VIDEO_CAP}) и паузу между постами "
            f"({MIN_GAP_HOURS:g} ч). Чтобы опубликовать, отправь: /publish_all ok")
        return
    if publish_all_running:
        await event.reply("⏳ Публикация очереди уже идёт.")
        return

    publish_all_running = True
    done, left, stopped = 0, [], ""
    try:
        await event.reply(f"▶️ Публикую всю очередь: {len(items)} видео.")
        for n, entry in enumerate(items):
            key = (entry["base_job_id"], entry["lang"])
            if entry not in deferred_publishes or key in publishing_now:
                continue                          # already published or being uploaded by someone else
            publishing_now.add(key)
            try:
                _seed_last_result(entry)
                await _publish(entry["chat_id"], entry["user_id"], entry["base_job_id"], entry["lang"],
                               entry["category"], Path(entry["video_path"]), Path(entry["thumb_path"]),
                               vk_only=entry["vk_only"], force=True)
                _sync_deferred_results(entry)
                if _fully_published(entry["base_job_id"], entry["lang"]):
                    done += 1
                    _drop_deferred(entry["base_job_id"], entry["lang"])
                    lang_dir = Path(entry["video_path"]).parent
                    if job_queue.is_idle():       # the short is heavy: not while a job renders
                        try:
                            await _publish_vk_short(entry["chat_id"], lang_dir, entry["base_job_id"], entry["category"])
                        except Exception:
                            log.exception(f"VK-шорт {entry['base_job_id']} упал (основное видео не затронуто)")
                    _remove_published_content(lang_dir)
                else:
                    _save_deferred_publishes()    # stays queued; the retry loop keeps trying
                    left.append(_queue_line(entry))
                    error = str(((last_result.get(f"{key[0]}:{key[1]}") or {}).get("youtube") or {}).get("error", ""))
                    if "quota" in error.lower() or "uploadlimit" in error.lower():
                        stopped = "YouTube больше не принимает загрузки сегодня (квота)"
                        break
            except Exception:
                log.exception(f"/publish_all: {key[0]}:{key[1]} не опубликовано")
                left.append(_queue_line(entry))
            finally:
                publishing_now.discard(key)
            if n < len(items) - 1:
                await asyncio.sleep(PUBLISH_ALL_SPACING_SECONDS)
    finally:
        publish_all_running = False

    summary = f"🏁 Опубликовано полностью: {done} из {len(items)}."
    if stopped:
        summary += f"\n⛔ Остановлено: {stopped}. Остальные остались в очереди."
    elif left:
        summary += "\n⚠️ Не до конца (остались в очереди, повторю автоматически):\n" + "\n".join(left)
    await event.reply(summary)


def _retry_deferred_now(lang: str) -> int:
    """Called once a YouTube re-authorization succeeds. The backoff on queued
    videos (up to 6 h) was earned by failures that came from the dead token; it
    must not delay them now that the cause is fixed. Returns how many were reset."""
    reset = 0
    for entry in deferred_publishes:
        if entry["lang"] == lang:
            entry.pop("next_try", None)
            entry["attempts"] = 0
            reset += 1
    if reset:
        _save_deferred_publishes()
        flush_wakeup.set()
    return reset


async def _flush_deferred_publishes():
    delay = DEFERRED_FIRST_FLUSH_SECONDS
    while True:
        try:
            await asyncio.wait_for(flush_wakeup.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        flush_wakeup.clear()
        delay = DEFERRED_FLUSH_INTERVAL_SECONDS
        for entry in list(deferred_publishes):
            try:
                await _flush_one_deferred(entry)
            except Exception:
                log.exception(f"Отложенная публикация {entry['base_job_id']}:{entry['lang']} не удалась")
        try:
            await _flush_pending_shorts()
        except Exception:
            log.exception("Очередь VK-шортов: проверка не удалась")


async def _ensure_joined(channel_username: str):
    """
    events.NewMessage only delivers real-time updates for channels the
    account has actually joined — get_messages()/get_entity() work for any
    public channel by username regardless of membership, which is why this
    can silently look fine in testing while the live listener never fires.
    Idempotent: joining an already-joined channel is a harmless no-op.
    """
    try:
        entity = await client.get_entity(channel_username)
        await client(JoinChannelRequest(entity))
        log.info(f"@{channel_username}: подписка подтверждена")
    except Exception as e:
        log.warning(f"@{channel_username}: не удалось подписаться ({e})")


async def _restore_pending_jobs() -> tuple[int, int]:
    """Puts the jobs saved in pending_jobs.json back into the queue, with their
    category, source tracking and language bookkeeping. Returns (restored, dropped).
    Dropped: the files are gone, or the job already started MAX_JOB_STARTS times
    without finishing (it may be what keeps crashing the process)."""
    saved = _load_pending_jobs()
    pending_jobs.clear()
    restored = dropped = 0
    for entry in saved.values():
        try:
            lang_dir = Path(entry["job_dir"])
            base = entry["base_job_id"]
            blocks_file = lang_dir.parent / "extracted" / "text_blocks.json"
            blocks = None
            if entry.get("starts", 0) >= MAX_JOB_STARTS:
                raise RuntimeError(f"начиналась {entry['starts']} раз(а) и не завершилась")
            if entry.get("webpage"):
                blocks = json.loads(blocks_file.read_text(encoding="utf-8"))
            elif not Path(entry["pdf_path"]).exists():
                raise FileNotFoundError(entry["pdf_path"])
            if entry.get("category"):
                job_category[base] = entry["category"]
            if entry.get("channel_description"):
                job_channel_description[base] = entry["channel_description"]
            if entry.get("source") and base not in job_source:
                _track_source(base, entry["source"])
            job = Job(job_id=entry["job_id"], user_id=entry["user_id"], chat_id=entry["chat_id"],
                      pdf_path=Path(entry["pdf_path"]), job_dir=lang_dir, lang=entry["lang"],
                      progress_fn=make_progress_tracker(entry["chat_id"]), pre_extracted_blocks=blocks,
                      story=is_story(entry["lang"], entry.get("category")))
            job_langs_left[base] = job_langs_left.get(base, 0) + 1
            _remember_job(job, webpage=bool(entry.get("webpage")), starts=entry.get("starts", 0))
            await job_queue.enqueue(job)
            restored += 1
        except Exception as e:
            dropped += 1
            log.warning(f"Задача {entry.get('job_id')} не восстановлена после перезапуска: {e}")
    _save_pending_jobs()
    return restored, dropped


# ── Старт ────────────────────────────────────────────────────────────────────
_background_tasks: set = set()


def _spawn(name: str, coro_fn):
    """Runs a background loop under a supervisor. A bare create_task() whose
    reference is dropped dies silently on the first unexpected exception
    (e.g. a full disk while saving state) and is never restarted."""
    async def runner():
        while True:
            try:
                await coro_fn()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(f"Фоновая задача {name} упала, перезапуск через 60 с")
                await asyncio.sleep(60)
    task = asyncio.create_task(runner(), name=name)
    _background_tasks.add(task)


async def main():
    log.info("Запуск NotebookLM userbot...")
    # Before the client connects: catch-up replays missed channel posts as soon as it
    # does, and a restored job must already count as "in flight" by then.
    job_queue.on_start = _job_started
    restored, dropped = await _restore_pending_jobs()
    await client.start(phone=PHONE_NUMBER)
    log.info("Клиент подключён. Ожидаем сообщения...")
    if restored or dropped:
        log.info(f"Очередь после перезапуска: восстановлено {restored}, не восстановлено {dropped}")
        try:
            await client.send_message(
                OWNER_ID, f"♻️ После перезапуска вернул в очередь задач: {restored}"
                + (f"\n⚠️ Не восстановлено: {dropped} (нет файлов или задача дважды не завершилась)" if dropped else ""))
        except Exception as e:
            log.warning(f"Не удалось сообщить о восстановленной очереди: {e}")
    await _ensure_joined(ARXIV_CHANNEL_EN)
    await _ensure_joined(ARXIV_CHANNEL_RU)
    _spawn("job_queue", lambda: job_queue.run(on_done_callback=on_job_done))
    _spawn("coindesk", _check_coindesk_newsletters)
    _spawn("ru_auto", _check_ru_auto_daily)
    _spawn("quarterly_digest", _check_quarterly_digest)
    _spawn("jpmorgan", _check_jpmorgan_weekly)
    _spawn("deferred_flush", _flush_deferred_publishes)
    await client.run_until_disconnected()

if __name__ == "__main__":
    asyncio.run(main())