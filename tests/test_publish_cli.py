"""publish_from_urls.py shares the bot's daily cap and does not publish a URL twice."""
import asyncio
import json
from pathlib import Path

import pytest

from common import publish_state


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_state, "DAILY_PUBLISH_COUNT_FILE", tmp_path / "count.json")
    monkeypatch.setattr(publish_state, "PUBLISHED_URLS_FILE", tmp_path / "urls.json")
    monkeypatch.setattr(publish_state, "LAST_UPLOAD_FILE", tmp_path / "last.json")
    return tmp_path


def test_counter_matches_the_bots_file_format_and_keeps_other_counts(state):
    (state / "count.json").write_text(json.dumps({"2020-01-01": {"ru": 3}}))
    assert publish_state.publishes_today("ru") == 0
    publish_state.record_publish("ru")
    publish_state.record_publish("ru")
    publish_state.record_publish("en")
    data = json.loads((state / "count.json").read_text())
    assert data[publish_state.today_key()] == {"ru": 2, "en": 1} and data["2020-01-01"] == {"ru": 3}
    assert publish_state.publishes_today("ru") == 2 and publish_state.publishes_today("en") == 1


def test_the_bot_reads_what_the_cli_wrote(bot_mod, state, monkeypatch):
    monkeypatch.setattr(bot_mod, "daily_publish_count", {})
    publish_state.record_publish("ru")
    bot_mod.daily_publish_count.update(json.loads((state / "count.json").read_text()))
    assert bot_mod._publishes_today("ru") == 1


def test_a_broken_state_file_is_treated_as_empty(state):
    (state / "count.json").write_text("{not json")
    assert publish_state.publishes_today("ru") == 0
    publish_state.record_publish("ru")                      # and is replaced by a valid one
    assert publish_state.publishes_today("ru") == 1


def test_published_urls_are_remembered(state):
    assert not publish_state.already_published("https://a/1.pdf")
    publish_state.mark_published("https://a/1.pdf")
    assert publish_state.already_published("https://a/1.pdf") and not publish_state.already_published("https://a/2.pdf")


@pytest.fixture
def cli(bot_mod, state, tmp_path, monkeypatch):
    import publish_from_urls as cli_mod
    calls = {"pipeline": [], "upload": []}
    monkeypatch.setattr(cli_mod, "is_suitable_pdf_url", lambda url: (True, ""))
    monkeypatch.setattr(cli_mod, "download_pdf", lambda url, dest: Path(dest).write_bytes(b"%PDF"))
    monkeypatch.setattr(cli_mod, "extract_pdf", lambda *a, **k: [{"text": "t", "images": []}])
    async def fake_pipeline(job):
        calls["pipeline"].append(job.lang)
        video, thumb = job.job_dir / "v.mp4", job.job_dir / "t.png"
        video.write_bytes(b"v"); thumb.write_bytes(b"t")
        return video, thumb
    monkeypatch.setattr(cli_mod, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(cli_mod, "load_script_title_and_points", lambda d: ("Заголовок", ["a"]))
    class Gemini:
        def classify_topic(self, *a): return "AI Paper Review"
        def generate_description(self, *a, **k): return "описание"
    class YT:
        def __init__(self, ok=True): self.ok = ok
        def upload_video(self, *a, **k):
            calls["upload"].append("yt")
            return {"success": self.ok, "url": "https://y/1"}
    return cli_mod, calls, Gemini(), YT


def _run(cli_mod, gemini, yt, tmp_path, url="https://a/1.pdf", **kw):
    return asyncio.run(cli_mod.process_url(1, url, tmp_path / "ws", gemini, gemini, yt, yt, None, False, **kw))


def test_a_url_is_skipped_when_the_daily_cap_is_already_reached(cli, tmp_path):
    cli_mod, calls, gemini, YT = cli
    for _ in range(publish_state.DAILY_VIDEO_CAP):
        publish_state.record_publish("ru")
    res = _run(cli_mod, gemini, YT(), tmp_path)
    assert res["status"] == "skipped" and "daily cap" in res["reason"]
    assert calls["pipeline"] == [] and calls["upload"] == []              # no minutes of rendering for nothing
    assert not (tmp_path / "ws" / "x").exists()


def test_ignore_cap_publishes_anyway(cli, tmp_path):
    cli_mod, calls, gemini, YT = cli
    for _ in range(publish_state.DAILY_VIDEO_CAP):
        publish_state.record_publish("ru")
    res = _run(cli_mod, gemini, YT(), tmp_path, ignore_cap=True)
    assert res["status"] == "processed" and calls["upload"] == ["yt", "yt"]


def test_a_successful_upload_is_counted_and_remembered_then_skipped_next_time(cli, tmp_path):
    cli_mod, calls, gemini, YT = cli
    assert _run(cli_mod, gemini, YT(), tmp_path)["status"] == "processed"
    assert publish_state.publishes_today("ru") == 1 and publish_state.publishes_today("en") == 1
    assert publish_state.already_published("https://a/1.pdf")
    again = _run(cli_mod, gemini, YT(), tmp_path)
    assert again == {"url": "https://a/1.pdf", "status": "skipped", "reason": "already published"}
    assert len(calls["upload"]) == 2                                      # not uploaded a second time
    held = _run(cli_mod, gemini, YT(), tmp_path, republish=True)                 # same channels, minutes later
    assert held["status"] == "skipped" and "pause" in held["reason"]
    assert _run(cli_mod, gemini, YT(), tmp_path, republish=True, ignore_cap=True)["status"] == "processed"


def test_a_failed_upload_is_not_counted_or_remembered(cli, tmp_path):
    cli_mod, calls, gemini, YT = cli
    _run(cli_mod, gemini, YT(ok=False), tmp_path)
    assert publish_state.publishes_today("ru") == 0 and not publish_state.already_published("https://a/1.pdf")


# ── a pause between two uploads to the same channel ───────────────────────────
def test_a_channel_slot_closes_for_the_gap_after_an_upload(state, tmp_path, monkeypatch):
    monkeypatch.setattr(publish_state, "LAST_UPLOAD_FILE", tmp_path / "last.json")
    monkeypatch.setattr(publish_state, "MIN_GAP_HOURS", 3)
    assert publish_state.slot_open("youtube:ru")                         # never uploaded: open
    publish_state.record_upload("youtube:ru", when=1_000_000)
    assert not publish_state.slot_open("youtube:ru", now=1_000_000 + 2 * 3600)
    assert publish_state.slot_open("youtube:ru", now=1_000_000 + 3 * 3600)
    assert publish_state.slot_open("youtube:en", now=1_000_000 + 60)     # another channel is not affected
    assert publish_state.next_slot("youtube:ru") == 1_000_000 + 3 * 3600


def test_the_cli_waits_for_the_channel_slot_too(cli, tmp_path, monkeypatch):
    cli_mod, calls, gemini, YT = cli
    publish_state.record_upload("youtube:en")                            # an EN video went out a moment ago
    res = _run(cli_mod, gemini, YT(), tmp_path)
    assert res["status"] == "skipped" and "pause" in res["reason"] and calls["pipeline"] == []
    assert _run(cli_mod, gemini, YT(), tmp_path, ignore_cap=True)["status"] == "processed"
