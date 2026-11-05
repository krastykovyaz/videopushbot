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
