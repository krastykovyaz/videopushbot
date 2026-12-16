"""
Russian videos waiting to be put on RuTube.

RuTube gives this channel no upload API, so the upload is done in the browser from the owner's
laptop (deploy/rutube/fetch.py). The bot's working files are deleted right after publishing,
so a copy (hard link) of every Russian video goes to workspace/rutube_outbox/<job>/ together
with its title, description and category.

    python -m common.rutube_outbox list          # JSON of what is waiting, oldest first
    python -m common.rutube_outbox done <job>    # uploaded: remove it and never add it again
"""

import json
import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger("rutube_outbox")

ENABLED = os.getenv("RUTUBE_OUTBOX_ENABLED", "1") != "0"
KEEP = 20                                   # a laptop that stays off must not fill the server's disk
DONE_FILE = Path("rutube_done.json")


def outbox_dir(workspace: Path) -> Path:
    return Path(workspace) / "rutube_outbox"


def _done() -> list:
    try:
        return json.loads(DONE_FILE.read_text())
    except (OSError, ValueError):
        return []


def pending(workspace: Path) -> list[dict]:
    """Complete entries only, oldest first (job ids start with the date and time)."""
    items = []
    root = outbox_dir(workspace)
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        video, meta = folder / "video.mp4", folder / "meta.json"
        if folder.name.endswith(".tmp") or not (video.is_file() and meta.is_file()):
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items.append({**data, "job": folder.name, "video": str(video.resolve())})
    return items


def add(workspace: Path, job: str, video_path: Path, title: str, description: str, category: str) -> bool:
    """True if the video was put into the outbox now (False: already there or already uploaded)."""
    root = outbox_dir(workspace)
    target = root / job
    if not ENABLED or target.exists() or job in _done():
        return False
    tmp = root / f"{job}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        os.link(video_path, tmp / "video.mp4")
    except OSError:
        shutil.copy2(video_path, tmp / "video.mp4")
    (tmp / "meta.json").write_text(
        json.dumps({"title": title, "description": description, "category": category}, ensure_ascii=False),
        encoding="utf-8")
    os.replace(tmp, target)
    for old in pending(workspace)[:-KEEP]:
        shutil.rmtree(root / old["job"], ignore_errors=True)
        log.warning(f"RuTube outbox is full, dropped the oldest: {old['job']} ({old.get('title')})")
    return True


def mark_done(workspace: Path, job: str):
    done = [j for j in _done() if j != job] + [job]
    tmp = DONE_FILE.with_name(DONE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(done[-500:]))
    os.replace(tmp, DONE_FILE)
    if job and Path(job).name == job:
        shutil.rmtree(outbox_dir(workspace) / job, ignore_errors=True)


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv
    load_dotenv()
    workspace = Path(os.getenv("WORKSPACE_DIR", "./workspace"))
    if argv[:1] == ["list"]:
        print(json.dumps(pending(workspace), ensure_ascii=False))
        return 0
    if argv[:1] == ["done"] and len(argv) == 2:
        mark_done(workspace, argv[1])
        print("ok")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
