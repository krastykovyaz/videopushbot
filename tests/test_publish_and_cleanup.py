import asyncio
import json
from pathlib import Path

import pytest

from conftest import make_job

OK = {"success": True, "url": "https://example/v"}
BAD = {"success": False, "error": "invalid_grant"}


def _entry(yt, vk, cat="Auto Detail"):
    return {"video_path": None, "thumb_path": None, "title": "t", "description": "d",
            "category": cat, "youtube": yt, "vk": vk}


def test_fully_published_requires_every_destination(bot_mod):
    bot_mod.vk_uploader = object()
    cases = [("ru", _entry(OK, OK), True), ("ru", _entry(BAD, OK), False),
             ("ru", _entry(OK, BAD), False), ("ru", _entry(None, OK), False),
             ("en", _entry(OK, None), True), ("en", _entry(BAD, None), False)]
    for lang, e, want in cases:
        bot_mod.last_result.clear()
        bot_mod.last_result[f"job:{lang}"] = e
        assert bot_mod._fully_published("job", lang) is want
    assert bot_mod._fully_published("unknown", "ru") is False


def test_remove_published_content_cleans_only_its_job(bot_mod):
    ws = bot_mod.WORKSPACE
    web = make_job(ws, "web", ("ru", "en"), webpage=True)
    bot_mod._remove_published_content(web / "ru")
    assert web.exists() and not (web / "ru").exists() and (web / "en").exists()
    bot_mod._remove_published_content(web / "en")
    assert not web.exists()          # extracted/ no longer blocks removal

    pdf = make_job(ws, "pdf", ("ru",), webpage=False)
    bot_mod._remove_published_content(pdf / "ru")
    assert not pdf.exists()

    # outside the workspace/<user>/<job>/<lang> layout: untouched
    user_dir = ws / "8591956842"
    bot_mod._remove_published_content(user_dir)
    assert user_dir.exists()


def test_remove_keeps_job_still_in_deferred_queue(bot_mod):
    jd = make_job(bot_mod.WORKSPACE, "held", ("ru",))
    bot_mod.deferred_publishes.append({"base_job_id": "held", "lang": "ru"})
    bot_mod._remove_published_content(jd / "ru")
    assert (jd / "ru" / "output_video.mp4").exists()


def _deferred(jd, lang="ru"):
    return {"chat_id": 1, "user_id": 1, "base_job_id": jd.name, "lang": lang,
            "category": "Auto Detail", "video_path": str(jd / lang / "output_video.mp4"),
            "thumb_path": str(jd / lang / "thumbnail.png"), "vk_only": False, "attempts": 0}


def test_flush_drops_entry_whose_files_expired(bot_mod, monkeypatch):
    sent = []
    async def fake_send(*a, **k): sent.append(a)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    jd = bot_mod.WORKSPACE / "8591956842" / "gone"
    entry = _deferred(jd)
    bot_mod.deferred_publishes.append(entry)
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert entry not in bot_mod.deferred_publishes and sent


def test_flush_is_silent_while_cap_is_full(bot_mod, monkeypatch):
    calls = []
    async def fake_publish(*a, **k): calls.append(a); return False
    monkeypatch.setattr(bot_mod, "_publish", fake_publish)
    jd = make_job(bot_mod.WORKSPACE, "capped", ("ru",))
    entry = _deferred(jd)
    bot_mod.deferred_publishes.append(entry)
    bot_mod.daily_publish_count[bot_mod._today_key()] = {"ru": bot_mod.DAILY_VIDEO_CAP}
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert calls == [] and entry in bot_mod.deferred_publishes


def test_flush_backs_off_after_failed_upload_and_publishes_later(bot_mod, monkeypatch):
    jd = make_job(bot_mod.WORKSPACE, "retry", ("en",))
    entry = _deferred(jd, "en")
    bot_mod.deferred_publishes.append(entry)
    key = f"{jd.name}:en"

    async def failing(*a, **k):
        bot_mod.last_result[key] = _entry(BAD, None, "AI Paper Review")
        return True
    monkeypatch.setattr(bot_mod, "_publish", failing)
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert entry in bot_mod.deferred_publishes and entry["attempts"] == 1 and entry["next_try"] > 0

    entry["next_try"] = 0
    async def ok(*a, **k):
        bot_mod.last_result[key] = _entry(OK, None, "AI Paper Review")
        return True
    monkeypatch.setattr(bot_mod, "_publish", ok)
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert entry not in bot_mod.deferred_publishes and not jd.exists()


