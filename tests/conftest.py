"""
Tests import bot.py, which has import-time side effects (Telegram session file,
state JSON files, YouTube/VK clients). Run everything inside a throwaway
directory with stub credentials so the real session, tokens and state files
are never touched and no network login happens.
"""
import asyncio
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SANDBOX = Path(tempfile.mkdtemp(prefix="videopushbot-tests-"))
atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)

# load_dotenv() never overrides variables that are already set, so these win.
os.environ.update({
    "API_ID": "12345", "API_HASH": "test", "PHONE_NUMBER": "+10000000000",
    "ALLOWED_USERS": "", "VK_ACCESS_TOKEN": "",
    "SECRET_YOUTUBE_FILE_Ru": str(SANDBOX / "missing_ru.json"),
    "SECRET_YOUTUBE_FILE_En": str(SANDBOX / "missing_en.json"),
    "GEMINI_API_KEY": "test", "GOOGLE_API_KEY": "test", "API_KEY": "test",
    "WORKSPACE_DIR": str(SANDBOX / "workspace"),
    "GEMINI_TTS_LANGS": "",          # no real Gemini TTS calls from tests
})
sys.path.insert(0, str(REPO))
os.chdir(SANDBOX)


@pytest.fixture
def bot_mod():
    # bot.py builds a Telegram client at import, which needs an event loop on the
    # main thread; an earlier test's asyncio.run() leaves none behind.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    import bot
    bot.deferred_publishes.clear()
    bot.last_result.clear()
    bot.daily_publish_count.clear()
    bot.job_dedup_pending.clear()
    bot.in_flight_items.clear()
    bot.job_in_flight.clear()
    bot.job_langs_left.clear()
    bot.job_source.clear()
    bot.pending_jobs.clear()
    bot.publishing_now.clear()
    bot.pending_shorts.clear()
    bot.PENDING_SHORTS_FILE.unlink(missing_ok=True)
    from common import publish_state
    publish_state.LAST_UPLOAD_FILE.unlink(missing_ok=True)
    bot.job_category.clear()
    bot.PENDING_JOBS_FILE.unlink(missing_ok=True)
    return bot


def make_job(workspace: Path, job: str, langs=("ru",), webpage=True) -> Path:
    jd = workspace / "8591956842" / job
    for lang in langs:
        (jd / lang).mkdir(parents=True)
        (jd / lang / "output_video.mp4").write_bytes(b"v" * 100)
        (jd / lang / "thumbnail.png").write_bytes(b"t" * 100)
    if webpage:
        (jd / "extracted").mkdir()
        (jd / "extracted" / "text_blocks.json").write_text("[]")
    else:
        (jd / "input.pdf").write_bytes(b"%PDF")
    return jd


@pytest.fixture
def handler_bot(bot_mod, tmp_path, monkeypatch):
    """(bot module, recorded calls, run(bot, event), event class) for handler tests."""
    import asyncio
    from test_handler import _Event
    monkeypatch.setattr(bot_mod, "HANDLED_MESSAGES_FILE", tmp_path / "handled.json")
    monkeypatch.setattr(bot_mod, "handled_messages", [])
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path / "ws")
    calls = {"process": [], "downloads": []}
    async def download(document, file):
        Path(file).write_bytes(b"data")
        calls["downloads"].append(Path(file).name)
    async def process(chat_id, user_id, pdf_path, job_dir, **k):
        calls["process"].append(Path(pdf_path))
    monkeypatch.setattr(bot_mod.client, "download_media", download)
    monkeypatch.setattr(bot_mod, "process_pdf", process)
    def run(bot, event):
        asyncio.run(bot.handle_message(event))
        return event
    return bot_mod, calls, run, _Event
