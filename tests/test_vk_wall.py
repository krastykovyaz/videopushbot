"""Every RU video that reaches a VK group is also posted once on that group's wall."""
import asyncio
import json

from common.vk_uploader import VKUploader

GROUP = -231412734            # the Auto Detail group


class _VK:
    def __init__(self, wall_result=None):
        self.walls, self.wall_result = [], wall_result

    def upload_video(self, *a, **k):
        return {"success": True, "url": "https://vk.com/video-231412734_5", "owner_id": k["owner_id"], "video_id": 5}

    def post_to_wall(self, *a):
        self.walls.append(a)
        return self.wall_result or {"success": True, "url": "https://vk.com/wall-231412734_9"}


def _setup(bot_mod, tmp_path, monkeypatch, vk):
    sent = []

    async def fake_send(*a, **k):
        sent.append(a[-1] if len(a) > 1 else "")

    async def fake_file(chat, path, caption="", **k):
        sent.append(caption)

    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    monkeypatch.setattr(bot_mod.client, "send_file", fake_file)
    monkeypatch.setattr(bot_mod, "yt_ru", None)
    monkeypatch.setattr(bot_mod, "vk_uploader", vk)
    monkeypatch.setattr(bot_mod.rutube_outbox, "add", lambda *a: False)
    monkeypatch.setattr(bot_mod.gemini_ru, "generate_description", lambda *a, **k: "описание")
    d = tmp_path / "walljob" / "ru"
    d.mkdir(parents=True)
    (d / "script.json").write_text(json.dumps({"title": "Заголовок", "key_points": ["a"]}))
    (d / "output_video.mp4").write_bytes(b"v")
    (d / "thumbnail.png").write_bytes(b"t")
    return d / "output_video.mp4", d / "thumbnail.png", sent


def _publish(bot_mod, v, t, job="walljob"):
    return asyncio.run(bot_mod._publish(1, 1, job, "ru", "Auto Detail", v, t, force=True))


def test_the_video_is_posted_on_the_wall_of_its_group_only_once(bot_mod, tmp_path, monkeypatch):
    vk = _VK()
    v, t, sent = _setup(bot_mod, tmp_path, monkeypatch, vk)
    _publish(bot_mod, v, t)
    _publish(bot_mod, v, t)                                   # a retry must not post again
    assert vk.walls == [(GROUP, GROUP, 5, "Заголовок\n\nописание")]
    assert "https://vk.com/wall-231412734_9" in sent[0]


def test_a_failed_wall_post_is_reported_and_does_not_block_publishing(bot_mod, tmp_path, monkeypatch):
    vk = _VK(wall_result={"success": False, "error": "VK API error 15: Access denied"})
    v, t, sent = _setup(bot_mod, tmp_path, monkeypatch, vk)
    assert _publish(bot_mod, v, t, "walljob_fail") is True
    _publish(bot_mod, v, t, "walljob_fail")
    assert len(vk.walls) == 1 and "Access denied" in sent[0] and "vk.com/video-231412734_5" in sent[0]


def test_wall_posts_can_be_switched_off(bot_mod, tmp_path, monkeypatch):
    vk = _VK()
    v, t, _ = _setup(bot_mod, tmp_path, monkeypatch, vk)
    monkeypatch.setattr(bot_mod, "VK_WALL_POSTS_ENABLED", False)
    _publish(bot_mod, v, t, "walljob_off")
    assert vk.walls == []


def test_the_wall_result_survives_a_restart(bot_mod, tmp_path, monkeypatch):
    v, t, _ = _setup(bot_mod, tmp_path, monkeypatch, _VK())
    bot_mod._register_deferred(1, 1, "walljob_r", "ru", "Auto Detail", v, t, vk_only=False)
    _publish(bot_mod, v, t, "walljob_r")                      # YouTube is missing, so it stays queued
    entry = next(e for e in bot_mod.deferred_publishes if e["base_job_id"] == "walljob_r")
    assert entry["vk_wall"]["success"]
    bot_mod.last_result.clear()                               # as after a restart
    bot_mod._seed_last_result(entry)
    assert bot_mod.last_result["walljob_r:ru"]["vk_wall"]["success"]
    bot_mod.deferred_publishes.remove(entry)


def test_the_uploader_posts_as_the_group_and_retries_a_busy_api(monkeypatch):
    calls = []
    up = VKUploader("token")

    def api(method, params):
        calls.append((method, params))
        if len(calls) == 1:
            raise Exception("VK API error 6: Too many requests per second")
        return {"post_id": 7}

    monkeypatch.setattr(up, "_api", api)
    monkeypatch.setattr("common.vk_uploader.time.sleep", lambda s: None)
    result = up.post_to_wall(GROUP, GROUP, 5, "text")
    assert result == {"success": True, "post_id": 7, "url": "https://vk.com/wall-231412734_7"}
    method, params = calls[1]
    assert method == "wall.post" and params["from_group"] == 1 and params["owner_id"] == GROUP
    assert params["attachments"] == "video-231412734_5"


def test_the_uploader_does_not_retry_a_missing_right(monkeypatch):
    calls = []
    up = VKUploader("token")

    def api(method, params):
        calls.append(method)
        raise Exception("VK API error 15: Access denied")

    monkeypatch.setattr(up, "_api", api)
    assert up.post_to_wall(GROUP, GROUP, 5, "text")["success"] is False and calls == ["wall.post"]
