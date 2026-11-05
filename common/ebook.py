"""EPUB / MOBI -> PDF, so e-books sent to the bot go through the normal PDF pipeline.

PyMuPDF (already a dependency) reads both formats and can write the result as a
PDF with its text layer and pictures, so no extra converter has to be installed.
"""

import json
import logging
import os
import re
import statistics
from pathlib import Path

log = logging.getLogger("ebook")

EBOOK_EXTENSIONS = (".epub", ".mobi")
_FILETYPE = {".epub": "epub", ".mobi": "mobi"}

# A magazine or a collection of essays makes a poor single episode (the script
# would sample its beginning, middle and end). When the table of contents shows
# many article-sized pieces, the most interesting ones become episodes instead.
SPLIT_MAX_ARTICLES = int(os.getenv("EBOOK_SPLIT_ARTICLES", "3"))      # 0 = never split
SPLIT_MIN_ARTICLES = 8
PDF_MIN_PAGES = 40                        # a PDF this short with bookmarks is a paper with sections, not a magazine
# "Chapter 3", "Глава 12. Возвращение", "IV": the contents of a book, whose chapters are
# not stand-alone articles, however many and however short they are.
_CHAPTER_TITLE = re.compile(
    r"^\s*(chapter|part|book|section|глава|часть|книга|раздел|§)\s*[0-9ivxlcdm]+\b[.):]?.{0,30}$"   # "Chapter 3", "Part II"
    r"|^\s*[0-9]{1,3}[.):](\s.{0,30})?$"                                                           # "3." / "12. Возвращение"
    r"|^\s*[ivxlcdm]{1,6}[.)](\s.{0,30})?$",                                                       # "IV. The Fall"
    re.IGNORECASE)
MIN_ARTICLE_CHARS = 2500
MAX_MEDIAN_ARTICLE_CHARS = 30000          # longer pieces are book chapters, not articles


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
        if kind == "mobi":
            # MuPDF reads classic MOBI only; a KF8/AZW3 book saved as .mobi opens but has no text.
            raise EbookError("В этом MOBI не найден текст: похоже, это новый формат Kindle (KF8/AZW3) "
                             "или книга с DRM. Сконвертируй её в EPUB (например, в Calibre) и пришли снова.")
        raise EbookError("В книге только картинки, без текста — читать вслух нечего (нужен OCR).")
    return dst


# ── Splitting a magazine / collection into articles ──────────────────────────
def ebook_articles(src: Path) -> list[dict]:
    """Article-sized pieces of the book, from its table of contents:
    [{"title", "start", "end" (page range, end exclusive), "chars", "snippet"}].
    Uses the contents level that yields the most pieces with real text."""
    import fitz
    suffix = src.suffix.lower()
    kind = "pdf" if suffix == ".pdf" else _FILETYPE.get(suffix)
    if kind is None:
        return []
    try:
        with fitz.open(str(src), filetype=kind) as doc:
            if kind == "pdf" and doc.page_count < PDF_MIN_PAGES:
                return []
            toc = [(lvl, " ".join(str(title).split()), page - 1) for lvl, title, page in doc.get_toc()
                   if 1 <= page <= doc.page_count]
            if not toc:
                return []
            page_text = [doc[i].get_text() for i in range(doc.page_count)]
    except Exception as e:
        log.warning(f"ebook_articles: could not read the contents ({type(e).__name__}: {str(e)[:100]})")
        return []

    def starts_page(page: int, title: str) -> bool:
        """Does this piece begin at the top of its page (as opposed to mid-page)?"""
        return _norm(title)[:16] in _norm(page_text[page][:400])[:120 + 16]

    best: list[dict] = []
    for level in sorted({lvl for lvl, _, _ in toc})[:3]:
        marks = sorted(((page, title) for lvl, title, page in toc if lvl <= level), key=lambda m: m[0])
        pieces = []
        for (start, title), nxt in zip(marks, marks[1:] + [(len(page_text), "")]):
            end, next_title = nxt[0], None
            if nxt[1] and not starts_page(nxt[0], nxt[1]):
                end, next_title = nxt[0] + 1, nxt[1]       # the next piece begins mid-page: that page is shared
            if end <= start or not title:
                continue
            text = "".join(page_text[start:end])
            if len(text.strip()) >= MIN_ARTICLE_CHARS:
                pieces.append({"title": title[:140], "start": start, "end": end, "chars": len(text),
                               "snippet": " ".join(text.split())[:300],
                               "cut_top": not starts_page(start, title), "next_title": next_title})
        if len(pieces) > len(best):                       # ties keep the higher (coarser) level: better titles
            best = pieces
    return best


