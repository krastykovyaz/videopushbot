"""Russian videos are kept for the browser upload to RuTube, each one only once."""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from common import rutube_outbox


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    monkeypatch.setattr(rutube_outbox, "DONE_FILE", tmp_path / "rutube_done.json")
    monkeypatch.setattr(rutube_outbox, "ENABLED", True)
    video = tmp_path / "output_video.mp4"
    video.write_bytes(b"v" * 100)
    return tmp_path / "ws", video


def test_a_video_is_added_once_and_survives_the_cleanup_of_its_job(outbox):
    ws, video = outbox
    assert rutube_outbox.add(ws, "20261216_100000_1", video, "T", "D", "Auto Detail") is True
    assert rutube_outbox.add(ws, "20261216_100000_1", video, "T", "D", "Auto Detail") is False
    video.unlink()
    (item,) = rutube_outbox.pending(ws)
    assert item["title"] == "T" and item["category"] == "Auto Detail" and Path(item["video"]).read_bytes() == b"v" * 100


def test_an_uploaded_video_never_comes_back(outbox):
    ws, video = outbox
    rutube_outbox.add(ws, "20261216_100000_1", video, "T", "D", "C")
    rutube_outbox.mark_done(ws, "20261216_100000_1")
    assert rutube_outbox.pending(ws) == []
    assert rutube_outbox.add(ws, "20261216_100000_1", video, "T", "D", "C") is False


def test_only_the_newest_are_kept_and_half_written_entries_are_ignored(outbox, monkeypatch):
    ws, video = outbox
    monkeypatch.setattr(rutube_outbox, "KEEP", 2)
    for n in range(4):
        rutube_outbox.add(ws, f"20261216_10000{n}_1", video, f"T{n}", "D", "C")
    (rutube_outbox.outbox_dir(ws) / "broken").mkdir()
    assert [i["title"] for i in rutube_outbox.pending(ws)] == ["T2", "T3"]


def test_publishing_puts_russian_videos_only_into_the_outbox(bot_mod, outbox, monkeypatch):
    from conftest import make_job
    added = []
    monkeypatch.setattr(bot_mod.rutube_outbox, "add", lambda ws, job, *a: added.append(job))
    monkeypatch.setattr(bot_mod, "yt_ru", None)
    monkeypatch.setattr(bot_mod, "yt_en", None)
    monkeypatch.setattr(bot_mod, "vk_uploader", None)

    async def send(*a, **k):
        pass
    monkeypatch.setattr(bot_mod.client, "send_file", send)
    monkeypatch.setattr(bot_mod.client, "send_message", send)
    monkeypatch.setattr(bot_mod.gemini_ru, "generate_description", lambda *a, **k: "D")
    monkeypatch.setattr(bot_mod.gemini_en, "generate_description", lambda *a, **k: "D")
    jd = make_job(bot_mod.WORKSPACE, "rt1", ("ru", "en"))
    for lang in ("ru", "en"):
        (jd / lang / "script.json").write_text(json.dumps({"title": "T", "key_points": []}))
        asyncio.run(bot_mod._publish(1, 1, f"rt1{lang}", lang, "Auto Detail",
                                     jd / lang / "output_video.mp4", jd / lang / "thumbnail.png"))
    assert added == ["rt1ru"]


def test_the_compressed_copy_stays_under_the_browser_limit():
    spec = importlib.util.spec_from_file_location("fetch", Path(__file__).parent.parent / "deploy/rutube/fetch.py")
    fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch)
    for seconds in (45, 355, 480, 600):
        kbps = fetch.video_kbps(seconds)
        assert (kbps + fetch.AUDIO_KBPS) * 1000 * seconds / 8 < 10_000_000
    assert fetch.video_kbps(1800) < fetch.MIN_VIDEO_KBPS          # half an hour: skipped, not mangled


def _fetch():
    spec = importlib.util.spec_from_file_location("fetch", Path(__file__).parent.parent / "deploy/rutube/fetch.py")
    fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch)
    return fetch


def test_an_encoder_that_overshoots_is_retried_until_the_file_fits(tmp_path, monkeypatch):
    fetch = _fetch()
    target, rates = tmp_path / "upload.mp4", []

    def ffmpeg(cmd, **_):
        if "copy" in cmd:
            size = fetch.TARGET_BYTES + 1
        elif "2" in cmd:
            rates.append(int(cmd[cmd.index("-b:v") + 1][:-1]))
            size = fetch.TARGET_BYTES * 12 // 10 if len(rates) == 1 else fetch.TARGET_BYTES - 1
        else:
            return
        with open(target, "wb") as f:
            f.truncate(size)

    monkeypatch.setattr(fetch.subprocess, "run", ffmpeg)
    fetch.compress(tmp_path / "in.mp4", target, 300)
    assert len(rates) == 2 and rates[1] < rates[0] and target.stat().st_size <= fetch.TARGET_BYTES
