"""The Telegram message handler: which file goes down which path."""
import asyncio
from pathlib import Path

import pytest


class _Attr:
    def __init__(self, name):
        self.file_name = name


class _Doc:
    def __init__(self, name, mime):
        self.mime_type, self.attributes = mime, [_Attr(name)]


class _Event:
    _next_id = 1000

    def __init__(self, bot_mod, name=None, mime="", text=""):
        _Event._next_id += 1
        self.id, self.chat_id, self.text = _Event._next_id, 55, text
        self.document = _Doc(name, mime) if name else None
        self.replies = []
        self._owner = bot_mod.OWNER_ID

    async def get_sender(self):
        return type("S", (), {"id": self._owner})()

    async def reply(self, text, **k):
        self.replies.append(text)


@pytest.fixture
def handler(bot_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "HANDLED_MESSAGES_FILE", tmp_path / "handled.json")
    monkeypatch.setattr(bot_mod, "handled_messages", [])
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path / "ws")
    calls = {"process": [], "downloads": []}

    async def download(document, file):
        Path(file).write_bytes(b"data")
        calls["downloads"].append(Path(file).name)
    async def process(chat_id, user_id, pdf_path, job_dir, **k):
        calls["process"].append(Path(pdf_path))
    monkeypatch.setattr(bot_mod.client, "download_media", download)
    monkeypatch.setattr(bot_mod, "process_pdf", process)
    return bot_mod, calls


def _run(bot_mod, event):
    asyncio.run(bot_mod.handle_message(event))
    return event


def test_a_pdf_goes_straight_to_processing(handler):
    bot_mod, calls = handler
    ev = _run(bot_mod, _Event(bot_mod, "Paper.PDF", "application/octet-stream"))
    assert calls["downloads"] == ["input.pdf"] and len(calls["process"]) == 1
    assert calls["process"][0].name == "input.pdf" and calls["process"][0].exists()
    assert any("Скачиваю PDF" in r for r in ev.replies)


def test_other_file_types_are_refused_with_the_list_of_formats(handler):
    bot_mod, calls = handler
    ev = _run(bot_mod, _Event(bot_mod, "notes.txt", "text/plain"))
    assert calls["process"] == [] and calls["downloads"] == []
    assert "PDF-, EPUB-, MOBI- или DjVu" in ev.replies[0]


def test_the_same_message_is_handled_once(handler):
    bot_mod, calls = handler
    ev = _Event(bot_mod, "a.pdf", "application/pdf")
    _run(bot_mod, ev)
    _run(bot_mod, ev)                                           # replayed by catch-up after a restart
    assert len(calls["process"]) == 1


def test_an_epub_is_converted_then_processed_as_one_book(handler, monkeypatch):
    bot_mod, calls = handler
    converted = []
    monkeypatch.setattr(bot_mod, "ebook_to_pdf", lambda src, dst: converted.append(src.name) or dst.write_bytes(b"%PDF"))
    monkeypatch.setattr(bot_mod, "ebook_articles", lambda src: [])
    ev = _run(bot_mod, _Event(bot_mod, "novel.epub", "application/epub+zip"))
    assert converted == ["input.epub"] and len(calls["process"]) == 1
    assert not (calls["process"][0].parent / "input.epub").exists()         # the source book is not kept
    assert any("сконвертирован" in r for r in ev.replies)


def test_a_book_that_cannot_be_read_is_reported_and_not_processed(handler, monkeypatch):
    bot_mod, calls = handler
    def broken(src, dst):
        raise bot_mod.EbookError("защищена DRM")
    monkeypatch.setattr(bot_mod, "ebook_to_pdf", broken)
    ev = _run(bot_mod, _Event(bot_mod, "locked.mobi", ""))
    assert calls["process"] == [] and any("защищена DRM" in r for r in ev.replies)


def _collection(n=12):
    return [{"title": f"Статья {i}", "snippet": "s", "chars": 9000, "start": i, "end": i + 1} for i in range(n)]


def test_a_magazine_becomes_one_job_per_chosen_article(handler, monkeypatch):
    bot_mod, calls = handler
    arts = _collection()
    monkeypatch.setattr(bot_mod, "ebook_to_pdf", lambda src, dst: dst.write_bytes(b"%PDF"))
    monkeypatch.setattr(bot_mod, "ebook_articles", lambda src: arts)
    monkeypatch.setattr(bot_mod, "pick_articles", lambda a: [a[1], a[5], a[9]])
    cut = []
    monkeypatch.setattr(bot_mod, "article_to_pdf", lambda book, art, dst: cut.append(art["title"]) or dst.write_bytes(b"%PDF"))
    ev = _run(bot_mod, _Event(bot_mod, "TheEconomist.epub", "application/epub+zip"))
    assert cut == ["Статья 1", "Статья 5", "Статья 9"]
    assert len(calls["process"]) == 3 and len({p.parent for p in calls["process"]}) == 3     # a job folder each
    assert "12 статей" in ev.replies[-1] and "Статья 5" in ev.replies[-1]


def test_caption_whole_keeps_a_magazine_as_one_video(handler, monkeypatch):
    bot_mod, calls = handler
    monkeypatch.setattr(bot_mod, "ebook_to_pdf", lambda src, dst: dst.write_bytes(b"%PDF"))
    monkeypatch.setattr(bot_mod, "ebook_articles", lambda src: _collection())
    monkeypatch.setattr(bot_mod, "pick_articles", lambda a: pytest.fail("must not split"))
    _run(bot_mod, _Event(bot_mod, "TheEconomist.epub", "application/epub+zip", text="Целиком, пожалуйста"))
    assert len(calls["process"]) == 1


def test_one_failing_article_does_not_stop_the_others(handler, monkeypatch):
    bot_mod, calls = handler
    monkeypatch.setattr(bot_mod, "ebook_to_pdf", lambda src, dst: dst.write_bytes(b"%PDF"))
    monkeypatch.setattr(bot_mod, "ebook_articles", lambda src: _collection())
    monkeypatch.setattr(bot_mod, "pick_articles", lambda a: a[:3])
    def cut(book, art, dst):
        if art["title"] == "Статья 1":
            raise bot_mod.EbookError("не вырезать")
        dst.write_bytes(b"%PDF")
    monkeypatch.setattr(bot_mod, "article_to_pdf", cut)
    ev = _run(bot_mod, _Event(bot_mod, "m.epub", ""))
    assert len(calls["process"]) == 2 and any("Статья 1" in r and "не вырезать" in r for r in ev.replies)


def test_plain_text_gets_a_hint(handler):
    bot_mod, calls = handler
    ev = _run(bot_mod, _Event(bot_mod, text="привет"))
    assert calls["process"] == [] and "Не понял" in ev.replies[0]
