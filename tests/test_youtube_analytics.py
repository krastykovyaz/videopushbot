import datetime as dt
import os

import pytest

from common import youtube_analytics as ya
from common import youtube_uploader as yu


class _Reports:
    def __init__(self, pages, error=None):
        self.pages, self.error, self.calls = list(pages), error, []

    def query(self, **kw):
        self.calls.append(kw)
        return self

    def execute(self):
        if self.error:
            raise self.error
        return {"rows": self.pages.pop(0) if self.pages else []}


class _Service:
    def __init__(self, reports):
        self._r = reports

    def reports(self):
        return self._r


def test_report_rows_are_read_and_the_window_ends_before_the_unfinished_days():
    r = _Reports([[["a1", 120, 300.5, 150.0, 41.2], ["b2", 15, 20.0, 70.0, 22.0]]])
    rows = ya.video_report(_Service(r), days=30, today=dt.date(2026, 12, 1))
    assert rows == [{"id": "a1", "views": 120, "watch_minutes": 300.5, "avg_seconds": 150.0, "avg_percent": 41.2},
                    {"id": "b2", "views": 15, "watch_minutes": 20.0, "avg_seconds": 70.0, "avg_percent": 22.0}]
    q = r.calls[0]
    assert q["ids"] == "channel==MINE" and q["dimensions"] == "video" and q["endDate"] == "2026-11-29"
    assert q["startDate"] == "2026-10-30" and "averageViewPercentage" in q["metrics"]


def test_more_than_one_page_is_followed():
    page = [[f"v{i}", 10, 1.0, 30.0, 20.0] for i in range(ya.PAGE)]
    r = _Reports([page, [["last", 9, 1.0, 30.0, 20.0]]])
    rows = ya.video_report(_Service(r), days=10, today=dt.date(2026, 12, 1))
    assert len(rows) == ya.PAGE + 1 and [c["startIndex"] for c in r.calls] == [1, 1 + ya.PAGE]


def test_a_missing_permission_is_explained_not_dumped():
    for err in (Exception("HttpError 403 Insufficient Permission"), Exception("forbidden")):
        with pytest.raises(ya.AnalyticsUnavailable, match="youtube_auth"):
            ya.video_report(_Service(_Reports([], error=err)))
    with pytest.raises(ya.AnalyticsUnavailable, match="RuntimeError"):
        ya.video_report(_Service(_Reports([], error=RuntimeError("boom"))))


def test_videos_are_grouped_by_length_and_tiny_samples_are_ignored():
    report = [{"id": f"s{i}", "views": 50, "watch_minutes": 100.0, "avg_seconds": 200.0, "avg_percent": 60.0} for i in range(3)]
    report += [{"id": f"l{i}", "views": 40, "watch_minutes": 80.0, "avg_seconds": 300.0, "avg_percent": 25.0} for i in range(2)]
    report += [{"id": "tiny", "views": 2, "watch_minutes": 1.0, "avg_seconds": 10.0, "avg_percent": 5.0},
               {"id": "unknown", "views": 99, "watch_minutes": 1.0, "avg_seconds": 10.0, "avg_percent": 5.0}]
    seconds = {"s0": 420, "s1": 400, "s2": 470, "l0": 1200, "l1": 1260, "tiny": 400}      # "unknown" has no known length
    rows = ya.by_duration(report, seconds)
    assert [r["bucket"] for r in rows] == ["6-8 min", "18-25 min"]
    short, long_ = rows
    assert short["videos"] == 3 and short["avg_percent"] == 60.0 and short["avg_seconds"] == 200.0
    assert long_["videos"] == 2 and long_["avg_percent"] == 25.0
    assert "6-8 min" in ya.format_table(rows) and "60%" in ya.format_table(rows) and "3:20" in ya.format_table(rows)


# ── the login ──────────────────────────────────────────────────────────────
def test_the_analytics_permission_is_requested_for_new_logins():
    assert yu.ANALYTICS_SCOPE in yu.YouTubeUploader.SCOPES
    assert "https://www.googleapis.com/auth/youtube.upload" in yu.YouTubeUploader.SCOPES      # nothing was dropped


class _Creds:
    def __init__(self, scopes):
        self.scopes = scopes


def _uploader(tmp_path):
    return yu.YouTubeUploader(str(tmp_path / "secrets.json"), str(tmp_path / "token.pickle"))


def test_has_analytics_reflects_what_google_granted(tmp_path):
    up = _uploader(tmp_path)
    assert up.has_analytics is False                                   # no login at all
    up._creds = _Creds(["https://www.googleapis.com/auth/youtube"])
    assert up.has_analytics is False                                   # an old login, from before the permission existed
    up._creds = _Creds(["https://www.googleapis.com/auth/youtube", yu.ANALYTICS_SCOPE])
    assert up.has_analytics is True and up.credentials is up._creds


def test_a_login_without_the_analytics_box_ticked_still_completes(tmp_path, monkeypatch):
    """Unticking a permission on Google's screen used to end in 'Scope has changed'."""
    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE", raising=False)
    monkeypatch.setattr(yu, "build", lambda *a, **k: object())
    up = _uploader(tmp_path)
    class Flow:
        credentials = _Creds(["https://www.googleapis.com/auth/youtube"])
        def fetch_token(self, code): self.code = code
    up._pending_flow = Flow()
    up.complete_manual_authorization("http://localhost:8080/?code=4%2Fabc&scope=x")
    assert os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] == "1"
    assert up.is_authorized and up.has_analytics is False
