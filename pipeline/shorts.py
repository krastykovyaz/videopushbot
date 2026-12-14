"""
A vertical teaser (1080x1920, under a minute) made from a finished episode.

It is not a cut of the long video: Gemini writes a new ~110-word script from the
episode's own script — a hook, two surprising facts, and a pointer to the full
episode — which is voiced with the usual TTS and drawn on a vertical layout
(title, picture with the same zoom camera, big captions, a "full episode" bar).
Any failure returns None: the long video never depends on its short.
"""

import hashlib
import json
import logging
import os
import re
from pathlib import Path

from PIL import Image, ImageDraw

from common import gemini_models
from pipeline import step04_frames as s4
from pipeline.speakers import normalize_speaker
from pipeline.step03_tts import generate_tts
from pipeline.step05_video import build_video

log = logging.getLogger("shorts")

W, H = 1080, 1920
MARGIN = 60
TITLE_TOP = 90
VIS_BOX = (MARGIN, 330, W - MARGIN, 1180)                 # 960 x 850
PANEL_BOX = (MARGIN, 1210, W - MARGIN, 1630)
CTA_BOX = (MARGIN, 1660, W - MARGIN, 1750)
BAR_Y = 1775                                              # the bottom ~140 px stay clear for the app's own buttons
VIS_SIZE = (VIS_BOX[2] - VIS_BOX[0], VIS_BOX[3] - VIS_BOX[1])
TEXT_W = W - 2 * MARGIN - 60
LINES_PER_FRAME = 3
SUB_SIZE, LINE_H = 54, 70

MIN_WORDS, MAX_WORDS = 55, 145
MIN_SEGMENTS, MAX_SEGMENTS = 3, 9
MAX_IMAGES = 3

CTA_TEXT = {"ru": "Полный выпуск — по ссылке в описании", "en": "Full episode — link in the description"}
LABELS = {"ru": {"host1": "Ведущий 1", "host2": "Ведущий 2"}, "en": {"host1": "Host 1", "host2": "Host 2"}}

_PROMPTS = {
    "ru": """Ты — сценарист коротких вертикальных видео (Клипы, Shorts). Напиши тизер на 45–55 секунд
по материалу полного выпуска подкаста — так, чтобы зритель захотел посмотреть полный выпуск.

ПРАВИЛА:
- Всего 100–120 слов. 5–7 коротких реплик двух ведущих (host1 и host2), по очереди.
- Первая реплика — зацепка на 3 секунды: интригующий факт, цифра или вопрос. Без приветствий.
- Дальше два самых неожиданных факта из материала, с конкретными цифрами и названиями.
- НЕ раскрывай главный вывод — оставь интригу.
- Последняя реплика — одна естественная фраза: полный разбор в полном выпуске, ссылка в описании.
- Только факты из материала, ничего не выдумывай. Без «подписывайтесь» и без восклицаний.

ФОРМАТ — строго JSON без markdown:
{{"title": "цепляющий заголовок до 50 символов", "segments": [{{"speaker": "host1", "text": "..."}}]}}

ПОЛНЫЙ ВЫПУСК: {title}
ТЕЗИСЫ: {points}
ТЕКСТ ВЫПУСКА:
{content}
""",
    "en": """You write short vertical videos (Clips, Shorts). Write a 45-55 second teaser for the full
podcast episode below, so that the viewer wants to watch the full episode.

RULES:
- 100-120 words in total. 5-7 short lines spoken by two hosts (host1 and host2) in turn.
- The first line is a 3-second hook: a surprising fact, number or question. No greetings.
- Then the two most unexpected facts from the material, with concrete numbers and names.
- Do NOT reveal the main conclusion - keep the suspense.
- The last line is one natural sentence: the full breakdown is in the full episode, link in the description.
- Only facts from the material, invent nothing. No "subscribe", no exclamations.

FORMAT - strictly JSON, no markdown:
{{"title": "catchy title, up to 50 characters", "segments": [{{"speaker": "host1", "text": "..."}}]}}

FULL EPISODE: {title}
KEY POINTS: {points}
EPISODE TEXT:
{content}
""",
}


