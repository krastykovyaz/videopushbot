import os
import stat

import pytest

from common import youtube_uploader as yu


class _Call:
    def __init__(self, log, name, result=None, fail_times=0):
        self.log, self.name, self.result, self.fail_times = log, name, result, fail_times

    def execute(self):
        self.log.append(self.name)
        if self.fail_times and self.log.count(self.name) <= self.fail_times:
            raise RuntimeError("403 forbidden")
        return self.result

    def next_chunk(self):
        self.log.append(self.name)
        return None, self.result


class _Service:
    def __init__(self, thumb_failures=0):
        self.log, self.bodies, self.thumb_failures = [], {}, thumb_failures

    def videos(self):
        svc = self
        class V:
            def insert(self, part, body, media_body):
                svc.bodies["video"] = body
                return _Call(svc.log, "insert", {"id": "VID123"})
        return V()

    def thumbnails(self):
        svc = self
        class T:
            def set(self, videoId, media_body):
                return _Call(svc.log, "thumbnail", {}, fail_times=svc.thumb_failures)
        return T()

    def playlistItems(self):
        svc = self
        class P:
            def insert(self, part, body):
                svc.bodies["playlist"] = body
                return _Call(svc.log, "playlist", {})
        return P()


@pytest.fixture
def uploader(tmp_path, monkeypatch):
    monkeypatch.setattr(yu, "MediaFileUpload", lambda *a, **k: object())
    monkeypatch.setattr(yu.time, "sleep", lambda s: None)
    up = yu.YouTubeUploader(str(tmp_path / "secrets.json"), str(tmp_path / "token.pickle"), privacy_status="public")
    return up, tmp_path


def test_without_a_token_nothing_is_uploaded(uploader):
    up, _ = uploader
    assert up.is_authorized is False
    assert up.upload_video("v.mp4", "T", "D") == {"success": False, "error": "YouTube not authorized — use /youtube_auth"}


def test_upload_sets_thumbnail_and_playlist(uploader):
    up, tmp = uploader
    up.youtube = _Service()
    thumb = tmp / "t.png"
    thumb.write_bytes(b"p")
    res = up.upload_video("v.mp4", "Заголовок", "Описание", thumbnail_path=str(thumb), playlist_id="PL1")
    assert res == {"success": True, "video_id": "VID123", "url": "https://www.youtube.com/watch?v=VID123"}
    assert up.youtube.log == ["insert", "thumbnail", "playlist"]
    assert up.youtube.bodies["video"]["status"]["privacyStatus"] == "public"
    assert up.youtube.bodies["video"]["snippet"]["title"] == "Заголовок"
    assert up.youtube.bodies["playlist"]["snippet"]["playlistId"] == "PL1"


def test_thumbnail_is_retried_once_and_never_fails_the_upload(uploader):
    up, tmp = uploader
    thumb = tmp / "t.png"
    thumb.write_bytes(b"p")
    up.youtube = _Service(thumb_failures=1)
    assert up.upload_video("v.mp4", "T", "D", thumbnail_path=str(thumb))["success"]
    assert up.youtube.log == ["insert", "thumbnail", "thumbnail"]             # failed, then worked
    up.youtube = _Service(thumb_failures=5)
    assert up.upload_video("v.mp4", "T", "D", thumbnail_path=str(thumb))["success"]
    assert up.youtube.log == ["insert", "thumbnail", "thumbnail"]             # two tries, then gives up quietly


def test_an_upload_error_is_returned_not_raised(uploader):
    up, _ = uploader
    class Broken:
        def videos(self):
            raise RuntimeError("quotaExceeded")
    up.youtube = Broken()
    res = up.upload_video("v.mp4", "T", "D")
    assert res["success"] is False and "quotaExceeded" in res["error"]


@pytest.mark.parametrize("pasted,code", [
    ("http://localhost:8080/?state=x&code=4%2F0Abc-def&scope=y", "4/0Abc-def"),
    ("  4/0Abc-def \n", "4/0Abc-def"),
    ("http://localhost:8080/?code=ZZZ", "ZZZ"),
])
def test_auth_code_is_taken_from_a_pasted_url_or_bare_code(pasted, code):
    assert yu.YouTubeUploader._extract_code(pasted) == code


def test_token_file_is_owner_only_and_replaced_atomically(uploader):
    up, tmp = uploader
    token = tmp / "token.pickle"
    token.write_bytes(b"old")
    os.chmod(token, 0o644)
    up._save_token({"refresh_token": "r"})
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert token.read_bytes() != b"old" and not (tmp / "token.pickle.tmp").exists()


def test_completing_auth_without_starting_it_is_an_error(uploader):
    up, _ = uploader
    with pytest.raises(RuntimeError, match="No pending authorization"):
        up.complete_manual_authorization("code")
