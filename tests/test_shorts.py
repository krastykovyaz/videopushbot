import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image

from pipeline import shorts
from pipeline import step04_frames as s4

GOOD = {"title": "Почему Lada дороже?", "segments": [
    {"speaker": "host1", "text": " ".join(["слово"] * 22)},
    {"speaker": "host2", "text": " ".join(["слово"] * 22)},
    {"speaker": "host1", "text": " ".join(["слово"] * 22)},
    {"speaker": "host2", "text": " ".join(["слово"] * 22)},
]}


def test_valid_teaser_script_is_accepted_and_speakers_normalised():
    data = json.loads(json.dumps(GOOD))
    data["segments"][0]["speaker"] = "Host 1"
    data["segments"][1]["speaker"] = "???"
    script = shorts.parse_short_script("```json\n" + json.dumps(data) + "\n```")
    assert script and [s["speaker"] for s in script["segments"]] == ["host1", "host2", "host1", "host2"]


@pytest.mark.parametrize("bad", [
    "not json",
    json.dumps({"title": "x", "segments": "no"}),
    json.dumps({"title": "x", "segments": GOOD["segments"][:2]}),                       # too few lines
    json.dumps({"title": "x", "segments": [{"speaker": "host1", "text": "мало слов"}] * 4}),   # too few words
    json.dumps({"title": "x", "segments": [{"speaker": "host1", "text": " ".join(["слово"] * 60)}] * 4}),  # a minute and a half
    json.dumps({"title": "x", "segments": [{"speaker": "host1", "text": ""}] * 4}),
])
def test_unusable_teaser_scripts_are_rejected(bad):
    assert shorts.parse_short_script(bad) is None


