"""How well a TMDB candidate answers a MAL entry - a ranker, never an identity.

The ids are still the only identities: the MAL id comes out of the downloader's
own cache and the TMDB id out of TMDB's own answer.  What is scored here is
*which of the candidates TMDB returned* is the likelier show for that entry, so
a chain whose sequel titles name no series (``"My Hero Academia Season 2"`` is a
season, not a show) still lands on the right series, and a weak field is refused
with the candidates that nearly won instead of a silent guess.

The comparison is fixed and reproducible: one normalisation (NFKD to ASCII,
casefold, everything that is not a letter or a digit becomes a space, and an
explicit season or part marker is dropped - ``"Season 2"``, ``"2nd Season"``,
``"Part 2"``), then a character-level ratio.  Scores combine the best title
ratio, the first-air-year distance and the episode count, and the floor is the
same 0.60 the plugin registry uses, so the number means one thing everywhere.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

#: The same floor ``MF_PLUGIN_MIN_CONFIDENCE`` applies to a plugin's claim.
MIN_SCORE = 0.60
WEIGHT_TITLE = 0.6
WEIGHT_YEAR = 0.2
WEIGHT_EPISODES = 0.2
#: A year either side is a release calendar, not a different show.
YEAR_SLACK = 1
#: How far past the slack a year still counts for something.
YEAR_REACH = 10

SEASON_MARKER = re.compile(
    r"\b(?:\d+(?:st|nd|rd|th)\s+season|season\s+\d+|part\s+\d+|cour\s+\d+)\b",
    re.IGNORECASE,
)


def normalise(text: str) -> str:
    """``"Haikyū!! 2nd Season"`` → ``"haikyu"``."""
    folded = unicodedata.normalize("NFKD", text)
    ascii_text = folded.encode("ascii", "ignore").decode("ascii").casefold()
    stripped = SEASON_MARKER.sub(" ", ascii_text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", stripped).split())


def title_score(left: str, right: str) -> float:
    """Character-level similarity of two titles, ``0`` to ``1``.

    The whole string is compared first, then the first two words of each, because
    a provider's title carries the arc's subtitle (``"Haikyuu!! To the Top"`` is
    the fourth season of ``"Haikyu!!"``) and the season marker is already gone.
    """
    first, second = normalise(left), normalise(right)
    if not first or not second:
        return 0.0
    whole = SequenceMatcher(None, first, second).ratio()
    head = SequenceMatcher(
        None, " ".join(first.split()[:2]), " ".join(second.split()[:2])
    ).ratio()
    return max(whole, head)


def year_score(left: int | None, right: int | None) -> float:
    """``1`` for the same year (or one either side), fading over ten years."""
    if left is None or right is None:
        return 0.5
    distance = abs(left - right)
    if distance <= YEAR_SLACK:
        return 1.0
    return max(0.0, 1.0 - (distance - YEAR_SLACK) / YEAR_REACH)


def episode_score(left: int | None, right: int | None) -> float:
    """``1`` when the show can hold that many episodes, ``0`` when it cannot.

    A release fills a part of its show, so its count is never expected to equal
    the show's total; what matters is that the structure has room for the window.
    """
    if left is None or right is None:
        return 0.5
    return 1.0 if right >= left else 0.0


@dataclass(frozen=True, slots=True)
class Match:
    """One candidate's score, and the phrase that earned it."""

    value: float
    title: float
    phrase: str
    year: float
    episodes: float

    @property
    def accepted(self) -> bool:
        return self.value >= MIN_SCORE


def compare(
    phrases: Sequence[str],
    name: str,
    *,
    year: int | None,
    episodes: int | None,
    show_year: int | None,
    show_episodes: int | None,
) -> Match:
    """The best phrase for one candidate, scored."""
    best = Match(0.0, 0.0, "", 0.0, 0.0)
    for phrase in phrases:
        ratio = title_score(phrase, name)
        candidate = Match(
            value=round(
                WEIGHT_TITLE * ratio
                + WEIGHT_YEAR * year_score(year, show_year)
                + WEIGHT_EPISODES * episode_score(episodes, show_episodes),
                4,
            ),
            title=round(ratio, 4),
            phrase=phrase,
            year=year_score(year, show_year),
            episodes=episode_score(episodes, show_episodes),
        )
        if candidate.value > best.value:
            best = candidate
    return best


__all__ = [
    "MIN_SCORE",
    "Match",
    "compare",
    "episode_score",
    "normalise",
    "title_score",
    "year_score",
]
