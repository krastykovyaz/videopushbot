"""/publish_all: the whole publish queue now, ignoring cap and pause, never uploading twice."""
import asyncio
import json
import threading
from pathlib import Path

import pytest

from common import publish_state
from test_handler import _Event


class _YT:
    is_authorized = True

    def __init__(self, error=None, gate=None):
        self.calls, self.error, self.gate = [], error, gate

    def upload_video(self, video_path, title, *a, **k):
        self.calls.append(title)
        if self.gate:
            self.gate.wait(5)                       # an upload that takes a while
        if self.error:
            return {"success": False, "error": self.error}
        return {"success": True, "url": f"https://y/{len(self.calls)}"}


@pytest.fixture
def world(bot_mod, tmp_path, monkeypatch):
    sent = []
    async def send(*a, **k):
        sent.append(a[-1] if len(a) > 1 else "")
    monkeypatch.setattr(bot_mod.client, "send_message", send)
    monkeypatch.setattr(bot_mod.client, "send_file", send)
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path)
    monkeypatch.setattr(bot_mod, "vk_uploader", None)
    monkeypatch.setattr(bot_mod, "PUBLISH_ALL_SPACING_SECONDS", 0)
    monkeypatch.setattr(bot_mod, "publish_all_running", False)
    monkeypatch.setattr(bot_mod, "HANDLED_MESSAGES_FILE", tmp_path / "handled.json")
    monkeypatch.setattr(bot_mod, "handled_messages", [])
    monkeypatch.setattr(bot_mod.gemini_en, "generate_description", lambda *a, **k: "d")

    def queue(*names):
        for name in names:
            d = tmp_path / "1" / name / "en"
            d.mkdir(parents=True)
            (d / "script.json").write_text(json.dumps({"title": name, "key_points": ["a"]}))
            (d / "output_video.mp4").write_bytes(b"v"); (d / "thumbnail.png").write_bytes(b"t")
            bot_mod._register_deferred(1, 1, name, "en", "Other", d / "output_video.mp4", d / "thumbnail.png", vk_only=False)
    return bot_mod, queue, sent, tmp_path


def _cmd(bot_mod, text):
    ev = _Event(bot_mod, text=text)
    asyncio.run(bot_mod.handle_message(ev))
    return ev


def test_without_ok_it_only_shows_the_queue(world, monkeypatch):
    bot_mod, queue, sent, _ = world
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("first video", "second video")
    ev = _cmd(bot_mod, "/publish_all")
    assert yt.calls == [] and len(bot_mod.deferred_publishes) == 2
    assert "В очереди 2" in ev.replies[0] and "first video" in ev.replies[0] and "/publish_all ok" in ev.replies[0]


def test_an_empty_queue_says_so(world):
    bot_mod, queue, sent, _ = world
    assert "пуста" in _cmd(bot_mod, "/publish_all ok").replies[0]


def test_ok_publishes_everything_ignoring_cap_and_pause(world, monkeypatch):
    bot_mod, queue, sent, tmp = world
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("a", "b", "c", "d")
    for _ in range(bot_mod.DAILY_VIDEO_CAP):
        bot_mod._record_publish("en")                         # the cap is already used up
    publish_state.record_upload("youtube:en")                 # and something just went out
    ev = _cmd(bot_mod, "/publish_all ok")
    assert yt.calls == ["a", "b", "c", "d"] and bot_mod.deferred_publishes == []
    assert json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text()) == []
    assert "4 из 4" in ev.replies[-1]
    assert not (tmp / "1" / "a" / "en").exists()              # working files cleaned like a normal publish
    assert bot_mod.publishing_now == set() and bot_mod.publish_all_running is False


def test_the_retry_loop_does_not_upload_the_same_video_meanwhile(world, monkeypatch):
    bot_mod, queue, sent, _ = world
    gate = threading.Event()
    yt = _YT(gate=gate)
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("only one")
    entry = bot_mod.deferred_publishes[0]

    async def both():
        task = asyncio.create_task(bot_mod._handle_publish_all(_Event(bot_mod, text="x"), confirmed=True))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if yt.calls:
                break
        await bot_mod._flush_one_deferred(entry)              # the 30-minute loop fires mid-upload
        again = _Event(bot_mod, text="x")
        await bot_mod._handle_publish_all(again, confirmed=True)   # and a second /publish_all
        gate.set()
        await task
        await bot_mod._flush_one_deferred(entry)              # a pass that had the entry in its snapshot
        return again
    again = asyncio.run(both())
    assert yt.calls == ["only one"]                           # uploaded exactly once
    assert "уже идёт" in again.replies[0] and bot_mod.deferred_publishes == []


def test_publish_all_skips_what_the_retry_loop_is_uploading(world, monkeypatch):
    bot_mod, queue, sent, _ = world
    yt = _YT()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("busy", "free")
    bot_mod.publishing_now.add(("busy", "en"))
    ev = _cmd(bot_mod, "/publish_all ok")
    assert yt.calls == ["free"] and [e["base_job_id"] for e in bot_mod.deferred_publishes] == ["busy"]


def test_a_quota_refusal_stops_and_keeps_the_rest_queued(world, monkeypatch):
    bot_mod, queue, sent, _ = world
    yt = _YT(error="quotaExceeded: The request cannot be completed")
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("a", "b", "c")
    ev = _cmd(bot_mod, "/publish_all ok")
    assert yt.calls == ["a"] and len(bot_mod.deferred_publishes) == 3
    assert "квота" in ev.replies[-1] and "0 из 3" in ev.replies[-1]


def test_an_ordinary_failure_goes_on_with_the_next_one(world, monkeypatch):
    bot_mod, queue, sent, _ = world
    class Flaky(_YT):
        def upload_video(self, video_path, title, *a, **k):
            self.calls.append(title)
            return {"success": False, "error": "500 backend"} if title == "a" else {"success": True, "url": "https://y/1"}
    yt = Flaky()
    monkeypatch.setattr(bot_mod, "yt_en", yt)
    queue("a", "b")
    ev = _cmd(bot_mod, "/publish_all ok")
    assert yt.calls == ["a", "b"] and [e["base_job_id"] for e in bot_mod.deferred_publishes] == ["a"]
    assert "1 из 2" in ev.replies[-1] and "остались в очереди" in ev.replies[-1]