def test_gemini_failure_means_no_script(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(shorts.gemini_models, "generate_text", boom)
    assert shorts.generate_short_script({"title": "t", "segments": []}) is None


def test_second_model_is_tried_when_the_first_answer_is_unusable(monkeypatch):
    answers = iter(["garbage", json.dumps(GOOD)])
    calls = []
    def fake(prompt, **kw):
        calls.append(sorted(kw["exclude"]))
        return type("R", (), {"text": next(answers), "requested": f"m{len(calls)}", "answered": f"m{len(calls)}"})()
    monkeypatch.setattr(shorts.gemini_models, "generate_text", fake)
    script = shorts.generate_short_script({"title": "T", "key_points": ["a", "b"], "segments": [{"text": "x"}]})
    assert script and script["key_points"] == ["a", "b"] and calls == [[], ["m1"]]


def test_pictures_are_spread_over_the_lines_in_order(tmp_path):
    imgs = []
    for n in range(3):
        p = tmp_path / f"{n}.png"
        Image.new("RGB", (300, 200), (n * 80, 50, 50)).save(p)
        imgs.append({"path": str(p), "caption": f"c{n}", "kind": None})
    long_script = {"segments": [{"image_path": i["path"], "image_caption": i["caption"]} for i in imgs] +
                               [{"image_path": imgs[0]["path"]}, {"image_path": str(tmp_path / "gone.png")}, {"image_path": None}]}
    picked = shorts.pick_images(long_script)
    assert [i["caption"] for i in picked] == ["c0", "c1", "c2"]                  # no repeats, missing files dropped
    script = json.loads(json.dumps(GOOD))
    shorts.attach_images(script, picked)
    assert [s["image_caption"] for s in script["segments"]] == ["c0", "c0", "c1", "c2"]   # 3 pictures over 4 lines, in order
    shorts.attach_images(script, [])
    assert all(s["image_path"] is None for s in script["segments"])


def _timeline(script, kind=None, path=None):
    t, out = 0, []
    for n, s in enumerate(script["segments"]):
        dur = 5000 + n * 700
        out.append({"seg_id": n, "speaker": s["speaker"], "text": s["text"], "start_ms": t, "end_ms": t + dur,
                    "duration_ms": dur, "image_path": path, "image_caption": "", "image_kind": kind})
        t += dur + 300
    return out


def test_frames_are_vertical_and_cover_each_line_exactly(tmp_path):
    script = dict(GOOD, key_points=["один", "два", "три"])
    tl = _timeline(script)
    shorts.build_short_frames(script, tl, tmp_path, "ru")
    for entry in tl:
        assert entry["frames"] and sum(f["duration_ms"] for f in entry["frames"]) == entry["duration_ms"]
        assert Image.open(entry["frames"][0]["path"]).size == (1080, 1920)


def test_a_paper_figure_is_zoomed_across_the_frames_of_a_line(tmp_path):
    fig = tmp_path / "fig.png"
    img = Image.new("RGB", (2400, 800), (255, 255, 255))
    for x in range(100, 2300, 90):
        img.paste((20, 20, 120), (x, 100, x + 40, 700))
    img.save(fig)
    script = dict(GOOD, segments=[dict(s, text=" ".join(["длинное слово"] * 40)) for s in GOOD["segments"]])
    tl = _timeline(script, "figure", str(fig))
    shorts.build_short_frames(script, tl, tmp_path, "ru")
    frames = tl[0]["frames"]
    assert len(frames) > 2
    views = {Image.open(f["path"]).crop(shorts.VIS_BOX).tobytes() for f in frames}
    assert len(views) == len(frames)                                       # a different view in every frame


def test_make_short_returns_the_video_and_swallows_failures(tmp_path, monkeypatch):
    long_script = {"title": "Полный выпуск", "key_points": ["a"], "segments": [{"text": "x"}]}
    monkeypatch.setattr(shorts, "generate_short_script", lambda ls, lang: json.loads(json.dumps(GOOD)))
    monkeypatch.setattr(shorts, "generate_tts", lambda script, d, lang: (_timeline(script), 0))
    built = {}
    def fake_build(frames_dir, timeline, d, size, output_name):
        built.update(size=size, name=output_name)
        out = Path(d) / output_name
        out.write_bytes(b"mp4")
        return out
    monkeypatch.setattr(shorts, "build_video", fake_build)
    made = shorts.make_short(long_script, tmp_path, "ru")
    assert made and Path(made["video_path"]).exists() and made["title"] == "Почему Lada дороже?"
    assert built == {"size": (1080, 1920), "name": "short.mp4"} and 20 < made["seconds"] < 60

    def robot(*a, **k):
        raise RuntimeError("robot voice")
    monkeypatch.setattr(shorts, "generate_tts", robot)
    assert shorts.make_short(long_script, tmp_path, "ru") is None          # a failing short never raises
    monkeypatch.setattr(shorts, "generate_short_script", lambda ls, lang: None)
    assert shorts.make_short(long_script, tmp_path, "ru") is None


# ── VK upload and the bot hook ───────────────────────────────────────────────
def test_vk_clip_falls_back_to_a_regular_video(tmp_path, monkeypatch):
    from common import vk_uploader
    up = vk_uploader.VKUploader("t")
    f = tmp_path / "s.mp4"
    f.write_bytes(b"x" * 10)
    def api(method, params):
        if method == "shortVideo.create":
            raise Exception("VK API error 3: Unknown method")
        raise AssertionError(method)
    monkeypatch.setattr(up, "_api", api)
    monkeypatch.setattr(up, "upload_video", lambda *a, **k: {"success": True, "url": "https://vk.com/video-1_2"})
    res = up.upload_short(str(f), "T", "D", owner_id=-5)
    assert res["success"] and res["kind"] == "video"


def test_vk_clip_success_returns_a_clip_url(tmp_path, monkeypatch):
    from common import vk_uploader
    up = vk_uploader.VKUploader("t")
    f = tmp_path / "s.mp4"
    f.write_bytes(b"x" * 10)
    seen = {}
    monkeypatch.setattr(up, "_api", lambda m, p: seen.update(method=m, params=p) or
                        {"upload_url": "https://u/x", "owner_id": -5, "video_id": 77})
    monkeypatch.setattr(vk_uploader.requests, "post", lambda url, **k: type("R", (), {"status_code": 200})())
    res = up.upload_short(str(f), "T", "D", owner_id=-5)
    assert res == {"success": True, "video_id": 77, "url": "https://vk.com/clip-5_77", "kind": "clip"}
    assert seen["method"] == "shortVideo.create" and seen["params"]["group_id"] == 5 and seen["params"]["file_size"] == 10


class _Uploader:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def upload_short(self, path, title, description, owner_id=None):
        self.calls.append((path, title, description, owner_id))
        return {"success": self.ok, "url": "https://vk.com/clip-5_9", "kind": "clip", "error": None if self.ok else "x"}


def _setup(bot_mod, tmp_path, monkeypatch, category="Auto Detail", lang="ru", vk_ok=True):
    from queue_worker import Job
    job_dir = tmp_path / "20261105_100000_000001" / "ru"
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "script.json").write_text(json.dumps({"title": "T", "segments": []}))
    job = Job(job_id="j", user_id=1, chat_id=1, pdf_path=job_dir / "i.pdf", job_dir=job_dir, lang=lang, progress_fn=None)
    base = job_dir.parent.name
    bot_mod.last_result[f"{base}:ru"] = {"vk": {"success": vk_ok, "url": "https://vk.com/video-5_1"},
                                         "youtube": {"success": True, "url": "https://youtu.be/abc"}}
    uploader = _Uploader()
    monkeypatch.setattr(bot_mod, "vk_uploader", uploader)
    monkeypatch.setitem(bot_mod.config_ru2.CONFIG["vk"]["channels"], category, -5)
    sent = []
    async def fake_send(chat, text, **k):
        sent.append(text)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    video = tmp_path / "short.mp4"
    video.write_bytes(b"v")
    monkeypatch.setattr("pipeline.shorts.make_short",
                        lambda script, d, lang: {"video_path": video, "title": "Зацепка", "seconds": 48.0})
    return job, base, uploader, sent