def test_on_job_done_keeps_video_when_publish_crashes(bot_mod, monkeypatch):
    async def fake_send(*a, **k): pass
    async def boom(*a, **k): raise RuntimeError("FloodWait")
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    monkeypatch.setattr(bot_mod, "_publish", boom)
    jd = make_job(bot_mod.WORKSPACE, "crash", ("ru",))
    committed = []
    bot_mod._track_source_item(jd.name, "https://src/1", lambda: committed.append(1))
    bot_mod.job_langs_left[jd.name] = 1

    class J: lang, job_dir, chat_id, user_id, job_id = "ru", jd / "ru", 1, 1, jd.name + "_ru"
    asyncio.run(bot_mod.on_job_done(J, jd / "ru" / "output_video.mp4", jd / "ru" / "thumbnail.png", None))

    assert (jd / "ru" / "output_video.mp4").exists()
    assert any(e["base_job_id"] == jd.name for e in bot_mod.deferred_publishes)
    assert committed == [1]                              # render succeeded -> dedup committed
    assert "https://src/1" not in bot_mod.in_flight_items  # bookkeeping released


def test_failed_render_releases_item_without_committing(bot_mod, monkeypatch):
    async def fake_send(*a, **k): pass
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    jd = make_job(bot_mod.WORKSPACE, "fail", ("ru",))
    committed = []
    bot_mod._track_source_item(jd.name, "https://src/2", lambda: committed.append(1))
    bot_mod.job_langs_left[jd.name] = 1

    class J: lang, job_dir, chat_id, user_id, job_id = "ru", jd / "ru", 1, 1, jd.name + "_ru"
    asyncio.run(bot_mod.on_job_done(J, None, None, "TTS OOM"))
    assert committed == [] and "https://src/2" not in bot_mod.in_flight_items
    assert jd.name not in bot_mod.job_dedup_pending       # next check may pick it up again


def test_checker_last_run_survives_restart(bot_mod):
    bot_mod.checker_last_run.clear()
    bot_mod._mark_checked("ru_auto")
    assert "ru_auto" in bot_mod._load_checker_state()


def test_state_writes_are_atomic(bot_mod, tmp_path):
    target = tmp_path / "state.json"
    bot_mod._atomic_write(target, '{"a": 1}')
    assert target.read_text() == '{"a": 1}' and not (tmp_path / "state.json.tmp").exists()


def test_arxiv_link_requires_real_arxiv_host(bot_mod):
    assert bot_mod._arxiv_link_kind("https://arxiv.org/pdf/2609.11109v1") == "pdf"
    assert bot_mod._arxiv_link_kind("https://arxiv.org/abs/2609.11109") == "abs"
    assert bot_mod._arxiv_link_kind("http://evil.example/?arxiv.org/pdf/2609.11109") is None
    assert bot_mod._arxiv_link_kind("https://arxiv.org.evil.example/pdf/2609.11109") is None


def test_reauth_clears_the_backoff_for_that_language_only(bot_mod):
    ru = {"base_job_id": "a", "lang": "ru", "attempts": 7, "next_try": 9e12}
    en = {"base_job_id": "b", "lang": "en", "attempts": 13, "next_try": 9e12}
    bot_mod.deferred_publishes.extend([ru, en])
    assert bot_mod._retry_deferred_now("en") == 1
    assert "next_try" not in en and en["attempts"] == 0
    assert ru["attempts"] == 7 and ru["next_try"] == 9e12
    assert bot_mod.flush_wakeup.is_set()
    bot_mod.flush_wakeup.clear()
    assert bot_mod._retry_deferred_now("en") == 1 and bot_mod.flush_wakeup.is_set()
    bot_mod.flush_wakeup.clear()
    bot_mod.deferred_publishes.clear()
    assert bot_mod._retry_deferred_now("en") == 0 and not bot_mod.flush_wakeup.is_set()


def test_flush_loop_runs_immediately_when_woken(bot_mod, monkeypatch):
    monkeypatch.setattr(bot_mod, "DEFERRED_FIRST_FLUSH_SECONDS", 100)
    monkeypatch.setattr(bot_mod, "DEFERRED_FLUSH_INTERVAL_SECONDS", 100)
    entry = {"base_job_id": "x", "lang": "en"}
    bot_mod.deferred_publishes.append(entry)
    seen = []
    async def fake_flush(e): seen.append(e["base_job_id"])
    monkeypatch.setattr(bot_mod, "_flush_one_deferred", fake_flush)

    async def scenario():
        loop_task = asyncio.create_task(bot_mod._flush_deferred_publishes())
        await asyncio.sleep(0.05)
        assert seen == []                       # nothing before the delay or a wake-up
        bot_mod.flush_wakeup.set()
        await asyncio.sleep(0.1)
        loop_task.cancel()
    asyncio.run(scenario())
    assert seen == ["x"]


