"""Interactive database algorithm lessons (the workspace's Learn place).

Self-contained HTML files that animate database algorithms with correct
MySQL 8.4 and MariaDB 11.x cost models. Every lesson is a single HTML
page with in-page sliders; no CLI parameters, no re-running.

Public surface::

    from myflames.teach import render_lesson, LESSONS

    html = render_lesson("btree")
    # → complete HTML document string
"""
from __future__ import annotations

from typing import Dict

from . import _html

from .cache_family import LESSONS as CACHE_FAMILY_LESSONS
from .index_family import LESSONS as INDEX_FAMILY_LESSONS
from .join_family import LESSONS as JOIN_FAMILY_LESSONS
from .planner_family import LESSONS as PLANNER_FAMILY_LESSONS
from .scan_family import LESSONS as SCAN_FAMILY_LESSONS

Lesson = Dict[str, object]

LESSON_FAMILIES: Dict[str, Dict[str, Lesson]] = {
    "join_family": JOIN_FAMILY_LESSONS,
    "index_family": INDEX_FAMILY_LESSONS,
    "scan_family": SCAN_FAMILY_LESSONS,
    "cache_family": CACHE_FAMILY_LESSONS,
    "planner_family": PLANNER_FAMILY_LESSONS,
}

# Map family keys to the output subdirectory name of a rendered catalog tree.
FAMILY_DIRS = {
    "join_family": "join",
    "index_family": "index",
    "scan_family": "scan",
    "cache_family": "cache",
    "planner_family": "planner",
}

LESSONS: Dict[str, Lesson] = {}
for _family in (
    "join_family", "index_family", "scan_family", "cache_family", "planner_family",
):
    for _name, _lesson in LESSON_FAMILIES[_family].items():
        _lesson["family"] = _family
    LESSONS.update(LESSON_FAMILIES[_family])


# Slice 4 / T1: curriculum order. A first-time reader following this
# sequence will encounter each concept in the order the earlier lessons
# build up — full_scan first (why indexes exist), then B-tree lookup
# (what an index is), then the join family (how lookups compose into
# plans), then scan-avoidance (covering / skip / range), then cache
# layer. Junior-developer-first per the teaching skill.
#
# Only lesson keys that actually exist under myflames/teach/*_family/
# are in the list; renderers filter against LESSONS so a missing key
# degrades to "curriculum skips this step" rather than 404.
CURRICULUM = [
    "full_scan",       # scan_family
    "btree",           # index_family — flagship
    "unique_lookup",   # index_family
    "non_unique_lookup",
    "icp",
    "covering_index",  # scan_family: when index avoids the clustered lookup
    "nested_loop",     # join_family
    "hash",
    "bnl",
    "bka_join",
    "semijoin_firstmatch",  # join_family — semijoin cluster flagship
    "semijoin_weedout",
    "derived_table",   # scan_family → materialization
    "join_order",      # planner_family: how the planner *chose* the order above
    "lru",             # cache_family
    "buffer_pool_warmup",  # cache_family: why cold queries hurt
]


def curriculum_neighbors(lesson_key):
    """Return ``(prev_key, next_key)`` for T1's Prev/Next footer.

    Skips curriculum entries whose lessons don't exist yet. Returns
    ``(None, None)`` for unknown lessons so callers can choose not to
    render a nav bar for out-of-curriculum lessons.
    """
    if lesson_key not in LESSONS:
        return (None, None)
    track = [k for k in CURRICULUM if k in LESSONS]
    if lesson_key not in track:
        return (None, None)
    i = track.index(lesson_key)
    prev_key = track[i - 1] if i > 0 else None
    next_key = track[i + 1] if i + 1 < len(track) else None
    return (prev_key, next_key)


def render_lesson(name: str) -> str:
    """Render lesson *name* to a complete HTML document string."""
    if name not in LESSONS:
        raise KeyError(
            f"unknown lesson {name!r}; available: {', '.join(sorted(LESSONS))}"
        )
    render_fn = LESSONS[name]["render"]
    assert callable(render_fn)
    return render_fn()


_FAMILY_LABELS = {
    "join_family": "Join family",
    "index_family": "Index access family",
    "scan_family": "Scan, sort and temp family",
    "cache_family": "Cache and memory family",
    "planner_family": "Planner and optimizer family",
}
