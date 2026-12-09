"""The script's speaker labels must be exactly "host1" or "host2": TTS voices, subtitle colours
and the Gemini dialogue request are all keyed on them. The model now and then writes
"host22", "Host 2" or "speaker_1"; a line with such a label used to get no Gemini voice and no
backup Edge voice, and one failed Edge call was enough to abort the whole video."""
import logging
import re

log = logging.getLogger("speakers")

HOSTS = ("host1", "host2")


def normalize_speaker(raw, previous: str | None = None) -> str:
    """Maps any label to host1/host2: the last 1 or 2 in the label wins ("host22" -> host2);
    a label without one (or none at all) takes the turn of whoever did not speak last."""
    label = str(raw or "").strip().lower()
    if label in HOSTS:
        return label
    digits = re.findall(r"[12]", label)
    if digits:
        return f"host{digits[-1]}"
    return "host2" if previous == "host1" else "host1"


def normalize_speakers(script: dict) -> int:
    """Rewrites every segment's speaker in place; returns how many labels had to be fixed."""
    fixed, previous = 0, None
    for seg in script.get("segments", []):
        speaker = normalize_speaker(seg.get("speaker"), previous)
        if seg.get("speaker") != speaker:
            log.warning(f"speaker {seg.get('speaker')!r} -> {speaker!r}")
            seg["speaker"] = speaker
            fixed += 1
        previous = speaker
    return fixed