# ── catch-up after downtime ───────────────────────────────────────────────────
def test_a_replayed_message_is_claimed_only_once(bot_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "HANDLED_MESSAGES_FILE", tmp_path / "handled.json")
    monkeypatch.setattr(bot_mod, "handled_messages", [])
    assert bot_mod.claim_message(1, 100) is True
    assert bot_mod.claim_message(1, 100) is False            # replayed by catch-up after a crash
    assert bot_mod.claim_message(1, 101) is True and bot_mod.claim_message(2, 100) is True
    assert bot_mod._load_handled_messages() == ["1:100", "1:101", "2:100"]   # survives a restart


def test_claimed_ids_are_capped(bot_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "HANDLED_MESSAGES_FILE", tmp_path / "handled.json")
    monkeypatch.setattr(bot_mod, "handled_messages", [])
    for i in range(bot_mod.HANDLED_MESSAGES_KEEP + 20):
        bot_mod.claim_message(1, i)
    assert len(bot_mod.handled_messages) == bot_mod.HANDLED_MESSAGES_KEEP
    assert bot_mod.claim_message(1, 0) is True               # forgotten long ago, so it would run again


def test_djvu_without_the_converter_says_so(tmp_path, monkeypatch):
    from common import djvu
    monkeypatch.setattr(djvu.shutil, "which", lambda name: None)
    with pytest.raises(djvu.DjvuError, match="ddjvu"):
        djvu.djvu_to_pdf(tmp_path / "a.djvu", tmp_path / "a.pdf")


def test_djvu_with_only_page_images_is_rejected(tmp_path, monkeypatch):
    import fitz
    from common import djvu
    def fake_run(cmd, **kw):                                  # "ddjvu" writes a PDF with no text layer
        doc = fitz.open(); doc.new_page(); doc.save(cmd[-1])
        return type("P", (), {"returncode": 0, "stderr": ""})()
    monkeypatch.setattr(djvu.shutil, "which", lambda name: "/usr/bin/ddjvu")
    monkeypatch.setattr(djvu.subprocess, "run", fake_run)
    with pytest.raises(djvu.DjvuError, match="текстового слоя"):
        djvu.djvu_to_pdf(tmp_path / "a.djvu", tmp_path / "a.pdf")
    assert not (tmp_path / "a.pdf").exists()


# ── arxiv catch-up: stale posts are ignored ───────────────────────────────────
def _channel_event(bot_mod, age_hours):
    from datetime import datetime, timedelta, timezone
    from telethon.tl import types
    text = "Title https://arxiv.org/abs/2610.00001 pdf"
    msg = types.Message(id=7, peer_id=types.PeerChannel(1), date=datetime.now(timezone.utc) - timedelta(hours=age_hours),
                        message=text, entities=[
                            types.MessageEntityTextUrl(offset=0, length=5, url="https://arxiv.org/abs/2610.00001"),
                            types.MessageEntityTextUrl(offset=39, length=3, url="https://arxiv.org/pdf/2610.00001v1")])
    return type("Ev", (), {"message": msg})()


def test_old_channel_posts_replayed_after_downtime_are_skipped(bot_mod, monkeypatch):
    reached = []
    monkeypatch.setattr(bot_mod, "is_suitable_pdf_url", lambda url: reached.append(url) or (False, "test"))
    asyncio.run(bot_mod._process_arxiv_channel_post(_channel_event(bot_mod, age_hours=96), "arxivpaper", ["en"]))
    assert reached == []                                             # too old: not even looked at
    asyncio.run(bot_mod._process_arxiv_channel_post(_channel_event(bot_mod, age_hours=2), "arxivpaper", ["en"]))
    assert reached == ["https://arxiv.org/pdf/2610.00001v1"]        # fresh: goes through the normal checks


# ── a pause between two uploads to the same channel ───────────────────────────
class _YT:
    is_authorized = True
    def __init__(self): self.calls = []
    def upload_video(self, *a, **k):
        self.calls.append(a[1])
        return {"success": True, "url": f"https://y/{len(self.calls)}"}


def _video(tmp_path, name, lang="en"):
    d = tmp_path / name / lang
    d.mkdir(parents=True)
    (d / "script.json").write_text(json.dumps({"title": name, "key_points": ["a"]}))
    (d / "output_video.mp4").write_bytes(b"v"); (d / "thumbnail.png").write_bytes(b"t")
    return d / "output_video.mp4", d / "thumbnail.png"


