"""A mislabeled speaker must not sink a video, and /retry must work for a web-page job."""
import asyncio
from pathlib import Path

import pytest

from pipeline.speakers import normalize_speaker, normalize_speakers


@pytest.mark.parametrize("raw, previous, expected", [
    ("host1", None, "host1"), ("host2", "host2", "host2"),
    ("host22", "host1", "host2"),            # the label that failed a real video on 9 Dec
    ("Host 2", None, "host2"), ("HOST_1", None, "host1"), ("speaker-1", "host2", "host1"),
    ("Ведущий", "host1", "host2"), ("Ведущий", "host2", "host1"),   # no digit: take the turn
    (None, None, "host1"), ("", "host1", "host2"),
])
def test_speaker_labels_are_mapped_to_a_host(raw, previous, expected):
    assert normalize_speaker(raw, previous) == expected


def test_normalize_speakers_fixes_the_script_in_place():
    script = {"segments": [{"speaker": "host1"}, {"speaker": "host22"}, {"speaker": "narrator"}, {"text": "x"}]}
    assert normalize_speakers(script) == 3
    assert [s["speaker"] for s in script["segments"]] == ["host1", "host2", "host1", "host2"]
    assert normalize_speakers(script) == 0


def test_a_mislabeled_line_gets_the_second_hosts_voice_not_a_robot(tmp_path, monkeypatch):
    from pydub import AudioSegment
    from pipeline import step03_tts
    voiced = []

    def fake_synth(text, speaker, out_path, lang):
        voiced.append(speaker)
        AudioSegment.silent(duration=200).export(str(out_path), format="wav")
        return True
    monkeypatch.setattr(step03_tts, "_synthesize_sync", fake_synth)
    real_export = AudioSegment.export

    def export(self, out_f=None, format="mp3", **kw):
        if format == "mp3":
            Path(out_f).write_bytes(b"mp3")
            return None
        return real_export(self, out_f, format=format, **kw)
    monkeypatch.setattr(AudioSegment, "export", export)

    script = {"segments": [{"speaker": "host1", "text": "one"}, {"speaker": "host22", "text": "two"}]}
    timeline, fallback = step03_tts.generate_tts(script, tmp_path, "ru")
    assert voiced == ["host1", "host2"] and fallback == 0
    assert [t["speaker"] for t in timeline] == ["host1", "host2"]


# ── /retry after a web-page job ──────────────────────────────────────────────
class _Event:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **k):
        self.replies.append(text)


@pytest.fixture
def web(bot_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path / "ws")
    queued = []

    async def fake_enqueue(chat_id, user_id, blocks, job_dir, langs):
        queued.append((blocks, job_dir, langs))
    monkeypatch.setattr(bot_mod, "_enqueue_langs_webpage", fake_enqueue)
    monkeypatch.setattr(bot_mod, "extract_webpage", lambda url, d: [{"text": "page", "images": []}])
    bot_mod.last_pdf.clear()
    bot_mod.last_web_source.clear()
    bot_mod.last_result.clear()
    bot_mod.last_base_job_id.clear()
    return bot_mod, queued


def test_retry_downloads_the_last_web_page_again_for_one_language(web):
    bot_mod, queued = web
    owner = bot_mod.OWNER_ID
    bot_mod.last_web_source[owner] = ({"type": "ru_auto", "url": "https://x.test/a"}, bot_mod.AUTOMOTIVE_CATEGORY)
    ev = _Event()
    asyncio.run(bot_mod._handle_retry(ev, owner, "ru"))
    assert len(queued) == 1 and queued[0][2] == ["ru"]
    assert bot_mod.job_source[queued[0][1].name]["url"] == "https://x.test/a"
    assert bot_mod.job_category[queued[0][1].name] == bot_mod.AUTOMOTIVE_CATEGORY
    assert "https://x.test/a" in bot_mod.in_flight_items


def test_retry_en_of_an_automotive_story_is_refused(web):
    bot_mod, queued = web
    owner = bot_mod.OWNER_ID
    bot_mod.last_web_source[owner] = ({"type": "ru_auto", "url": "https://x.test/a"}, bot_mod.AUTOMOTIVE_CATEGORY)
    ev = _Event()
    asyncio.run(bot_mod._handle_retry(ev, owner, "en"))
    assert not queued and "только на русском" in ev.replies[0]


def test_a_newer_pdf_wins_over_an_older_web_page(web, tmp_path):
    bot_mod, queued = web
    owner = bot_mod.OWNER_ID
    bot_mod.last_web_source[owner] = ({"type": "coindesk", "url": "https://x.test/a"}, "Crypto Ideas")
    bot_mod.last_pdf[owner] = (tmp_path / "gone.pdf", tmp_path / "job", "Crypto Ideas")
    ev = _Event()
    asyncio.run(bot_mod._handle_retry(ev, owner, "ru"))
    assert not queued and "PDF" in ev.replies[0]