def test_auto_episode_gets_a_vk_short_with_links_to_the_full_video(bot_mod, tmp_path, monkeypatch):
    job, base, uploader, sent = _setup(bot_mod, tmp_path, monkeypatch)
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))
    (path, title, description, owner), = uploader.calls
    assert owner == -5 and title == "Зацепка"
    assert "https://vk.com/video-5_1" in description and "https://youtu.be/abc" in description
    assert "https://t.me/autoanalitic" in description
    assert sent and "clip-5_9" in sent[0]
    assert bot_mod._publishes_today("vk_short") == 1
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))     # a retry of the same job: no second short
    assert len(uploader.calls) == 1


def test_no_short_for_other_categories_or_without_a_vk_link_or_over_the_cap(bot_mod, tmp_path, monkeypatch):
    job, base, uploader, _ = _setup(bot_mod, tmp_path, monkeypatch, category="AI Paper Review")
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "AI Paper Review"))
    assert uploader.calls == []

    job, base, uploader, _ = _setup(bot_mod, tmp_path, monkeypatch, vk_ok=False)
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))     # full video not on VK: nothing to link to
    assert uploader.calls == []

    job, base, uploader, _ = _setup(bot_mod, tmp_path, monkeypatch)
    for _ in range(bot_mod.VK_SHORTS_DAILY_CAP):
        bot_mod._record_publish("vk_short")
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))
    assert uploader.calls == []

    monkeypatch.setattr(bot_mod, "VK_SHORTS_ENABLED", False)
    bot_mod.daily_publish_count.clear()
    job, base, uploader, _ = _setup(bot_mod, tmp_path, monkeypatch)
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))
    assert uploader.calls == []


def test_a_failed_short_never_breaks_the_job(bot_mod, tmp_path, monkeypatch):
    job, base, uploader, sent = _setup(bot_mod, tmp_path, monkeypatch)
    monkeypatch.setattr("pipeline.shorts.make_short", lambda *a: None)
    asyncio.run(bot_mod._publish_vk_short(1, job.job_dir, base, "Auto Detail"))
    assert uploader.calls == [] and bot_mod._publishes_today("vk_short") == 0


def test_a_video_published_later_from_the_deferred_queue_still_gets_its_short(bot_mod, tmp_path, monkeypatch):
    job, base, uploader, sent = _setup(bot_mod, tmp_path, monkeypatch)
    video = job.job_dir / "output_video.mp4"
    thumb = job.job_dir / "thumbnail.png"
    video.write_bytes(b"v"); thumb.write_bytes(b"t")
    entry = {"chat_id": 1, "user_id": 1, "base_job_id": base, "lang": "ru", "category": "Auto Detail",
             "video_path": str(video), "thumb_path": str(thumb), "vk_only": False, "attempts": 0}
    bot_mod.deferred_publishes.append(entry)
    async def published(*a, **k):                 # the retry loop's upload "succeeds"
        return True
    monkeypatch.setattr(bot_mod, "_publish", published)
    monkeypatch.setattr(bot_mod, "_fully_published", lambda b, l: True)
    monkeypatch.setattr(bot_mod, "_remove_published_content", lambda d: None)
    monkeypatch.setattr(bot_mod, "_save_deferred_publishes", lambda: None)

    monkeypatch.setattr(bot_mod.job_queue, "is_idle", lambda: False)      # a job is rendering: no short
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert uploader.calls == [] and entry not in bot_mod.deferred_publishes

    bot_mod.deferred_publishes.append(entry)
    monkeypatch.setattr(bot_mod.job_queue, "is_idle", lambda: True)
    asyncio.run(bot_mod._flush_one_deferred(entry))
    assert len(uploader.calls) == 1 and "https://vk.com/video-5_1" in uploader.calls[0][2]


def test_vk_clip_with_an_unexpected_reply_falls_back_with_a_clear_reason(tmp_path, monkeypatch, caplog):
    import logging
    from common import vk_uploader
    up = vk_uploader.VKUploader("t")
    f = tmp_path / "s.mp4"
    f.write_bytes(b"x" * 10)
    monkeypatch.setattr(up, "_api", lambda m, p: {"something": "else"})
    monkeypatch.setattr(up, "upload_video", lambda *a, **k: {"success": True, "url": "https://vk.com/video-1_2"})
    with caplog.at_level(logging.INFO):
        res = up.upload_short(str(f), "T", "D", owner_id=-5)
    assert res["kind"] == "video" and "no upload_url/video_id" in caplog.text and "['something']" in caplog.text


def test_vk_clip_upload_that_answers_with_an_error_body_falls_back(tmp_path, monkeypatch):
    from common import vk_uploader
    up = vk_uploader.VKUploader("t")
    f = tmp_path / "s.mp4"
    f.write_bytes(b"x" * 10)
    monkeypatch.setattr(up, "_api", lambda m, p: {"upload_url": "https://u/x", "owner_id": -5, "video_id": 7})
    monkeypatch.setattr(vk_uploader.requests, "post",
                        lambda url, **k: type("R", (), {"status_code": 200, "text": '{"error": "bad file"}'})())
    monkeypatch.setattr(up, "upload_video", lambda *a, **k: {"success": True, "url": "https://vk.com/video-1_3"})
    assert up.upload_short(str(f), "T", "D", owner_id=-5)["kind"] == "video"
