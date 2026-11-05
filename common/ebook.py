"""EPUB / MOBI -> PDF, so e-books sent to the bot go through the normal PDF pipeline.

PyMuPDF (already a dependency) reads both formats and can write the result as a
PDF with its text layer and pictures, so no extra converter has to be installed.
"""

from pathlib import Path

EBOOK_EXTENSIONS = (".epub", ".mobi")
_FILETYPE = {".epub": "epub", ".mobi": "mobi"}


class EbookError(Exception):
    pass


def ebook_kind(mime: str, fname: str) -> str | None:
    """'epub' / 'mobi' for an e-book upload (by file name, then MIME type), else None."""
    name, mime = (fname or "").lower(), (mime or "").lower()
    for ext, kind in _FILETYPE.items():
        if name.endswith(ext):
            return kind
    if "epub" in mime:
        return "epub"
    if "mobipocket" in mime or "x-mobi" in mime:
        return "mobi"
    return None


def ebook_to_pdf(src: Path, dst: Path) -> Path:
    import fitz
    kind = _FILETYPE.get(src.suffix.lower())
    if kind is None:
        raise EbookError("Поддерживаются только файлы .epub и .mobi.")
    try:
        with fitz.open(str(src), filetype=kind) as doc:
            if doc.needs_pass:
                raise EbookError("Книга защищена паролем или DRM — прочитать её нельзя.")
            if doc.page_count == 0:
                raise EbookError("В книге нет страниц с текстом.")
            pdf_bytes = doc.convert_to_pdf()
    except EbookError:
        raise
    except Exception as e:
        raise EbookError(f"Не удалось прочитать {kind.upper()} (возможно, файл повреждён или защищён DRM): "
                         f"{str(e)[:120]}") from None
    dst.write_bytes(pdf_bytes)
    if not _has_text(dst):
        dst.unlink(missing_ok=True)
        raise EbookError("В книге только картинки, без текста — читать вслух нечего (нужен OCR).")
    return dst


def _has_text(pdf: Path) -> bool:
    import fitz
    with fitz.open(str(pdf)) as doc:
        return sum(len(page.get_text().strip()) for page in list(doc)[:30]) > 200