# ── Script ───────────────────────────────────────────────────────────────────
def parse_short_script(text: str, lang: str = "ru", *, min_words: int = MIN_WORDS, max_words: int = MAX_WORDS,
                       min_segments: int = MIN_SEGMENTS, max_segments: int = MAX_SEGMENTS) -> dict | None:
    """Validated teaser script, or None when the model's answer is unusable."""
    try:
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip()))
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        return None
    segments = []
    previous = None
    for n, seg in enumerate(data["segments"]):
        if not isinstance(seg, dict):
            return None
        speaker = normalize_speaker(seg.get("speaker"), previous)
        previous = speaker
        body = " ".join(str(seg.get("text") or "").split())
        if not body:
            return None
        segments.append({"id": n + 1, "speaker": speaker, "text": body})
    words = sum(len(s["text"].split()) for s in segments)
    if not min_segments <= len(segments) <= max_segments or not min_words <= words <= max_words:
        log.warning(f"teaser script rejected: {len(segments)} lines, {words} words")
        return None
    title = " ".join(str(data.get("title") or "").split())[:60]
    points = data.get("key_points")
    key_points = [" ".join(str(p).split())[:90] for p in points[:3] if str(p).strip()] if isinstance(points, list) else []
    return {"title": title, "segments": segments, "key_points": key_points}


def generate_short_script(long_script: dict, lang: str = "ru") -> dict | None:
    content = "\n".join(s.get("text", "") for s in long_script.get("segments", []))[:7000]
    prompt = _PROMPTS.get(lang, _PROMPTS["en"]).format(
        title=long_script.get("title", ""), points="; ".join(long_script.get("key_points", [])), content=content)
    tried: set[str] = set()
    for _ in range(2):
        try:
            result = gemini_models.generate_text(
                prompt, api_key=os.getenv("GEMINI_API_KEY") or gemini_models.api_key(),
                timeout=60, json_mode=True, exclude=tried)
        except Exception as e:
            log.warning(f"teaser script: Gemini failed ({type(e).__name__}: {str(e)[:100]})")
            return None
        script = parse_short_script(result.text, lang)
        if script:
            script["key_points"] = list(long_script.get("key_points", []))
            return script
        tried.add(result.requested)
    return None


def pick_images(long_script: dict, limit: int = MAX_IMAGES) -> list[dict]:
    """The episode's own pictures (first use order, no repeats) that still exist on disk."""
    seen, out = set(), []
    for seg in long_script.get("segments", []):
        path = seg.get("image_path")
        if path and path not in seen and Path(str(path)).exists():
            seen.add(path)
            out.append({"path": path, "caption": seg.get("image_caption", ""), "kind": seg.get("image_kind")})
    return out[:limit]


