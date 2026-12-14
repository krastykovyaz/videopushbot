"""Which videos are published as a short vertical story (<= 45 s) instead of a full episode.
Kept free of heavy imports: bot.py asks this for every job it queues."""
import os

STORIES_ENABLED = os.getenv("STORIES_ENABLED", "1") != "0"
STORY_LANG = "en"
STORY_CATEGORIES = {c.strip() for c in os.getenv("STORY_CATEGORIES_EN", "The Economist").split(",") if c.strip()}
STORY_MAX_SECONDS = float(os.getenv("STORY_MAX_SECONDS", "45"))


def is_story(lang: str, category: str | None) -> bool:
    """True when this language/category is published as a story instead of a full episode."""
    return STORIES_ENABLED and lang == STORY_LANG and category in STORY_CATEGORIES
