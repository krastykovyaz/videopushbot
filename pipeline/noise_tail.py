"""
Removes the burst of white noise that Gemini TTS sometimes leaves at the end of a speech chunk
(0.1-0.2 s of "TV with no signal" right before a pause or before the next speaker).

The detector and the cut are the reference implementation (_noisy, cut_noise_tail), unchanged.
Around it:
  * clean_segment()  - for one pydub AudioSegment (used by pipeline/gemini_tts.py on every line)
  * clean()          - for a long recording: finds the chunk ends (speech followed by a pause)
                       and cleans each of them
  * find_tails()     - the same detector, to check that nothing is left
  * command line     - python -m pipeline.noise_tail IN OUT [--min-pause 0.3] [--plots 5]
                       writes OUT and OUT.cuts.json (every cut: time in the original, seconds removed)

Only chunk ends are touched, never the start, the middle, the volume, the speed or the pause that
follows the chunk. A cut longer than MAX_CUT_S is not made but reported ("if in doubt, cut less").
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import numpy as np

log = logging.getLogger("noise_tail")

ENABLED = os.getenv("GEMINI_TTS_NOISE_TAIL_CUT", "1") != "0"
MAX_CUT_S = 0.4          # typical cut is 0.1-0.15 s; more than this is suspicious, so it is only reported
QUIET_RMS = 0.002        # a frame below this (about -54 dBFS) belongs to a pause
MIN_PAUSE_S = 0.3        # a pause this long (or the end of the file) ends a chunk
WINDOW_S = 0.7           # a little more than the 0.6 s the detector looks at


# ---- reference implementation (sample rate any, mono float samples in -1..1) -------------------
def _noisy(fr, sr):
    sp = np.abs(np.fft.rfft(fr * np.hanning(len(fr)))) ** 2
    f = np.fft.rfftfreq(len(fr), 1 / sr)
    tot = sp.sum() + 1e-12
    band = sp[(f > 80) & (f < 10000)] + 1e-12
    flat = np.exp(np.log(band).mean()) / band.mean()
    lo = sp[(f > 80) & (f < 1500)].sum() / tot
    rms = np.sqrt((fr ** 2).mean())
    return flat > 0.3 and lo > 0.1 and rms > 0.02


def cut_noise_tail(x, sr):
    H = int(0.01 * sr); n = min(len(x) // H, 60)
    if n < 8: return x, 0.0
    base = len(x) - n * H
    fl = [_noisy(x[base + i*H: base + (i+1)*H], sr) for i in range(n)]
    first, gap, i = None, 0, n - 1
    while i >= 0:
        if fl[i]: first, gap = i, 0
        else:
            gap += 1
            if gap > 2 and first is not None: break
            if gap > 3 and first is None: break
        i -= 1
    if first is None or sum(fl[first:]) < 5: return x, 0.0
    cut = max(base + first * H - int(0.04 * sr), 1)
    y = x[:cut].copy(); k = min(int(0.03 * sr), len(y)); y[-k:] *= np.linspace(1, 0, k, dtype=y.dtype)
    return y, (len(x) - cut) / sr
# -------------------------------------------------------------------------------------------------


def _frame_rms(x, sr):
    H = int(0.01 * sr)
    n = len(x) // H
    return np.sqrt((x[:n * H].reshape(n, H).astype(np.float64) ** 2).mean(axis=1)), H


def _speech_end(rms, H, length):
    """Sample where the last loud frame ends (the speech before the trailing silence), or None."""
    loud = np.nonzero(rms >= QUIET_RMS)[0]
    if len(loud) == 0:
        return None
    return length if loud[-1] + 1 >= len(rms) else int(loud[-1] + 1) * H


def chunk_ends(x, sr, min_pause_s=MIN_PAUSE_S):
    """Sample positions where speech stops: the start of every quiet run of at least min_pause_s,
    and the end of the speech at the end of the file."""
    rms, H = _frame_rms(x, sr)
    n = len(rms)
    quiet = rms < QUIET_RMS
    need = max(1, int(round(min_pause_s / 0.01)))
    ends, i = [], 0
    while i < n:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < n and quiet[j]:
            j += 1
        if j - i >= need and i > 0:
            ends.append(i * H)
        i = j
    last = _speech_end(rms, H, len(x))
    if last is not None and (not ends or last > ends[-1]):
        ends.append(last)
    return ends


def _cut_at(x, end, sr, floor=0):
    """The noise tail of the chunk that ends at sample `end`: (start, y) where y replaces
    x[start:end], or None when there is no noise tail. Never looks before `floor`."""
    start = max(floor, end - int(WINDOW_S * sr))
    window = x[start:end]
    y, _ = cut_noise_tail(window, sr)
    if len(y) == len(window):
        return None
    return start, y


def clean(x, sr, min_pause_s=MIN_PAUSE_S):
    """x: mono float32 samples. Returns (cleaned samples, cuts, skipped). `cuts` give the time of
    each cut in the ORIGINAL recording and the seconds removed."""
    pieces, cuts, skipped, copied = [], [], [], 0
    for end in chunk_ends(x, sr, min_pause_s):
        if end <= copied:
            continue
        hit = _cut_at(x, end, sr, floor=copied)
        if hit is None:
            continue
        start, y = hit
        removed = end - (start + len(y))
        at = round((end - removed) / sr, 3)
        if removed / sr > MAX_CUT_S:
            skipped.append({"time_s": at, "would_remove_s": round(removed / sr, 3)})
            continue
        pieces += [x[copied:start], y]
        copied = end
        cuts.append({"time_s": at, "removed_s": round(removed / sr, 3)})
    pieces.append(x[copied:])
    return np.concatenate(pieces).astype(x.dtype, copy=False), cuts, skipped


def find_tails(x, sr, min_pause_s=MIN_PAUSE_S):
    """Chunk ends where the detector still finds a noise tail: [(time_s, seconds)]. Should be empty."""
    found = []
    for end in chunk_ends(x, sr, min_pause_s):
        hit = _cut_at(x, end, sr)
        if hit is not None:
            start, y = hit
            found.append((round((start + len(y)) / sr, 3), round((end - start - len(y)) / sr, 3)))
    return found


def clean_segment(seg):
    """pydub AudioSegment (one spoken line) -> (segment, seconds removed). Only the end of the
    speech is examined; the silence after it stays exactly as it was. Anything but mono 16-bit,
    and any failure, returns the segment untouched."""
    if not ENABLED or seg.channels != 1 or seg.sample_width != 2 or len(seg) < 100:
        return seg, 0.0
    try:
        from pydub import AudioSegment
        a = np.frombuffer(seg.raw_data, dtype=np.int16)
        x = a.astype(np.float32) / 32768.0
        sr = seg.frame_rate
        rms, H = _frame_rms(x, sr)
        end = _speech_end(rms, H, len(x))
        if end is None:
            return seg, 0.0
        found = _cut_at(x, end, sr)
        if found is None:
            return seg, 0.0
        start, y = found
        removed = end - (start + len(y))
        if removed / sr > MAX_CUT_S:
            log.warning(f"noise tail of {removed / sr:.2f} s at {(end - removed) / sr:.2f} s is too long to cut "
                        f"automatically, left as it is")
            return seg, 0.0
        mid = np.clip(np.rint(y * 32768.0), -32768, 32767).astype(np.int16)
        data = np.concatenate([a[:start], mid, a[end:]]).tobytes()
        return AudioSegment(data=data, sample_width=2, frame_rate=sr, channels=1), removed / sr
    except Exception as e:                                     # never lose a line over this
        log.warning(f"noise tail check failed ({type(e).__name__}: {e}), line left as it is")
        return seg, 0.0


# ---- command line -------------------------------------------------------------------------------
def _plots(x, y, sr, cuts, base: Path, count):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib is not installed: no spectrograms")
        return
    spread = int(5 * sr)
    for number, cut in enumerate(cuts[:count], 1):
        centre = int(cut["time_s"] * sr)
        fig, axes = plt.subplots(2, 1, figsize=(10, 6), sharex=True)
        for ax, signal, title in ((axes[0], x, "original"), (axes[1], y, "cleaned")):
            part = signal[max(0, centre - spread):centre + spread]
            with np.errstate(divide="ignore"):                  # digital silence is -inf dB
                ax.specgram(part, NFFT=512, Fs=sr, noverlap=384, cmap="magma")
            ax.set_title(f"{title}: cut at {cut['time_s']:.2f} s, {cut['removed_s']:.2f} s removed")
            ax.set_ylabel("Hz")
        axes[1].set_xlabel("seconds (10 s around the cut)")
        fig.tight_layout()
        out = base.with_name(f"{base.name}.cut{number}.png")
        fig.savefig(out, dpi=90)
        plt.close(fig)
        print("spectrogram:", out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cut the white-noise burst from the ends of speech chunks.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--min-pause", type=float, default=MIN_PAUSE_S,
                    help="a pause at least this long (seconds) ends a chunk (default %(default)s)")
    ap.add_argument("--plots", type=int, default=0, help="draw spectrograms around the first N cuts")
    args = ap.parse_args(argv)

    from pydub import AudioSegment
    source = Path(args.input)
    seg = AudioSegment.from_file(source)
    if seg.channels != 1:
        print("only mono audio is supported (Gemini TTS output is mono)")
        return 2
    if seg.sample_width != 2:
        seg = seg.set_sample_width(2)
    sr = seg.frame_rate
    x = np.frombuffer(seg.raw_data, dtype=np.int16).astype(np.float32) / 32768.0

    y, cuts, skipped = clean(x, sr, args.min_pause)
    out = Path(args.output)
    fmt = out.suffix.lstrip(".").lower() or source.suffix.lstrip(".").lower()
    data = np.clip(np.rint(y * 32768.0), -32768, 32767).astype(np.int16)
    AudioSegment(data=data.tobytes(), sample_width=2, frame_rate=sr, channels=1).export(str(out), format=fmt)

    left = find_tails(y, sr, args.min_pause)
    report = {"input": str(source), "output": str(out), "sample_rate": sr,
              "total_removed_s": round(sum(c["removed_s"] for c in cuts), 3),
              "cuts": cuts, "not_cut_too_long": skipped, "noise_tails_left": len(left)}
    Path(str(out) + ".cuts.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    for c in cuts:
        print(f"cut at {c['time_s']:9.3f} s   removed {c['removed_s']:.3f} s")
    for c in skipped:
        print(f"NOT cut (too long, check by ear): at {c['time_s']:.3f} s, would remove {c['would_remove_s']:.3f} s")
    print(f"{len(cuts)} cuts, {report['total_removed_s']:.2f} s removed in total; "
          f"noise tails left after cleaning: {len(left)}; report: {out}.cuts.json")
    if args.plots:
        _plots(x, y, sr, cuts, out, args.plots)
    return 0


if __name__ == "__main__":
    sys.exit(main())
