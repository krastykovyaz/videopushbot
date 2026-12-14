"""
"Stories": for chosen EN categories the bot publishes a vertical video of at most 45 seconds
INSTEAD of the full episode (YouTube Shorts). Everything else - RU, and the other EN
categories - is unchanged.

The story is written straight from the article (no long script in between), voiced and drawn
with the same machinery as the VK teasers in shorts.py, and must come out at 45 s or less:
if the voiced script is too long, it is rewritten shorter (three tries), and the job fails
with a /retry hint rather than publishing a longer video.
"""

import json
import logging
import os
from pathlib import Path

from common import gemini_models
from common.story_mode import STORY_LANG, STORY_MAX_SECONDS, is_story  # noqa: F401  (re-exported)
from pipeline import shorts
from pipeline.step02_script import _build_sampled_text
from pipeline.step03_tts import PAUSE_BETWEEN_MS, generate_tts
from pipeline.step05_video import build_video

log = logging.getLogger("stories")

WORD_BUDGETS = (85, 72, 60)             # words per try; ~2 words a second with pauses
STORY_CTA = "Follow for more economy stories"

_PROMPT = """You write short vertical videos (YouTube Shorts) for an economics channel. Turn the article below
into a STORY that is read aloud in at most 40 seconds by two hosts (host1 and host2) in turn.

RULES:
- Between {low} and {words} words in total (not fewer: the story should fill about 35-40 seconds).
  4-7 short lines, alternating hosts.
- Line 1 is a hook for the first 3 seconds: a surprising number, fact or question. No greetings.
- Then the two or three facts that matter most, with concrete numbers and names, and finally the
  one-sentence takeaway (what it means). The story must be complete on its own.
- Only facts from the article, invent nothing. No "subscribe", no exclamations, no mention of an episode.
- Plain spoken English, short sentences; write numbers the way they are spoken.

FORMAT - strictly JSON, no markdown:
{{"title": "catchy title, up to 50 characters", "key_points": ["up to 3 very short facts, 6 words each"],
  "segments": [{{"speaker": "host1", "text": "..."}}]}}

ARTICLE:
{content}
"""


def pick_block_images(blocks: list[dict], limit: int = shorts.MAX_IMAGES) -> list[dict]:
    """Up to `limit` pictures of the article that exist on disk; charts built from its numbers first."""
    found = []
    for b in blocks:
        for img in b.get("images", []):
            path = img.get("path")
            if path and Path(str(path)).exists():
                found.append({"path": path, "caption": img.get("caption", ""), "kind": img.get("kind")})
    found.sort(key=lambda i: 0 if i["kind"] == "chart" else 1)       # stable: article order otherwise
    return found[:limit]


def generate_story_script(content: str, max_words: int) -> dict | None:
    prompt = _PROMPT.format(words=max_words, low=max(30, max_words - 20), content=content)
    tried: set[str] = set()
    for _ in range(2):
        try:
            result = gemini_models.generate_text(
                prompt, api_key=os.getenv("GEMINI_API_KEY") or gemini_models.api_key(),
                timeout=60, json_mode=True, exclude=tried)
        except Exception as e:
            log.warning(f"story script: Gemini failed ({type(e).__name__}: {str(e)[:100]})")
            return None
        script = shorts.parse_short_script(result.text, STORY_LANG, min_words=30, max_words=max_words + 10,
                                           min_segments=3, max_segments=9)
        if script:
            return script
        tried.add(result.requested)
    return None


def story_seconds(timeline: list[dict]) -> float:
    """Length of the finished video: the voiced lines plus the pause after each of them."""
    return (sum(e["duration_ms"] for e in timeline) + PAUSE_BETWEEN_MS * len(timeline)) / 1000.0


def make_story(blocks: list[dict], job_dir: Path) -> tuple[Path, dict, float]:
    """Renders the story into job_dir as output_video.mp4 and writes script.json (title and key
    points for the description and thumbnail). Returns (video, script, seconds); raises if no
    version of the story fits into STORY_MAX_SECONDS or only a robot voice is left."""
    content = _build_sampled_text(blocks, 7000)
    images = pick_block_images(blocks)
    last_seconds = 0.0
    for words in WORD_BUDGETS:
        script = generate_story_script(content, words)
        if not script:
            continue
        shorts.attach_images(script, images)
        timeline, _ = generate_tts(script, job_dir, STORY_LANG)     # raises if only a robot voice is left
        last_seconds = story_seconds(timeline)
        if last_seconds <= STORY_MAX_SECONDS - 0.2:                 # a little room for encoder rounding
            break
        log.warning(f"story is {last_seconds:.1f} s with a {words}-word budget, rewriting shorter")
    else:
        if not last_seconds:
            raise RuntimeError("не удалось написать историю (модель не вернула пригодный сценарий)")
        raise RuntimeError(f"история не укладывается в {STORY_MAX_SECONDS:.0f} с (последняя попытка {last_seconds:.0f} с)")

    (job_dir / "script.json").write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")
    frames_dir = shorts.build_short_frames(script, timeline, job_dir, STORY_LANG, cta=STORY_CTA)
    video = build_video(frames_dir, timeline, job_dir, size=(shorts.W, shorts.H), output_name="output_video.mp4")
    log.info(f"story ready: {last_seconds:.1f}s → {video}")
    return video, script, last_seconds
