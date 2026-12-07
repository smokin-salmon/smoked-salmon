"""Match local files to a metadata source's tracklist by content.

Pairing them rank by rank (the Nth file in sorted order gets the Nth scraped track) breaks on promo folders,
which often arrive unnumbered: sorted order is then alphabetical and unrelated to the release order, so every
file receives another track's title, artists and ISRC.

The same pairing is made twice, at two layers that don't share state: in ``tagger.combine``, to merge scraped
fields onto the local track dicts, and in ``tagger.retagger``, to decide which file each track's tags are written
to. Both call in here so they can't disagree.
"""

import re

from unidecode import unidecode

from salmon.common.strings import title_key

# Seconds two tracks may differ by and still be taken for the same recording.
DURATION_TOLERANCE = 2

# How a track was paired when its ISRC or its title alone said which one it is, with no help from its duration
# or position.
BY_ISRC_OR_TITLE = frozenset({"isrc", "title", "partial title"})


def norm_title(title):
    """Normalise a title the way the merge in combine.py compares them."""
    return title_key(title) if title else ""


def _norm_titles(track, *keys):
    """The track's ``title`` and the titles under ``keys`` (each a sequence), as an exact-title pass compares them."""
    titles = [track.get("title"), *(title for key in keys for title in track.get(key) or ())]
    return frozenset(filter(None, map(norm_title, titles)))


def _remixed(track):
    """The track's titles with the remixers it credits, as an exact-title pass compares them."""
    return frozenset(filter(None, map(norm_title, track.get("remixed_titles") or ())))


def title_words(title):
    """The title's words, so a local title is found in a longer scraped one only as whole words."""
    return tuple(re.findall(r"[a-z0-9]+", unidecode(title).lower())) if title else ()


def contains_words(words, within):
    """Whether `words` appear, in order and next to each other, in `within`."""
    size = len(words)
    return size > 0 and any(within[start : start + size] == words for start in range(len(within) - size + 1))


def norm_isrc(isrc):
    return re.sub(r"[^A-Z0-9]", "", isrc.upper()) if isrc else ""


def pair_by_content(locals_, metas, *, numbered=False):
    """Work out which local track belongs to each scraped track.

    Both arguments are sequences of mappings with ``title``, ``isrc`` and ``duration`` keys; a missing or empty
    one is skipped as a signal. A track's ``titles``, when given, are other titles it is
    known by, which the exact-title pass takes beside its ``title``; its ``written_titles``, a second exact-title
    pass takes too, for the tracks still waiting. Its ``remixed_titles``, its title with the remixers it credits, a
    pass between the two takes in place of its own titles.

    Passes run in confidence order: ISRC, exact title, then a local title found as whole words in the scraped
    one ("Django" in "Django (Original Mix)", but not "Work" in "Homework"). A pass only pairs a scraped track and
    a local track when each is the other's only candidate left, so an ambiguous signal defers to a later pass
    rather than guessing. Duration is never a signal of its own (a source's durations may be another edition's):
    it only picks between tracks whose titles already fit, an Original Mix and an Extended Mix of one track.
    Whatever is still unpaired is paired by position, in order, which is what happened before.

    With ``numbered``, the local tracks are in the order of their own track numbers, which are kept unless an
    ISRC or an exact title says otherwise: a title that only fits does not move a track.

    Returns ``(pairing, reasons)``, both of length ``len(metas)``. ``pairing[i]`` is the index into ``locals_``
    of the track belonging to ``metas[i]``, or ``None`` when no local track is left for it; ``reasons[i]`` is
    how it was paired ("isrc", "title", "partial title", either title one followed by " and duration", or
    "position").
    """
    pairing: list[int | None] = [None] * len(metas)
    reasons: list[str | None] = [None] * len(metas)
    unclaimed = list(range(len(locals_)))

    def claim(mi, li, why):
        pairing[mi] = li
        reasons[mi] = why
        unclaimed.remove(li)

    def pending():
        return [mi for mi in range(len(metas)) if pairing[mi] is None]

    def same_length(li, mi):
        local, meta = locals_[li].get("duration"), metas[mi].get("duration")
        return bool(local) and bool(meta) and abs(local - meta) <= DURATION_TOLERANCE

    def run_pass(why, want_of, matches, *, duration_breaks_ties):
        wants = {mi: want for mi in pending() if (want := want_of(metas[mi]))}
        for mi, want in wants.items():
            reason = why
            hits = [li for li in unclaimed if matches(locals_[li], want)]
            if len(hits) > 1 and duration_breaks_ties:
                hits, reason = [li for li in hits if same_length(li, mi)], f"{why} and duration"
            if len(hits) != 1:
                continue
            # The local track must not fit another scraped track still waiting in this pass either: a file
            # titled "Django" is not claimed by "Django (Original Mix)" while "Django (Dub)" also wants it.
            rivals = [mj for mj, other in wants.items() if pairing[mj] is None and matches(locals_[hits[0]], other)]
            if len(rivals) > 1 and duration_breaks_ties:
                rivals, reason = [mj for mj in rivals if same_length(hits[0], mj)], f"{why} and duration"
            if rivals == [mi]:
                claim(mi, hits[0], reason)

    # ISRC is the only authoritative key, so it goes first.
    run_pass(
        "isrc",
        lambda m: norm_isrc(m.get("isrc")),
        lambda t, want: norm_isrc(t.get("isrc")) == want,
        duration_breaks_ties=False,
    )

    run_pass(
        "title",
        lambda m: _norm_titles(m, "titles"),
        lambda t, want: not _norm_titles(t, "titles").isdisjoint(want),
        duration_breaks_ties=True,
    )
    # Then a track crediting remixers by its title with them in place of its own, for a store that gives the remix in a
    # credit and not in the title (Discogs' "Song", remixed by Zed): "Song (Zed Remix)" is that remix, and "Song" the
    # original beside it, which both wanted above.
    run_pass(
        "title",
        lambda m: _remixed(m) or _norm_titles(m, "titles"),
        lambda t, want: not (_remixed(t) or _norm_titles(t, "titles", "written_titles")).isdisjoint(want),
        duration_breaks_ties=True,
    )
    # Then by its titles as written too, for those still waiting ("Song" for "Song", "Remastered"), after the titles
    # it is known by, so "Intro (feat. Bob)" has paired before it could also want an "Intro".
    run_pass(
        "title",
        lambda m: _norm_titles(m, "titles", "written_titles"),
        lambda t, want: not _norm_titles(t, "titles", "written_titles").isdisjoint(want),
        duration_breaks_ties=True,
    )

    if not numbered:
        run_pass(
            "partial title",
            lambda m: title_words(m.get("title")),
            lambda t, want: contains_words(title_words(t.get("title")), want),
            duration_breaks_ties=True,
        )

    if numbered:
        # A numbered file nothing claimed keeps its own place, so one file moved by its ISRC or title doesn't
        # shift every file after it: only the files it displaced take the tracks left over.
        for mi in pending():
            if mi in unclaimed:
                claim(mi, mi, "position")
    for mi in pending():
        if not unclaimed:
            break
        claim(mi, unclaimed[0], "position")

    return pairing, reasons
