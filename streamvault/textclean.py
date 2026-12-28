"""Remove emoji from text shown in the dashboard (Activity log, events)."""
from __future__ import annotations

import re

# Emoji and pictograph blocks, plus the variation selector / joiner that build emoji sequences.
# Plain arrows (-> <-) are left alone: they're used in text like "Settings -> YouTube sign-in".
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\u25A0-\u25FF\u2700-\u27BF\uFE0F\u200D]"
)


def strip_emoji(text: str) -> str:
    if not text:
        return text
    return re.sub(r"  +", " ", _EMOJI.sub("", str(text))).strip()
