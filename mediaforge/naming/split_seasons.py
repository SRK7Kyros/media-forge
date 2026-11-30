"""One show published by the provider as numbered sibling folders.

AnimeUnity has no seasons inside an entry: every entry is one flat, absolute
broadcast run. A multi-season anime is therefore several entries, and the site
names the later ones after the first with a plain integer - ``My Hero Academia``
(2016), ``My Hero Academia 2`` (2017), ``My Hero Academia 3`` (2018). The tree
mirrors that shape, one folder per entry, and each entry numbers its episodes
from 1 again.

The metadata provider does not: it has one show with N seasons, so here a
numbered folder is season *n* of the sibling it names, never a show of its own.

The rule is deliberately conservative, because a misread is a wrong season in
the library rather than a missing link:

* the anchor folder must exist as a sibling, and its name must be unambiguous
  once the year is stripped (``The Flash (2014)`` and ``The Flash (2023)`` mean
  ``The Flash 2`` names nothing in particular);
* the suffix must be a plain integer from 2 to 30 - the catalogue's own season
  numbers, not a title that happens to end in digits (``Mob Psycho 100``);
* the family must publish a ``2``: a lone ``Macross 7`` or ``Black Jack 21`` is a
  different series in the franchise, and a season 3 whose ``2`` was named
  differently stays flat rather than guessing;
* the numbered folder must hold at least two videos: a one-video ``Gintama 2``
  is a film, not a season;
* a season may not premiere before the anchor it claims to follow;
* two folders may not claim the same season number.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from mediaforge.naming import parse

#: ``"My Hero Academia 2"`` -> stem ``"My Hero Academia"``, number ``2``.
SEASON_TAIL = re.compile(r"^(?P<stem>.+?)\s+(?P<number>[1-9]\d?)$")

MAX_SEASON = 30


@dataclass(frozen=True, slots=True)
class SeasonRef:
    """The folder that holds season 1 of this family, and which season this is."""

    anchor: str
    season: int


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


def resolve(folders: Iterable[tuple[str, int]]) -> dict[str, SeasonRef]:
    """``[("My Hero Academia (2016)", 13), ("My Hero Academia 2 (2017)", 25)]``
    -> ``{"My Hero Academia (2016)": SeasonRef(..., 1),
           "My Hero Academia 2 (2017)": SeasonRef("My Hero Academia (2016)", 2)}``.

    ``folders`` pairs every title folder with its video count. A folder that
    cannot be attributed to a family is absent from the result, which is what
    leaves it on the flat single-season layout.
    """
    counts = {name: videos for name, videos in folders}
    titles = {name: parse.split_year(name) for name in counts}

    by_base: dict[str, list[str]] = {}
    for name, title in titles.items():
        by_base.setdefault(_key(title.base), []).append(name)

    claims: dict[str, list[tuple[int, str]]] = {}
    member_of: dict[str, str] = {}
    for name, title in titles.items():
        if counts[name] < 2:
            continue
        match = SEASON_TAIL.match(title.base)
        if match is None:
            continue
        season = int(match.group("number"))
        if not 2 <= season <= MAX_SEASON:
            continue
        candidates = by_base.get(_key(match.group("stem")), [])
        if len(candidates) != 1:
            continue
        anchor = candidates[0]
        if anchor == name or counts[anchor] < 1:
            continue
        anchor_title = titles[anchor]
        if (
            anchor_title.year is not None
            and title.year is not None
            and title.year < anchor_title.year
        ):
            continue
        member_of[name] = anchor
        claims.setdefault(anchor, []).append((season, name))

    refs: dict[str, SeasonRef] = {}
    for anchor, members in claims.items():
        if anchor in member_of:
            continue  # a numbered folder is never itself an anchor
        if not any(season == 2 for season, _ in members):
            continue  # a lone "Macross 7" is a series, not a season
        duplicated = {season for season, _ in members}
        duplicated = {n for n in duplicated if sum(1 for s, _ in members if s == n) > 1}
        accepted = [(season, name) for season, name in members if season not in duplicated]
        if not accepted:
            continue
        refs[anchor] = SeasonRef(anchor=anchor, season=1)
        for season, name in accepted:
            refs[name] = SeasonRef(anchor=anchor, season=season)
    return refs
