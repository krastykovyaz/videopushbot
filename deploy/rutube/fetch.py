#!/usr/bin/env python3
"""
Runs on the laptop (needs the VPN, ssh alias aak-llm, ffmpeg). Fetches Russian videos waiting for
RuTube and makes each small enough for the Chrome extension's upload limit (under 10 MB).

    fetch.py get            # up to MAX_PER_RUN videos; prints JSON with file, title, description
    fetch.py done <job>     # after RuTube accepted it: remove from the server and the laptop
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SERVER = "aak-llm"
APP = "/home/alex/videopushbot"
WORK = Path(__file__).resolve().parents[3] / "rutube_upload" / "queue"    # video_posting/rutube_upload/queue
MAX_PER_RUN = 3
TARGET_BYTES = 9_300_000
AUDIO_KBPS = 64
MIN_VIDEO_KBPS = 60                          # below this the subtitles are unreadable
JOB_RE = re.compile(r"^[0-9]{8}_[0-9]{6}_[0-9]+$")


def remote(command: str) -> str:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", SERVER,
         f"cd {APP} && venv/bin/python -m common.rutube_outbox {command}"],
        check=True, capture_output=True, text=True, timeout=120).stdout


def video_kbps(seconds: float) -> int:
    return int(TARGET_BYTES * 8 / seconds / 1000) - AUDIO_KBPS


def compress(source: Path, target: Path, kbps: int):
    """Makes target no bigger than TARGET_BYTES, or raises ValueError."""
    finish = ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart", str(target)]
    head = ["ffmpeg", "-v", "error", "-y", "-i", str(source)]
    # Slide videos often have a tiny picture stream: shrinking only the sound may be enough,
    # and re-encoding such a picture can even make the file bigger.
    subprocess.run(head + ["-c:v", "copy"] + finish, check=True, timeout=900)
    if target.stat().st_size <= TARGET_BYTES:
        return
    with tempfile.TemporaryDirectory() as tmp:
        for _ in range(3):
            common = head + ["-vf", "scale=1280:720", "-c:v", "libx264", "-preset", "slow",
                             "-b:v", f"{kbps}k", "-passlogfile", f"{tmp}/pass"]
            subprocess.run(common + ["-pass", "1", "-an", "-f", "null", "/dev/null"], check=True, timeout=900)
            subprocess.run(common + ["-pass", "2"] + finish, check=True, timeout=900)
            size = target.stat().st_size
            if size <= TARGET_BYTES:
                return
            kbps = int(kbps * TARGET_BYTES / size * 0.95)       # the encoder overshot: aim lower
            if kbps < MIN_VIDEO_KBPS:
                break
    raise ValueError("cannot make it fit under the 10 MB upload limit")


def get() -> dict:
    try:
        waiting = json.loads(remote("list"))
    except (subprocess.SubprocessError, ValueError) as e:
        detail = (getattr(e, "stderr", "") or str(e)).strip().splitlines()
        return {"error": f"cannot read the outbox (VPN off, or bot not updated?): {detail[-1] if detail else e}"}
    ready, skipped = [], []
    for item in waiting:
        if len(ready) >= MAX_PER_RUN:
            break
        job = item.get("job", "")
        if not JOB_RE.match(job):
            continue
        folder = WORK / job
        folder.mkdir(parents=True, exist_ok=True)
        full, small = folder / "full.mp4", folder / "upload.mp4"
        try:
            if not small.exists():
                subprocess.run(["scp", "-q", "-o", "BatchMode=yes", f"{SERVER}:{item['video']}", str(full)],
                               check=True, timeout=600)
                seconds = float(subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(full)],
                    check=True, capture_output=True, text=True).stdout)
                kbps = video_kbps(seconds)
                if kbps < MIN_VIDEO_KBPS:
                    skipped.append({"job": job, "title": item.get("title"),
                                    "why": f"{seconds / 60:.0f} min is too long for a 10 MB upload"})
                    continue
                part = folder / "part.mp4"
                compress(full, part, kbps)
                part.rename(small)
                full.unlink()
        except (subprocess.SubprocessError, ValueError, OSError) as e:
            skipped.append({"job": job, "title": item.get("title"), "why": str(e)[:200]})
            continue
        ready.append({"job": job, "file": str(small), "bytes": small.stat().st_size,
                      "title": item["title"][:100], "description": item["description"][:5000],
                      "category": item["category"]})
    return {"waiting": len(waiting), "ready": ready, "skipped": skipped}


def done(job: str) -> int:
    if not JOB_RE.match(job):
        print("bad job id")
        return 1
    remote(f"done {job}")
    shutil.rmtree(WORK / job, ignore_errors=True)
    print("ok")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["get"]:
        print(json.dumps(get(), ensure_ascii=False, indent=2))
    elif sys.argv[1:2] == ["done"] and len(sys.argv) == 3:
        sys.exit(done(sys.argv[2]))
    else:
        print(__doc__)
        sys.exit(1)
