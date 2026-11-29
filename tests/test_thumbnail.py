"""The thumbnail title must fit the canvas: whole, in three lines at most, never run off the edge."""
import pytest
from PIL import Image, ImageDraw

from pipeline import step06_thumbnail as t

TITLES = [
    "Сентябрьский сдвиг в стейблкоинах и токенизированных активах",    # 13 Nov bug: "активах" was dropped, line 1 ran off the edge
    "Электрический сдвиг: R2 против короля рынка",
    "Short English title",
    "Метод оптимизации траекторий беспилотных летательных аппаратов с использованием больших языковых моделей",
    "Pneumonoultramicroscopicsilicovolcanoconiosis and other extraordinarily long words in a headline",
    "Ёж",
]


@pytest.fixture(scope="module")
def draw_and_font():
    fonts = t._load_fonts()
    return ImageDraw.Draw(Image.new("RGB", (t.TW, t.TH))), fonts["title_path"]


@pytest.mark.parametrize("title", TITLES)
def test_every_title_line_fits_and_there_are_at_most_three(draw_and_font, title):
    draw, path = draw_and_font
    fnt, lines = t.fit_title(draw, title, path)
    assert 1 <= len(lines) <= t.TITLE_MAX_LINES
    assert all(draw.textbbox((0, 0), l, font=fnt)[2] <= t.TITLE_MAX_W for l in lines)


def test_a_title_that_fits_keeps_every_word(draw_and_font):
    draw, path = draw_and_font
    title = TITLES[0]
    fnt, lines = t.fit_title(draw, title, path)
    assert " ".join(lines) == title and "активах" in lines[-1]           # nothing dropped any more


def test_a_hopelessly_long_title_is_cut_at_a_word_with_an_ellipsis(draw_and_font):
    draw, path = draw_and_font
    title = " ".join(["слово"] * 60)
    fnt, lines = t.fit_title(draw, title, path)
    assert len(lines) == t.TITLE_MAX_LINES and lines[-1].endswith("…")
    assert all(draw.textbbox((0, 0), l, font=fnt)[2] <= t.TITLE_MAX_W for l in lines)
    assert not lines[-1].replace("…", "").rstrip().endswith(("сл", "сло", "слов"))   # cut at a word boundary


def test_short_titles_keep_the_big_font(draw_and_font):
    draw, path = draw_and_font
    fnt, lines = t.fit_title(draw, "Ёж", path)
    assert lines == ["Ёж"] and getattr(fnt, "size", t.TITLE_SIZES[0]) == t.TITLE_SIZES[0]


@pytest.mark.parametrize("title", TITLES[:4])
def test_the_rendered_thumbnail_keeps_the_title_inside_the_canvas(title):
    img = t._render_thumbnail(title, ["Рыночная капитализация стейблкоинов выросла на 14% за месяц и обновила максимум за всю историю наблюдений"], None)
    assert img.size == (t.TW, t.TH)
    # the right 40 px of the canvas hold only the gradient: no white title pixels there
    strip = img.crop((t.TW - 40, 100, t.TW, t.TH - 30)).convert("L")
    assert max(strip.getdata()) < 120
