"""White-noise bursts at the end of Gemini TTS chunks are cut; speech, sibilants and pauses are not touched."""
import pytest

np = pytest.importorskip("numpy")          # the bot runs without numpy too (then lines are left as they are)

from pipeline import noise_tail as nt  # noqa: E402

SR = 24000


def voiced(sec, f0=140, seed=0):
    t = np.arange(int(sec * SR)) / SR
    wave = sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 25))
    return (0.25 * wave * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))).astype(np.float32)


def static(sec, seed=1):
    """'TV with no signal': flat over the whole spectrum with some bass, loud."""
    w = np.random.default_rng(seed).normal(0, 0.1, int(sec * SR) + 8).astype(np.float32)
    return (w[8:] + 0.6 * np.convolve(w, np.ones(8) / 8, "same")[8:]).astype(np.float32)


def hiss(sec, seed=2):
    """A real final 's': energy only above 4 kHz."""
    w = np.random.default_rng(seed).normal(0, 0.1, int(sec * SR) + 2).astype(np.float32)
    return ((2 * w[1:-1] - w[:-2] - w[2:]) * 0.5).astype(np.float32)


def silence(sec):
    return np.zeros(int(sec * SR), dtype=np.float32)


def test_a_noise_burst_at_the_end_of_a_chunk_is_cut_and_the_pause_is_kept():
    speech, burst, pause = voiced(1.0), static(0.15), silence(0.5)
    x = np.concatenate([speech, burst, pause, voiced(1.0, 170), static(0.12, 5), silence(0.4)])
    y, cuts, skipped = nt.clean(x, SR)
    assert len(cuts) == 2 and not skipped
    assert all(0.14 <= c["removed_s"] <= 0.22 for c in cuts)         # the burst plus the 40 ms before it
    first_cut = int(cuts[0]["time_s"] * SR)
    assert abs(first_cut - len(speech) + int(0.04 * SR)) < int(0.02 * SR)
    assert len(y) == len(x) - sum(round(c["removed_s"] * SR) for c in cuts)
    assert np.array_equal(y[:int(0.5 * SR)], x[:int(0.5 * SR)])       # the speech start is untouched
    assert np.array_equal(y[-int(0.4 * SR):], silence(0.4))           # the last pause is as it was
    assert abs(y[first_cut - 1]) < 0.02                              # faded out, no click
    assert nt.find_tails(y, SR) == []


def test_a_final_sibilant_is_not_noise():
    x = np.concatenate([voiced(1.0), hiss(0.15), silence(0.5)])
    y, cuts, _ = nt.clean(x, SR)
    assert cuts == [] and np.array_equal(x, y)


def test_a_burst_shorter_than_50_ms_is_left_alone():
    x = np.concatenate([voiced(1.0), static(0.04), silence(0.5)])
    y, cuts, _ = nt.clean(x, SR)
    assert cuts == [] and np.array_equal(x, y)


def test_noise_in_the_middle_of_speech_is_not_cut():
    x = np.concatenate([voiced(1.0), static(0.2), voiced(0.6, 160), silence(0.5)])
    y, cuts, _ = nt.clean(x, SR)
    assert cuts == [] and np.array_equal(x, y)


def test_a_suspiciously_long_burst_is_reported_not_cut():
    x = np.concatenate([voiced(1.0), static(0.5), silence(0.5)])
    y, cuts, skipped = nt.clean(x, SR)
    assert cuts == [] and np.array_equal(x, y)
    assert len(skipped) == 1 and skipped[0]["would_remove_s"] > nt.MAX_CUT_S


def test_a_recording_that_ends_in_noise_without_a_pause_is_cleaned():
    x = np.concatenate([voiced(1.0), static(0.15)])
    y, cuts, _ = nt.clean(x, SR)
    assert len(cuts) == 1 and len(y) < len(x) and nt.find_tails(y, SR) == []


def test_clean_segment_cuts_the_burst_and_keeps_the_trailing_silence_byte_for_byte():
    from pydub import AudioSegment
    pcm = np.concatenate([voiced(1.0), static(0.15), silence(0.3)])
    seg = AudioSegment((pcm * 32767).astype(np.int16).tobytes(), sample_width=2, frame_rate=SR, channels=1)
    out, removed = nt.clean_segment(seg)
    assert 0.14 <= removed <= 0.22 and len(out) < len(seg)
    assert out.raw_data[-int(0.3 * SR) * 2:] == seg.raw_data[-int(0.3 * SR) * 2:]
    assert (out.frame_rate, out.channels, out.sample_width) == (SR, 1, 2)


def test_clean_segment_leaves_clean_and_unsupported_audio_alone():
    from pydub import AudioSegment
    clean_seg = AudioSegment((np.concatenate([voiced(1.0), silence(0.3)]) * 32767).astype(np.int16).tobytes(),
                             sample_width=2, frame_rate=SR, channels=1)
    assert nt.clean_segment(clean_seg) == (clean_seg, 0.0)
    stereo = clean_seg.set_channels(2)
    assert nt.clean_segment(stereo) == (stereo, 0.0)


def test_the_cutter_can_be_switched_off(monkeypatch):
    from pydub import AudioSegment
    seg = AudioSegment((np.concatenate([voiced(1.0), static(0.15), silence(0.3)]) * 32767).astype(np.int16).tobytes(),
                       sample_width=2, frame_rate=SR, channels=1)
    monkeypatch.setattr(nt, "ENABLED", False)
    assert nt.clean_segment(seg) == (seg, 0.0)


def test_command_line_writes_the_audio_and_the_list_of_cuts(tmp_path, capsys):
    import json
    from pydub import AudioSegment
    pcm = np.concatenate([voiced(1.0), static(0.15), silence(0.5), voiced(1.0, 170), static(0.1, 7), silence(0.4)])
    src, dst = tmp_path / "book.wav", tmp_path / "clean.wav"
    AudioSegment((pcm * 32767).astype(np.int16).tobytes(), sample_width=2, frame_rate=SR, channels=1).export(str(src), format="wav")
    assert nt.main([str(src), str(dst)]) == 0
    report = json.loads((tmp_path / "clean.wav.cuts.json").read_text())
    assert len(report["cuts"]) == 2 and report["noise_tails_left"] == 0
    assert report["total_removed_s"] == pytest.approx(sum(c["removed_s"] for c in report["cuts"]), abs=0.001)
    assert len(AudioSegment.from_file(dst)) < len(AudioSegment.from_file(src))
    assert "2 cuts" in capsys.readouterr().out


def test_gemini_lines_are_cleaned_when_a_chunk_is_split(monkeypatch):
    pytest.importorskip("requests")
    from pydub import AudioSegment
    from pipeline import gemini_tts

    def pcm16(x):
        return AudioSegment((x * 32767).astype(np.int16).tobytes(), sample_width=2, frame_rate=SR, channels=1)

    audio = pcm16(np.concatenate([voiced(2.0), static(0.15), silence(0.6), voiced(2.0, 170), static(0.12, 9), silence(0.3)]))
    texts = ["a" * 40, "b" * 40]
    monkeypatch.setattr(nt, "ENABLED", False)
    raw = gemini_tts.split_dialogue(audio, texts)
    monkeypatch.setattr(nt, "ENABLED", True)
    cleaned = gemini_tts.split_dialogue(audio, texts)
    assert raw and cleaned and len(cleaned) == len(raw) == 2
    for before, after in zip(raw, cleaned):
        assert len(after) < len(before)
        assert nt.find_tails(np.frombuffer(after.raw_data, dtype=np.int16).astype(np.float32) / 32768, SR) == []