def _quiet(bot_mod, monkeypatch):
    sent = []
    async def fake_send(*a, **k): sent.append(a[-1] if len(a) > 1 else "")
    async def fake_file(chat, path, caption="", **k): sent.append(caption)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    monkeypatch.setattr(bot_mod.client, "send_file", fake_file)
    return sent


def test_the_second_video_for_a_channel_waits_for_the_gap(bot_mod, tmp_path, monkeypatch):
    sent = _quiet(bot_mod, monkeypatch)
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    monkeypatch.setattr(bot_mod.gemini_en, "generate_description", lambda *a, **k: "d")
    v1, t1 = _video(tmp_path, "first"); v2, t2 = _video(tmp_path, "second")
    assert asyncio.run(bot_mod._publish(1, 1, "first", "en", "Other", v1, t1)) is True
    assert asyncio.run(bot_mod._publish(1, 1, "second", "en", "Other", v2, t2)) is False      # held back
    assert yt.calls == ["first"]
    assert "пауза между публикациями" in sent[-1] and "UTC" in sent[-1]
    # /retry is a deliberate action: it does not wait
    assert asyncio.run(bot_mod._publish(1, 1, "second", "en", "Other", v2, t2, force=True)) is True
    assert yt.calls == ["first", "second"]


def test_the_retry_loop_publishes_once_the_slot_opens(bot_mod, tmp_path, monkeypatch):
    from common import publish_state
    _quiet(bot_mod, monkeypatch)
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    monkeypatch.setattr(bot_mod.gemini_en, "generate_description", lambda *a, **k: "d")
    monkeypatch.setattr(bot_mod, "_remove_published_content", lambda d: None)
    v, t = _video(tmp_path, "later")
    publish_state.record_upload("youtube:en")                                 # something just went out
    bot_mod._register_deferred(1, 1, "later", "en", "Other", v, t, vk_only=False)
    entry = bot_mod.deferred_publishes[0]
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert yt.calls == [] and entry in bot_mod.deferred_publishes and entry.get("attempts", 0) == 0   # waiting, not failing
    publish_state.record_upload("youtube:en", when=0)                         # the gap has passed
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert yt.calls == ["later"] and bot_mod.deferred_publishes == []


# ── the daily cap does not block finishing a video that is already out ────────
def test_a_video_already_on_vk_reaches_youtube_although_vk_used_up_the_cap(bot_mod, tmp_path, monkeypatch):
    """13 Nov: YouTube RU had a dead token, VK uploads used up the RU cap, and after
    /youtube_auth the four videos already on VK could not reach YouTube until the next day."""
    _quiet(bot_mod, monkeypatch)
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_ru", yt)
    monkeypatch.setattr(bot_mod, "vk_uploader", None)                       # VK already done for this video
    monkeypatch.setattr(bot_mod, "_remove_published_content", lambda d: None)
    monkeypatch.setattr(bot_mod, "_fully_published", lambda b, l: bool((bot_mod.last_result.get(f"{b}:{l}") or {}).get("youtube")))
    for _ in range(bot_mod.DAILY_VIDEO_CAP):
        bot_mod._record_publish("ru")                                       # the cap was used up by VK uploads
    v, t = _video(tmp_path, "on_vk_already", lang="ru")
    bot_mod._register_deferred(1, 1, "on_vk_already", "ru", "Auto Detail", v, t, vk_only=False)
    entry = bot_mod.deferred_publishes[0]
    entry["vk"] = {"success": True, "url": "https://vk.com/video-5_1"}
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert yt.calls == ["on_vk_already"] and bot_mod.deferred_publishes == []
    assert bot_mod._publishes_today("ru") == bot_mod.DAILY_VIDEO_CAP        # not counted a second time


def test_a_video_not_out_anywhere_still_waits_for_the_cap(bot_mod, tmp_path, monkeypatch):
    _quiet(bot_mod, monkeypatch)
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_ru", yt)
    for _ in range(bot_mod.DAILY_VIDEO_CAP):
        bot_mod._record_publish("ru")
    v, t = _video(tmp_path, "brand_new", lang="ru")
    bot_mod._register_deferred(1, 1, "brand_new", "ru", "Auto Detail", v, t, vk_only=False)
    asyncio.run(bot_mod._flush_one_deferred(bot_mod.deferred_publishes[0]))
    assert yt.calls == [] and len(bot_mod.deferred_publishes) == 1
