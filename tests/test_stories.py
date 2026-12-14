"""EN "The Economist" is published as a vertical story of at most 45 s; everything else is unchanged."""
import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image

from common.story_mode import is_story
from pipeline import shorts, stories


@pytest.mark.parametrize("lang, category, expected", [
    ("en", "The Economist", True),
    ("ru", "The Economist", False),                 # RU keeps its full episode
    ("en", "Crypto Ideas", False), ("en", "AI Paper Review", False), ("en", "GPMorgan report debates", False),
    ("en", None, False),
])
def test_only_the_english_economist_is_a_story(lang, category, expected):
    assert is_story(lang, category) is expected


def _words(n):
    return " ".join(["word"] * n)


def _script_json(n_words, lines=4, **extra):
    return json.dumps({"title": "T", "key_points": ["a", "b"], **extra, "segments": [
        {"speaker": "host1" if i % 2 == 0 else "host2", "text": _words(n_words // lines)} for i in range(lines)]})


def test_story_script_limits_follow_the_word_budget():
    ok = shorts.parse_short_script(_script_json(80), "en", min_words=30, max_words=95, min_segments=3, max_segments=8)
    assert ok and ok["key_points"] == ["a", "b"]
    assert shorts.parse_short_script(_script_json(120), "en", min_words=30, max_words=95,
                                     min_segments=3, max_segments=8) is None        # too long for a story
    assert shorts.parse_short_script(_script_json(80), "en") is not None            # teaser defaults unchanged


def test_charts_come_first_and_missing_files_are_skipped(tmp_path):
    paths = []
    for name in ("a", "b", "c", "d"):
        p = tmp_path / f"{name}.png"
        Image.new("RGB", (10, 10)).save(p)
        paths.append(str(p))
    blocks = [{"images": [{"path": paths[0], "caption": "", "kind": "figure"},
                          {"path": str(tmp_path / "gone.png"), "caption": "", "kind": "figure"}]},
              {"images": [{"path": paths[1], "caption": "", "kind": "page"},
                          {"path": paths[2], "caption": "c", "kind": "chart"},
                          {"path": paths[3], "caption": "", "kind": "figure"}]}]
    got = [i["path"] for i in stories.pick_block_images(blocks)]
    assert got == [paths[2], paths[0], paths[1]]


@pytest.fixture
def fake_render(monkeypatch, tmp_path):
    """Stubs voice, frames and ffmpeg; the length of each try comes from `lengths`."""
    state = {"tries": [], "lengths": []}

    def fake_script(content, max_words):
        state["tries"].append(max_words)
        return {"title": "A story", "key_points": ["x"], "segments": [
            {"id": 1, "speaker": "host1", "text": "one"}, {"id": 2, "speaker": "host2", "text": "two"},
            {"id": 3, "speaker": "host1", "text": "three"}]}

    def fake_tts(script, job_dir, lang):
        total = state["lengths"][len(state["tries"]) - 1]
        each = int(total * 1000 / 3) - stories.PAUSE_BETWEEN_MS
        return [{"seg_id": i, "speaker": "host1", "text": "x", "duration_ms": each} for i in range(3)], 0

    def fake_video(frames_dir, timeline, job_dir, size, output_name):
        assert size == (1080, 1920)
        out = Path(job_dir) / output_name
        out.write_bytes(b"v")
        return out

    monkeypatch.setattr(stories, "generate_story_script", fake_script)
    monkeypatch.setattr(stories, "generate_tts", fake_tts)
    monkeypatch.setattr(stories.shorts, "build_short_frames", lambda *a, **k: tmp_path)
    monkeypatch.setattr(stories, "build_video", fake_video)
    return state


def test_a_story_that_fits_is_rendered_and_described(fake_render, tmp_path):
    fake_render["lengths"] = [41.0]
    video, script, seconds = stories.make_story([{"page": 0, "text": "article", "images": []}], tmp_path)
    assert video.name == "output_video.mp4" and 40.9 < seconds < 41.1
    assert fake_render["tries"] == [85]
    saved = json.loads((tmp_path / "script.json").read_text())      # title/key points for the description
    assert saved["title"] == "A story"


def test_a_story_over_45_seconds_is_rewritten_shorter(fake_render, tmp_path):
    fake_render["lengths"] = [52.0, 47.0, 43.0]
    _, _, seconds = stories.make_story([{"page": 0, "text": "article", "images": []}], tmp_path)
    assert fake_render["tries"] == [85, 72, 60] and seconds <= 45


def test_a_story_that_never_fits_fails_instead_of_publishing(fake_render, tmp_path):
    fake_render["lengths"] = [60.0, 55.0, 50.0]
    with pytest.raises(RuntimeError, match="45"):
        stories.make_story([{"page": 0, "text": "article", "images": []}], tmp_path)
    assert not (tmp_path / "output_video.mp4").exists()


# ── bot wiring ───────────────────────────────────────────────────────────────
@pytest.fixture
def queued(bot_mod, monkeypatch, tmp_path):
    jobs = []

    async def enqueue(job):
        jobs.append(job)

    async def send(*a, **k):
        pass
    monkeypatch.setattr(bot_mod.job_queue, "enqueue", enqueue)
    monkeypatch.setattr(bot_mod.client, "send_message", send)
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path / "ws")
    return jobs


def test_jobs_are_marked_as_stories_only_for_en_economist(bot_mod, queued, tmp_path):
    job_dir = tmp_path / "ws" / "1" / "j1"
    job_dir.mkdir(parents=True)
    bot_mod.job_category["j1"] = "The Economist"
    asyncio.run(bot_mod._enqueue_langs_webpage(1, 1, [], job_dir, ["ru", "en"]))
    assert {j.lang: j.story for j in queued} == {"ru": False, "en": True}

    queued.clear()
    job_dir2 = tmp_path / "ws" / "1" / "j2"
    job_dir2.mkdir(parents=True)
    bot_mod.job_category["j2"] = "Crypto Ideas"
    asyncio.run(bot_mod._enqueue_langs_webpage(1, 1, [], job_dir2, ["ru", "en"]))
    assert {j.lang: j.story for j in queued} == {"ru": False, "en": False}


def test_a_restored_story_job_is_still_a_story(bot_mod, queued, tmp_path):
    jd = tmp_path / "ws" / "1" / "j3"
    (jd / "en").mkdir(parents=True)
    (jd / "extracted").mkdir()
    (jd / "extracted" / "text_blocks.json").write_text("[]")
    bot_mod._save_pending_jobs.__globals__["pending_jobs"]["j3_en"] = {
        "job_id": "j3_en", "base_job_id": "j3", "user_id": 1, "chat_id": 1, "lang": "en",
        "job_dir": str(jd / "en"), "pdf_path": str(jd / "source_url.txt"), "webpage": True,
        "category": "The Economist", "channel_description": None, "source": None, "starts": 0}
    bot_mod._save_pending_jobs()
    restored, dropped = asyncio.run(bot_mod._restore_pending_jobs())
    assert (restored, dropped) == (1, 0) and queued[0].story is True


def test_a_story_goes_to_youtube_without_a_thumbnail_and_with_the_shorts_tag(bot_mod, monkeypatch, tmp_path):
    from conftest import make_job
    jd = make_job(bot_mod.WORKSPACE, "story1", ("en",))
    (jd / "en" / "script.json").write_text(json.dumps({"title": "T", "key_points": ["k"]}))
    uploads = []

    class YT:
        is_authorized = True

        def upload_video(self, video, title, description, thumbnail_path=None, playlist_id=None, **k):
            uploads.append({"description": description, "thumbnail": thumbnail_path, "playlist": playlist_id})
            return {"success": True, "url": "https://youtu.be/x", "video_id": "x"}
    monkeypatch.setattr(bot_mod, "yt_en", YT())

    async def fake_desc(*a, **k):
        return "About the economy"
    monkeypatch.setattr(bot_mod.gemini_en, "generate_description", lambda *a, **k: "About the economy")

    async def send(*a, **k):
        pass
    monkeypatch.setattr(bot_mod.client, "send_file", send)
    monkeypatch.setattr(bot_mod.client, "send_message", send)

    def run(category):
        asyncio.run(bot_mod._publish(1, 1, "story1", "en", category, jd / "en" / "output_video.mp4",
                                     jd / "en" / "thumbnail.png", force=True))
    run("The Economist")
    assert uploads[0]["thumbnail"] is None and uploads[0]["description"].endswith("#Shorts")

    bot_mod.last_result.clear()
    run("Crypto Ideas")                                             # a normal EN video: untouched
    assert uploads[1]["thumbnail"] and "#Shorts" not in uploads[1]["description"]
