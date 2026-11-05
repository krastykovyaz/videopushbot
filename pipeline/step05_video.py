"""
Шаг 5: Сборка финального видео через ffmpeg.
Каждый кадр держится ровно столько, сколько длится реплика.
"""

import json
import logging
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("step05")


def build_video(frames_dir: Path, timeline: list[dict], job_dir: Path,
                size: tuple[int, int] = (1920, 1080), output_name: str = "output_video.mp4") -> Path:
    """
    Собирает MP4 из кадров + аудио.
    Возвращает путь к готовому видео.
    """
    audio_path = job_dir / "final_audio.mp3"
    output_path = job_dir / output_name

    if not audio_path.exists():
        raise FileNotFoundError(f"Аудио не найдено: {audio_path}")

    # Создать concat-файл для ffmpeg
    concat_path = job_dir / "concat.txt"
    exact_seconds = _write_concat(timeline, frames_dir, concat_path)

    # A fixed 600s limit killed long renders on a small server (-preset slow at
    # 1080p); allow ~3x the audio length, never less than 10 minutes.
    total_sec = sum(e["duration_ms"] for e in timeline) / 1000.0
    _run_ffmpeg(concat_path, audio_path, output_path, timeout=max(600, int(total_sec * 3)), size=size,
                duration=exact_seconds)

    size_mb = output_path.stat().st_size / 1024 / 1024
    log.info(f"Видео готово: {size_mb:.1f} МБ → {output_path}")
    return output_path


def _write_concat(timeline: list[dict], frames_dir: Path, concat_path: Path) -> float:
    """Записать ffmpeg concat-файл. Реплика может состоять из нескольких кадров
    (фрагменты субтитров, entry["frames"]) — их длительности в сумме дают
    длительность реплики, так что звук не рассинхронизируется."""
    pieces = []                       # (frame path, seconds)
    previous = None
    for entry in timeline:
        frames = entry.get("frames") or [{
            "path": entry.get("frame_path") or str(frames_dir / f"frame_{entry['seg_id']:04d}.png"),
            "duration_ms": entry["duration_ms"],
        }]
        for k, fr in enumerate(frames):
            frame = Path(fr["path"])
            if not frame.exists():
                # Skipping the frame shifts every later slide earlier than its audio.
                # Hold the previous slide for this frame's duration instead.
                if previous is None:
                    log.warning(f"Кадр не найден: {frame}, пропускаю (нет предыдущего кадра)")
                    continue
                log.warning(f"Кадр не найден: {frame}, показываю предыдущий кадр")
                frame = previous
            previous = frame
            seconds = fr["duration_ms"] / 1000.0
            if k == len(frames) - 1:
                seconds += 0.3        # the pause the audio inserts between replies
            pieces.append((frame, seconds))
    if not pieces:
        raise RuntimeError(f"Нет ни одного кадра в {frames_dir}")

    lines = []
    for frame, seconds in pieces:
        lines.append(f"file '{frame.resolve()}'")
        lines.append(f"duration {seconds:.3f}")
    # Последний кадр повторяем без duration (требование ffmpeg concat)
    lines.append(f"file '{pieces[-1][0].resolve()}'")

    with open(concat_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    log.info(f"Concat файл: {len(pieces)} кадров → {concat_path}")
    return sum(seconds for _, seconds in pieces)


def _run_ffmpeg(concat_path: Path, audio_path: Path, output_path: Path, timeout: int = 600,
                size: tuple[int, int] = (1920, 1080), duration: float | None = None):
    """Запустить ffmpeg для сборки видео."""
    cmd = [
        "ffmpeg", "-y",
        # Входные кадры
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_path),
        # Аудио
        "-i", str(audio_path),
        # Видео — высокое качество для статичных слайдов
        "-c:v", "libx264",
        "-preset", "slow",
        "-crf", "18",
        "-tune", "stillimage",    # оптимизация кодека для статичного контента
        "-pix_fmt", "yuv420p",
        "-vf", (
            # fps as a filter, not "-r 24": with the concat demuxer the -r option stretched
            # the video by seconds (ffmpeg 4.4), so it no longer matched the audio.
            "fps=24,"
            f"scale={size[0]}:{size[1]}:force_original_aspect_ratio=decrease,"
            f"pad={size[0]}:{size[1]}:(ow-iw)/2:(oh-ih)/2:color=0f0f14,"
            "format=yuv420p"
        ),
        # Аудио — высокое качество
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",          # 44.1kHz (не дефолтные 24kHz Edge TTS)
        "-ac", "2",              # стерео
        "-shortest",
        # The concat demuxer keeps its last frame on screen for a few seconds more than
        # the audio lasts and -shortest does not trim it: cut at the exact length.
        *(["-t", f"{duration:.3f}"] if duration else []),
        "-movflags", "+faststart",
        str(output_path),
    ]

    log.info(f"ffmpeg: {' '.join(cmd[:8])}...")
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    if result.returncode != 0:
        log.error(f"ffmpeg stderr:\n{result.stderr[-2000:]}")
        raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}")

    log.info("ffmpeg завершён успешно")