def is_collection(articles: list[dict]) -> bool:
    """True for a magazine / essay collection (many article-sized pieces), False for a
    book with long chapters or without a usable table of contents."""
    if SPLIT_MAX_ARTICLES <= 0 or len(articles) < SPLIT_MIN_ARTICLES:
        return False
    if sum(bool(_CHAPTER_TITLE.match(a.get("title", ""))) for a in articles) >= len(articles) / 2:
        return False                                     # a book's numbered chapters
    return statistics.median(a["chars"] for a in articles) <= MAX_MEDIAN_ARTICLE_CHARS


_PICK_PROMPT = """Below is the table of contents of a magazine or a collection of articles.
Pick the {n} pieces that would make the most interesting podcast episodes for a curious general audience:
concrete, surprising, with facts and numbers; skip editorials' summaries, letters, indexes, obituaries,
advertisements, licences and tables of contents.

Return ONLY JSON: {{"picks": [numbers of the chosen pieces]}}

{listing}
"""


def pick_articles(articles: list[dict], n: int = None, generate=None) -> list[dict]:
    """The n most interesting articles (Gemini's choice), in the book's order.
    Falls back to the longest ones if the model is unavailable or answers nonsense."""
    n = min(n or SPLIT_MAX_ARTICLES, len(articles))
    fallback = sorted(sorted(articles, key=lambda a: a["chars"], reverse=True)[:n], key=lambda a: a["start"])
    listing = "\n".join(f"{i + 1}. {a['title']} — {a['snippet'][:160]}" for i, a in enumerate(articles[:150]))
    try:
        if generate is None:
            from common import gemini_models
            generate = lambda prompt: gemini_models.generate_text(prompt, timeout=60, json_mode=True).text
        reply = generate(_PICK_PROMPT.format(n=n, listing=listing))
        picks = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", reply.strip())).get("picks", [])
        chosen = sorted({int(p) - 1 for p in picks if isinstance(p, (int, float)) or str(p).isdigit()})
        chosen = [i for i in chosen if 0 <= i < len(articles)][:n]
        if len(chosen) == n:
            return [articles[i] for i in chosen]
        log.warning(f"pick_articles: unusable answer ({len(chosen)} of {n} valid), taking the longest articles")
    except Exception as e:
        log.warning(f"pick_articles: {type(e).__name__}: {str(e)[:100]} — taking the longest articles")
    return fallback


def article_to_pdf(book_pdf: Path, article: dict, dst: Path) -> Path:
    """Writes one article's pages as its own PDF. book_pdf is the whole book already
    converted by ebook_to_pdf(): its pages match the page numbers in `article`."""
    import fitz
    try:
        with fitz.open(str(book_pdf)) as book, fitz.open() as out:
            if article["end"] > book.page_count:
                raise ValueError("page range outside the converted book")
            out.insert_pdf(book, from_page=article["start"], to_page=article["end"] - 1)
            # Pages shared with a neighbour: blank the neighbour's part, so the episode
            # is written from this article only.
            if article.get("cut_top"):
                top = _find_heading(out[0], article["title"])
                if top is not None:
                    out[0].add_redact_annot(fitz.Rect(0, 0, out[0].rect.width, max(0, top - 2)))
                    out[0].apply_redactions()
            if article.get("next_title"):
                last = out[out.page_count - 1]
                top = _find_heading(last, article["next_title"], below=(_find_heading(last, article["title"]) or -1)
                                    if out.page_count == 1 else -1)
                if top is not None:
                    last.add_redact_annot(fitz.Rect(0, max(0, top - 2), last.rect.width, last.rect.height))
                    last.apply_redactions()
            out.save(str(dst))
    except Exception as e:
        dst.unlink(missing_ok=True)
        raise EbookError(f"Не удалось вырезать статью «{article['title'][:60]}»: {str(e)[:100]}") from None
    return dst


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", text.lower())


def _find_heading(page, title: str, below: float = -1) -> float | None:
    """Top y of the heading on the page (searching ever shorter beginnings of the
    title, since a long heading is usually broken over several lines), or None."""
    words = " ".join(title.split())
    for size in (60, 40, 25, 15):
        if len(words) < 8:
            break
        hits = [r for r in page.search_for(words[:size]) if r.y0 > below]
        if hits:
            return min(r.y0 for r in hits)
    return None


def _has_text(pdf: Path) -> bool:
    import fitz
    with fitz.open(str(pdf)) as doc:
        return sum(len(page.get_text().strip()) for page in list(doc)[:30]) > 200