def attach_images(script: dict, images: list[dict]):
    """Spreads the pictures over the lines in order; no picture -> the key-points card."""
    segs = script["segments"]
    for i, seg in enumerate(segs):
        img = images[i * len(images) // len(segs)] if images else None
        seg["image_path"] = img["path"] if img else None
        seg["image_caption"] = img["caption"] if img else ""
        seg["image_kind"] = img["kind"] if img else None


# ── Frames ───────────────────────────────────────────────────────────────────
def _cover_or_contain(path: str) -> Image.Image:
    vis_w, vis_h = VIS_SIZE
    img = Image.open(path).convert("RGB")
    iw, ih = img.size
    if 0.8 <= (iw / ih) / (vis_w / vis_h) <= 1.25:                   # about the same shape: fill the box
        scale = max(vis_w / iw, vis_h / ih)
        img = img.resize((int(iw * scale) + 1, int(ih * scale) + 1), Image.LANCZOS)
        left, top = (img.width - vis_w) // 2, (img.height - vis_h) // 2
        return img.crop((left, top, left + vis_w, top + vis_h))
    back = s4._backdrop(img, VIS_SIZE)                              # otherwise show it whole on a blurred copy
    fit = min(vis_w / iw, vis_h / ih)
    front = img.resize((max(1, int(iw * fit)), max(1, int(ih * fit))), Image.LANCZOS)
    back.paste(front, ((vis_w - front.width) // 2, (vis_h - front.height) // 2))
    return back


def _card(title: str, key_points: list[str], fonts: dict) -> Image.Image:
    vis_w, vis_h = VIS_SIZE
    card = Image.new("RGB", VIS_SIZE, s4.PANEL_FILL)
    d = ImageDraw.Draw(card)
    d.rectangle((0, 0, 12, vis_h), fill=s4.HOST1_COLOR)
    points = [p.strip() for p in key_points if p and p.strip()][:3]
    items = points or [title]
    y = max(60, (vis_h - len(items) * 230) // 2)
    for i, point in enumerate(items):
        d.ellipse((60, y + 12, 94, y + 46), fill=s4.HOST1_COLOR if i % 2 == 0 else s4.HOST2_COLOR)
        for ln in s4._wrap_text_pixels(d, point, fonts["bullet"], vis_w - 190)[:3]:
            d.text((120, y), ln, font=fonts["bullet"], fill=s4.TEXT_COLOR)
            y += 64
        y += 60
    return card


def _fonts() -> dict:
    bold, reg = s4.find_fonts()
    return {
        "title": s4.font_at(bold, 62), "chip": s4.font_at(bold, 34), "sub": s4.font_at(bold, SUB_SIZE),
        "cta": s4.font_at(bold, 38), "bullet": s4.font_at(bold, 50), "cap": s4.font_at(reg, 26),
    }


def line_groups(text: str, font, draw) -> list[list[str]]:
    lines = s4._wrap_text_pixels(draw, " ".join(text.split()), font, TEXT_W) or [""]
    groups = [lines[i:i + LINES_PER_FRAME] for i in range(0, len(lines), LINES_PER_FRAME)]
    if len(groups) > 1 and len(groups[-1]) == 1:                      # no frame with a single orphan line
        orphan = groups.pop()
        groups[-1] += orphan
    return groups


def _compose(visual: Image.Image, title: str, speaker: str, label: str, lines: list[str],
             progress: float, cta: str, fonts: dict) -> Image.Image:
    canvas = Image.new("RGB", (W, H), s4.BG_COLOR)
    d = ImageDraw.Draw(canvas)
    for n, ln in enumerate(s4._wrap_text_pixels(d, title, fonts["title"], W - 2 * MARGIN)[:3]):
        d.text((MARGIN, TITLE_TOP + n * 76), ln, font=fonts["title"], fill=s4.TEXT_COLOR)
    vis = s4._rounded(visual, 32)
    canvas.paste(vis, (VIS_BOX[0], VIS_BOX[1]), vis)
    d.rounded_rectangle(PANEL_BOX, 32, fill=s4.PANEL_FILL)
    color = s4.HOST1_COLOR if speaker == "host1" else s4.HOST2_COLOR
    chip_w = int(d.textlength(label, font=fonts["chip"])) + 52
    d.rounded_rectangle((PANEL_BOX[0] + 30, PANEL_BOX[1] + 26, PANEL_BOX[0] + 30 + chip_w, PANEL_BOX[1] + 78), 26, fill=color)
    d.text((PANEL_BOX[0] + 30 + chip_w // 2, PANEL_BOX[1] + 52), label, font=fonts["chip"], fill=(10, 10, 15), anchor="mm")
    for n, ln in enumerate(lines):
        d.text((PANEL_BOX[0] + 30, PANEL_BOX[1] + 104 + n * LINE_H), ln, font=fonts["sub"], fill=s4.TEXT_COLOR)
    d.rounded_rectangle(CTA_BOX, 30, fill=s4.HOST2_COLOR)
    d.text(((CTA_BOX[0] + CTA_BOX[2]) // 2, (CTA_BOX[1] + CTA_BOX[3]) // 2), cta, font=fonts["cta"], fill=(10, 10, 15), anchor="mm")
    bar_w = W - 2 * MARGIN
    d.rectangle((MARGIN, BAR_Y, W - MARGIN, BAR_Y + 8), fill=(45, 45, 60))
    d.rectangle((MARGIN, BAR_Y, MARGIN + int(bar_w * max(0.0, min(1.0, progress))), BAR_Y + 8), fill=color)
    return canvas


def build_short_frames(script: dict, timeline: list[dict], job_dir: Path, lang: str = "ru", cta: str | None = None) -> Path:
    """Writes PNG frames and sets timeline[i]["frames"] = [{"path", "duration_ms"}]."""
    frames_dir = job_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    fonts = _fonts()
    measure = s4._measure()
    title = " ".join(script.get("title", "").split())
    cta = cta or CTA_TEXT.get(lang, CTA_TEXT["en"])
    labels = LABELS.get(lang, LABELS["en"])
    total_ms = max((e.get("end_ms", 0) for e in timeline), default=0)
    cameras: dict[str, s4._Camera] = {}

    for entry in timeline:
        path, kind = entry.get("image_path"), entry.get("image_kind")
        have = bool(path) and Path(str(path)).exists()
        zoom = have and kind in s4.ZOOM_KINDS and s4.ZOOM_MAX > 1.0
        groups = line_groups(entry["text"], fonts["sub"], measure)
        durations = s4.chunk_durations([" ".join(g) for g in groups], entry["duration_ms"])
        static = None
        elapsed, frames = 0, []
        for idx, (group, dur) in enumerate(zip(groups, durations)):
            progress = (entry.get("start_ms", 0) + elapsed + dur / 2) / total_ms if total_ms else 0.0
            frame_path = frames_dir / f"short_{entry['seg_id']:03d}_{idx:02d}.png"
            try:
                if zoom:
                    cam = cameras.get(str(path)) or cameras.setdefault(str(path), s4._Camera(str(path), kind, VIS_SIZE))
                    visual = cam.render(idx, len(groups))
                else:
                    if static is None:
                        static = _cover_or_contain(str(path)) if have else _card(title, script.get("key_points", []), fonts)
                    visual = static
            except Exception as e:
                log.warning(f"short: picture {path} not usable ({e})")
                visual = _card(title, script.get("key_points", []), fonts)
            img = _compose(visual, title, entry["speaker"], labels.get(entry["speaker"], entry["speaker"]),
                           group, progress, cta, fonts)
            img.save(str(frame_path), "PNG", compress_level=1)
            frames.append({"path": str(frame_path), "duration_ms": dur})
            elapsed += dur
        entry["frames"] = frames
        entry["frame_path"] = frames[0]["path"]
    return frames_dir


# ── Whole pipeline ───────────────────────────────────────────────────────────
def make_short(long_script: dict, job_dir: Path, lang: str = "ru") -> dict | None:
    """Returns {"video_path", "title", "seconds"} or None if the short could not be made."""
    try:
        script = generate_short_script(long_script, lang)
        if not script:
            return None
        attach_images(script, pick_images(long_script))
        short_dir = job_dir / "short"
        short_dir.mkdir(parents=True, exist_ok=True)
        timeline, _ = generate_tts(script, short_dir, lang)      # raises if only a robot voice is left
        frames_dir = build_short_frames(script, timeline, short_dir, lang)
        video = build_video(frames_dir, timeline, short_dir, size=(W, H), output_name="short.mp4")
        seconds = sum(e["duration_ms"] for e in timeline) / 1000.0
        log.info(f"short ready: {seconds:.0f}s → {video}")
        return {"video_path": video, "title": script["title"] or long_script.get("title", ""), "seconds": seconds}
    except Exception as e:
        log.warning(f"short skipped: {type(e).__name__}: {str(e)[:160]}")
        return None
