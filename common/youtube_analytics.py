"""
Watch time and retention per video from the YouTube Analytics API (read-only).

The Data API only knows views and likes. Analytics adds how long people actually watch
(averageViewDuration, averageViewPercentage, estimatedMinutesWatched) - the numbers
YouTube itself ranks videos by, and what the right video length should be based on.
Needs the yt-analytics.readonly permission on the saved login (see YouTubeUploader.has_analytics)
and the "YouTube Analytics API" switched on in the Google Cloud project of that login.
"""

import datetime as dt
import statistics

from googleapiclient.discovery import build

METRICS = "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage"
PAGE = 200
MAX_ROWS = 1000

BUCKETS = [(0, 4, "under 4 min"), (4, 6, "4-6 min"), (6, 8, "6-8 min"), (8, 12, "8-12 min"),
           (12, 18, "12-18 min"), (18, 25, "18-25 min"), (25, 10 ** 6, "25+ min")]


class AnalyticsUnavailable(Exception):
    pass


def analytics_service(creds):
    return build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)


def video_report(service, days: int = 90, today: dt.date = None) -> list[dict]:
    """One row per video with views in the window: id, views, watch_minutes, avg_seconds, avg_percent."""
    end = (today or dt.date.today()) - dt.timedelta(days=2)          # the newest days are not final yet
    start = end - dt.timedelta(days=days)
    rows, index = [], 1
    while len(rows) < MAX_ROWS:
        try:
            r = service.reports().query(
                ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(), metrics=METRICS,
                dimensions="video", sort="-views", maxResults=PAGE, startIndex=index).execute()
        except Exception as e:
            raise AnalyticsUnavailable(_explain(e)) from None
        page = r.get("rows") or []
        for vid, views, minutes, avg_s, avg_pct in page:
            rows.append({"id": vid, "views": int(views), "watch_minutes": float(minutes),
                         "avg_seconds": float(avg_s), "avg_percent": float(avg_pct)})
        if len(page) < PAGE:
            break
        index += PAGE
    return rows


def _explain(e: Exception) -> str:
    text = str(e)
    if "insufficient" in text.lower() or "forbidden" in text.lower() or "403" in text:
        return ("no access to YouTube Analytics: run /youtube_auth for this channel and tick the "
                "analytics permission, and enable the 'YouTube Analytics API' in the Google Cloud project")
    return f"{type(e).__name__}: {text[:160]}"


def by_duration(report: list[dict], seconds_of: dict[str, int], min_views: int = 5) -> list[dict]:
    """Groups videos by length: how many, typical share watched, typical time watched, watch minutes
    per video. `seconds_of` maps video id -> its length in seconds. Videos with fewer than
    `min_views` views in the window are left out (their averages mean nothing)."""
    out = []
    for lo, hi, label in BUCKETS:
        group = [r for r in report if r["id"] in seconds_of and r["views"] >= min_views
                 and lo <= seconds_of[r["id"]] / 60 < hi]
        if not group:
            continue
        out.append({
            "bucket": label, "videos": len(group),
            "avg_percent": statistics.median(r["avg_percent"] for r in group),
            "avg_seconds": statistics.median(r["avg_seconds"] for r in group),
            "views": statistics.median(r["views"] for r in group),
            "watch_minutes_per_video": statistics.mean(r["watch_minutes"] for r in group),
        })
    return out


def format_table(rows: list[dict]) -> str:
    head = f"{'length':12} {'videos':>6} {'median % watched':>17} {'median time watched':>20} {'median views':>13} {'watch min / video':>18}"
    lines = [head]
    for r in rows:
        m, s = divmod(int(r["avg_seconds"]), 60)
        lines.append(f"{r['bucket']:12} {r['videos']:6} {r['avg_percent']:16.0f}% {m:>16}:{s:02d} {r['views']:13.0f} {r['watch_minutes_per_video']:18.1f}")
    return "\n".join(lines)
