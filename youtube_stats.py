#!/usr/bin/env python3
"""Watch time by video length for one channel (read-only).

    python youtube_stats.py ru [--days 90]

Needs the saved login to have the Analytics permission: run /youtube_auth <lang> in Telegram once
after the permission was added, and tick it on Google's screen."""
import argparse
import os
import pickle
import sys

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

from common import youtube_analytics as ya
from common.youtube_uploader import ANALYTICS_SCOPE


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lang", choices=["ru", "en"])
    ap.add_argument("--days", type=int, default=90)
    args = ap.parse_args()
    load_dotenv(".env")
    creds = pickle.load(open(f"youtube_token_{args.lang}.pickle", "rb"))
    granted = getattr(creds, "granted_scopes", None) or creds.scopes or []
    if ANALYTICS_SCOPE not in granted:
        sys.exit(f"The {args.lang.upper()} login has no Analytics permission yet: send /youtube_auth {args.lang} to the bot "
                 f"and tick the analytics box on Google's screen.")
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())                                  # in memory only: the saved file is not touched
    try:
        report = ya.video_report(ya.analytics_service(creds), days=args.days)
    except ya.AnalyticsUnavailable as e:
        sys.exit(str(e))
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    seconds = {}
    for i in range(0, len(report), 50):
        ids = ",".join(r["id"] for r in report[i:i + 50])
        for v in yt.videos().list(part="contentDetails", id=ids).execute()["items"]:
            import re
            m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", v["contentDetails"]["duration"])
            h, mi, s = (int(x or 0) for x in m.groups())
            seconds[v["id"]] = h * 3600 + mi * 60 + s
    print(f"{args.lang.upper()} channel, last {args.days} days, {len(report)} videos with views\n")
    print(ya.format_table(ya.by_duration(report, seconds)))


if __name__ == "__main__":
    main()
