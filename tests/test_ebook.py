import zipfile

import pytest

from common import ebook


def _epub(path, body="<p>" + "Тестовая книга о дронах и больших языковых моделях. " * 12 + "</p>"):
    xhtml = f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><h1>Глава 1</h1>{body}</body></html>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("content.opf",
                   '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                   '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>T</dc:title><dc:language>ru</dc:language>'
                   '<dc:identifier id="id">x</dc:identifier></metadata>'
                   '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                   '<spine><itemref idref="c1"/></spine></package>')
        z.writestr("c1.xhtml", xhtml)
    return path


@pytest.mark.parametrize("mime,name,kind", [
    ("application/epub+zip", "book.bin", "epub"),
    ("", "The.Economist.2026.10.31.EPUB", "epub"),
    ("application/x-mobipocket-ebook", "", "mobi"),
    ("application/octet-stream", "Novel.mobi", "mobi"),
    ("application/pdf", "paper.pdf", None),
    ("", "", None),
])
def test_ebook_kind_is_read_from_name_or_mime_type(mime, name, kind):
    assert ebook.ebook_kind(mime, name) == kind


def test_epub_becomes_a_pdf_with_its_text(tmp_path):
    import fitz
    dst = ebook.ebook_to_pdf(_epub(tmp_path / "input.epub"), tmp_path / "input.pdf")
    with fitz.open(str(dst)) as doc:
        assert doc.is_pdf and doc.page_count >= 1
        assert "больших языковых моделях" in doc[0].get_text()


def test_epub_without_text_is_rejected(tmp_path):
    with pytest.raises(ebook.EbookError, match="только картинки"):
        ebook.ebook_to_pdf(_epub(tmp_path / "input.epub", body="<p>.</p>"), tmp_path / "input.pdf")
    assert not (tmp_path / "input.pdf").exists()


def test_broken_or_drm_files_get_a_clear_message(tmp_path):
    bad = tmp_path / "input.mobi"
    bad.write_bytes(b"not a book at all" * 50)
    with pytest.raises(ebook.EbookError, match="MOBI"):
        ebook.ebook_to_pdf(bad, tmp_path / "input.pdf")
    other = tmp_path / "input.txt"
    other.write_text("x")
    with pytest.raises(ebook.EbookError, match="epub"):
        ebook.ebook_to_pdf(other, tmp_path / "input.pdf")


# ── a magazine / collection is split into articles ───────────────────────────
def _magazine(path, n=10, words=450):
    """An EPUB with n chapters (one file each) and an NCX table of contents."""
    def chapter(i):
        body = " ".join(f"Статья{i} слово{k}" for k in range(words))
        return (f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>A{i}</title></head>'
                f'<body><h1>Заголовок статьи номер {i}</h1><p>{body}</p><p>Конец статьи {i}.</p></body></html>')
    items = "".join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(n))
    spine = "".join(f'<itemref idref="c{i}"/>' for i in range(n))
    nav = "".join(f'<navPoint id="n{i}" playOrder="{i + 1}"><navLabel><text>Заголовок статьи номер {i}</text></navLabel>'
                  f'<content src="c{i}.xhtml"/></navPoint>' for i in range(n))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("content.opf",
                   '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                   '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>M</dc:title><dc:language>ru</dc:language>'
                   '<dc:identifier id="id">x</dc:identifier></metadata>'
                   f'<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>{items}</manifest>'
                   f'<spine toc="ncx">{spine}</spine></package>')
        z.writestr("toc.ncx",
                   '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/>'
                   f'<docTitle><text>M</text></docTitle><navMap>{nav}</navMap></ncx>')
        for i in range(n):
            z.writestr(f"c{i}.xhtml", chapter(i))
    return path


def test_magazine_articles_are_found_from_the_table_of_contents(tmp_path):
    arts = ebook.ebook_articles(_magazine(tmp_path / "m.epub"))
    assert len(arts) == 10 and [a["title"] for a in arts][:2] == ["Заголовок статьи номер 0", "Заголовок статьи номер 1"]
    assert all(a["chars"] >= ebook.MIN_ARTICLE_CHARS and a["end"] > a["start"] for a in arts)
    assert ebook.is_collection(arts)


def test_a_plain_book_or_a_few_long_chapters_is_not_split(tmp_path, monkeypatch):
    assert ebook.ebook_articles(_epub(tmp_path / "one.epub")) == []                 # no table of contents
    assert not ebook.is_collection([])
    few = ebook.ebook_articles(_magazine(tmp_path / "few.epub", n=4))
    assert len(few) == 4 and not ebook.is_collection(few)                           # too few pieces
    long_chapters = [{"chars": 60000}] * 20
    assert not ebook.is_collection(long_chapters)                                   # chapters of a book, not articles
    monkeypatch.setattr(ebook, "SPLIT_MAX_ARTICLES", 0)
    assert not ebook.is_collection(ebook.ebook_articles(_magazine(tmp_path / "m.epub")))   # switched off


def test_pick_uses_the_models_choice_and_falls_back_to_the_longest(tmp_path):
    arts = [{"title": f"t{i}", "snippet": "s", "chars": 1000 + i * 10, "start": i, "end": i + 1} for i in range(12)]
    prompts = []
    picked = ebook.pick_articles(arts, 3, generate=lambda p: prompts.append(p) or '```json\n{"picks": [7, 2, 11]}\n```')
    assert [a["title"] for a in picked] == ["t1", "t6", "t10"] and "1. t0" in prompts[0]      # book order
    longest = ["t9", "t10", "t11"]
    assert [a["title"] for a in ebook.pick_articles(arts, 3, generate=lambda p: "not json")] == longest
    assert [a["title"] for a in ebook.pick_articles(arts, 3, generate=lambda p: '{"picks": [1, 99]}')] == longest
    def down(prompt):
        raise RuntimeError("quota")
    assert [a["title"] for a in ebook.pick_articles(arts, 3, generate=down)] == longest


def test_an_article_pdf_holds_that_article_only(tmp_path):
    import fitz
    src = _magazine(tmp_path / "m.epub")
    book = ebook.ebook_to_pdf(src, tmp_path / "book.pdf")
    arts = ebook.ebook_articles(src)
    out = ebook.article_to_pdf(book, arts[3], tmp_path / "a3.pdf")
    with fitz.open(str(out)) as doc:
        text = " ".join(page.get_text() for page in doc)
    assert "Заголовок статьи номер 3" in text and "Конец статьи 3." in text
    assert "Статья2" not in text and "Статья4" not in text
    with pytest.raises(ebook.EbookError, match="вырезать"):
        ebook.article_to_pdf(book, dict(arts[3], end=10 ** 6), tmp_path / "bad.pdf")
    assert not (tmp_path / "bad.pdf").exists()


def test_a_kf8_book_saved_as_mobi_gets_a_useful_message(tmp_path, monkeypatch):
    import fitz
    class _Doc:
        needs_pass, page_count = False, 3
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def convert_to_pdf(self):
            d = fitz.open(); d.new_page(); return d.tobytes()
    monkeypatch.setattr(fitz, "open", lambda *a, **k: _Doc() if k.get("filetype") == "mobi" else fitz.Document(*a, **k))
    src = tmp_path / "input.mobi"
    src.write_bytes(b"x")
    with pytest.raises(ebook.EbookError, match="KF8/AZW3"):
        ebook.ebook_to_pdf(src, tmp_path / "input.pdf")
