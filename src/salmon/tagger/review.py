import os
import re
from collections import defaultdict
from collections.abc import Sequence
from typing import cast

import asyncclick as click

from salmon import cfg, interaction
from salmon.common import normalize_accents
from salmon.constants import RELEASE_TYPES
from salmon.errors import InvalidMetadataError, PickOtherResults
from salmon.tagger.metadata import _print_metadata
from salmon.tagger.sources.base import artists_from_tracks, standardize_genres
from salmon.tagger.tags import is_classical_genre

_DEFERRED_PRE_AI_METADATA_ERRORS = {
    "Invalid release type.",
    "You must specify at least one genre.",
    "Label must be over 2 and under 80 characters.",
    "Records DK is not a label. It's a platform for releasing albums. Please change the label (e.g Self Released)",
    "Catno must be over 2 and under 80 characters.",
}


# The answers to "Are there any metadata fields you would like to edit?", for salmon web.
_FIELDS_TO_EDIT = interaction.Options(
    (
        interaction.Option("a", "Artists"),
        interaction.Option("l", "Artist aliases"),
        interaction.Option("t", "Title"),
        interaction.Option("g", "Genres"),
        interaction.Option("r", "Release type"),
        interaction.Option("y", "Years"),
        interaction.Option("e", "Edition info"),
        interaction.Option("c", "Comment"),
        interaction.Option("k", "Tracks"),
        interaction.Option("u", "URLs"),
        interaction.Option("n", "Nothing"),
    )
)
# The answer to it that goes back to the metadata results, when the review offers that.
_BACK_TO_RESULTS = interaction.Option("b", "Back to the metadata results", action=True)


async def review_metadata(
    metadata,
    validator,
    enforce_required_fields: bool = True,
    rls_type_hint: str | None = None,
    picked: dict | None = None,
):
    """
    Validate that the metadata is per the user's wishes and then offer the user
    the ability to edit it.

    rls_type_hint (suggest_release_type) is the default answer when the release type has to be asked.
    picked, the metadata as the metadata results gave it, adds [b]ack to the metadata results, which raises
    PickOtherResults, asking first when the metadata has changed since.
    """
    offer_other_results = picked is not None
    fields_to_edit = _FIELDS_TO_EDIT
    if offer_other_results:
        fields_to_edit = interaction.Options((*_FIELDS_TO_EDIT.items, _BACK_TO_RESULTS))
    if enforce_required_fields:
        await _check_for_empty_release_type(metadata, rls_type_hint)
        await _check_for_empty_genre_list(metadata)

    break_ = False
    edit_functions = {
        "a": _edit_artists,
        "l": _alias_artists,
        "t": _edit_title,
        "g": _edit_genres,
        "r": _edit_release_type,
        "y": _edit_years,
        "e": _edit_edition_info,
        "c": _edit_comment,
        "k": _edit_tracks,
        "u": _edit_urls,
    }
    while True:
        _print_metadata(metadata)
        r = await interaction.prompt(
            click.style(
                "\nAre there any metadata fields you would like to edit? [a]rtists, "
                "artist a[L]iases (rename or split an artist on every track), [t]itle, [g]enres, "
                "[r]elease type, [y]ears, [e]dition info, [c]omment, trac[k]s, [u]rls, [n]othing"
                + (", [b]ack to the metadata results" if offer_other_results else ""),
                fg="magenta",
            ),
            options=fields_to_edit,
        )
        r_let = (r or "n")[0].lower()
        try:
            await edit_functions[r_let](metadata)
        except KeyError:
            if r_let == "n":
                break_ = True
            elif r_let == "b" and offer_other_results:
                if metadata == picked or await interaction.confirm(
                    click.style("Going back drops the changes made since the pick. Go back?", fg="magenta"),
                    default=False,
                ):
                    raise PickOtherResults from None
                continue
            else:
                hint = " The artist aliases key is the letter L." if r_let == "1" else ""
                click.secho(f"{r_let} is not a valid editing option.{hint}", fg="red")
                continue
        try:
            validator(metadata)
        except InvalidMetadataError as e:
            if not enforce_required_fields and str(e) in _DEFERRED_PRE_AI_METADATA_ERRORS:
                if break_:
                    break
                continue
            await interaction.confirm(
                click.style(str(e) + " Revisit metadata step?", fg="magenta"),
                default=True,
                abort=True,
            )
            continue
        if break_:
            break

    _warn_classical_genre(metadata)
    return metadata


async def _check_for_empty_release_type(metadata, hint: str | None = None):
    if not metadata["rls_type"]:
        await _edit_release_type(metadata, default=hint)


async def _check_for_empty_genre_list(metadata):
    if not metadata["genres"]:
        # Use secho instead of prompt since we just want to display a message
        click.secho(
            "\nNo genres were found for this release, but one must be added. Opening the genre editor.",
            fg="magenta",
        )
        await _edit_genres(metadata)


def _warn_classical_genre(metadata: dict) -> None:
    """Display a warning when a classical genre is detected.

    Classical music has stricter tagging standards on Gazelle trackers that
    salmon cannot currently enforce automatically. This function alerts the
    user so they can verify compliance manually before uploading.

    Args:
        metadata: The release metadata dictionary.
    """
    detected = {g for g in metadata["genres"] if is_classical_genre(g)}
    if not detected:
        return

    click.secho(
        "\n==================== CLASSICAL MUSIC WARNING ====================",
        fg="yellow",
        bold=True,
    )
    click.secho(
        f"""\
Detected classical genre(s): {", ".join(sorted(detected))}

Salmon is NOT currently suited for uploading classical music.
Classical releases have strict tagging requirements (composer tags,
per-work artist/composer fields, specific title formatting, etc.)
that salmon cannot handle automatically.

It is STRONGLY RECOMMENDED to upload classical music manually
through the tracker's upload form to ensure full compliance.

If you choose to continue, please verify the following manually:

[Composer]  Must be in the COMPOSER tag (not Artist), full name
            required (e.g. "Johann Sebastian Bach", not "Bach").
            Set per-work on multi-composer albums.

[Artist]    Must list performers only, in order:
            Soloist(s), Orchestra/Ensemble, Conductor.
            Set per-work on multi-work albums.

[Title]     Format: <Work Name> - <Movement No.>. <Tempo/Name>
            e.g. "Symphony No. 5 in C minor, Op. 67 - I. Allegro con brio"
            Do NOT include the composer name in the title.

[Date]      Must be the release date, NOT the composition date.

[Album]     Should match the label/spine title where possible.

[Upload]    Use the Composer field for composer(s), Conductor for
            conductor(s), Main Artist for performer(s) on the form.

For full rules, see the tracker's Classical Tagging Guide.""",
        fg="yellow",
    )
    click.secho(
        "=================================================================\n",
        fg="yellow",
        bold=True,
    )


async def _edit_artists(metadata):
    click.secho(
        "One artist per line as: Name (role). This changes the release's artists, and carries to the tracks a role "
        "changed for another, a role deleted from an artist still listed, and a new order; to rename or split an "
        "artist on every track, use artist a[L]iases instead.",
        fg="cyan",
    )
    artist_text = "\n".join(f"{a} ({i})" for a, i in metadata["artists"])
    while True:
        artist_text = await interaction.edit(artist_text, editor=cfg.upload.default_editor)
        if not artist_text:
            return
        try:
            artists_li = [t.strip() for t in artist_text.split("\n") if t.strip()]
            tuples_artists_list = []
            for artist_line in artists_li:
                name, role = artist_line.rsplit(" ", 1)
                role_match = re.search(r"\((.+)\)", role)
                if not role_match:
                    raise ValueError(f"Invalid role format: {role}")
                role = role_match[1].lower()
                # Stripped, as "Dree Low " would match no track credit and read as Dree Low gone from the list.
                tuples_artists_list.append((name.strip(), role))
        except ValueError as e:  # All the parsing above raises; the tracks are changed only after it.
            await interaction.confirm(
                click.style(f"The artists text is invalid ({e}), retry?", fg="red"),
                default=True,
                abort=True,
            )
            continue
        # The lines as typed, a line given twice included: _role_changes pairs each name's lines one to one.
        for line in _carry_artist_edit(metadata["artists"], tuples_artists_list, metadata["tracks"]):
            click.secho(line, fg="yellow")
        metadata["artists"] = list(dict.fromkeys(tuples_artists_list))
        return


def _carry_artist_edit(old, new, tracks):
    """Carry an [a]rtists edit of the release's credits, from `old` to `new`, to every track's credits (#854).

    Roles change as `_role_changes` says. When the edit lists the main artists it kept in a new order, each track's
    main credits take that order (#868), in the places its main credits hold, with names the list no longer holds as
    main after them; other roles stay where they are. An edit that only changes roles, or only moves other roles,
    leaves each track's order alone, as a track may rightly be led by another of its artists.

    A track keeps one credit per `_slot`: when a change gives a track a credit it already holds, it is kept once, and
    where main and guest meet, as main, in the earlier of their places (a guest kept here would win at the next trac[k]s
    save, as filter_artists keeps a name's first ARTIST credit).

    Returns what this edit did to the tracks or left on them, naming each artist as the tracks spell it: a credit
    removed (#854 rule 3), and the credits of a name no longer listed (rule 4) or whose roles changed in a way
    `_role_changes` can't carry (rule 5).
    """
    changes, unclear = _role_changes(old, new)
    rank: dict[str, int] = {}
    for name, _ in new:
        rank.setdefault(_artist_key(name), len(rank))
    main_rank: dict[str, int] = {}
    for name, role in new:
        if role == "main":
            main_rank.setdefault(_artist_key(name), len(main_rank))
    kept = [key for key in dict.fromkeys(_artist_key(name) for name, role in old if role == "main") if key in main_rank]
    reordered = kept != [key for key in main_rank if key in kept]
    removed: dict[tuple[str, str], list[tuple[str, str]]] = {}
    left: dict[str, list[tuple[str, str]]] = {}
    spelled: dict[str, str] = {}
    for dnum, disc in tracks.items():
        for tnum, track in disc.items():
            credits: dict[tuple[str, str], tuple[str, str]] = {}
            for name, role in track["artists"]:
                key = _artist_key(name)
                spelled.setdefault(key, name)
                to = changes.get((key, role), role)
                if to is None:
                    removed.setdefault((key, role), []).append((dnum, tnum))
                    continue
                if key in unclear or key not in rank:
                    left.setdefault(key, []).append((dnum, tnum))
                slot = _slot(key, to)
                if slot not in credits or (to, credits[slot][1]) == ("main", "guest"):
                    credits[slot] = (name, to)
            artists = list(credits.values())
            if reordered:
                main_positions = [i for i, (_, role) in enumerate(artists) if role == "main"]
                main_credits = [credit for credit in artists if credit[1] == "main"]
                main_credits.sort(key=lambda credit: main_rank.get(_artist_key(credit[0]), len(main_rank)))
                for position, credit in zip(main_positions, main_credits, strict=True):
                    artists[position] = credit
            track["artists"] = artists

    lines = [f"Removed {spelled[key]} ({role}) from {_track_list(on)}." for (key, role), on in removed.items()]
    for key in dict.fromkeys(_artist_key(name) for name, _ in old):
        if key not in left:
            continue
        on = _track_list(list(dict.fromkeys(left[key])))
        if key in unclear:
            lines.append(
                f"{spelled[key]}: more than one of its roles changed, so its credits on {on} are left as they were: "
                "set them in trac[k]s."
            )
        else:
            lines.append(
                f"{spelled[key]} is no longer in the release's artists, but is still credited on {on}: remove it from "
                "a track in trac[k]s, or put it back here and rename it everywhere with artist a[L]iases."
            )
    return lines


def _role_changes(old, new):
    """What an [a]rtists edit from `old` to `new` does to each (name key, role) credit on the tracks: the new role,
    or None to remove the credit; a credit not in the dict keeps its role. Also the keys of the names whose change
    can't be carried, which keep their credits.

    #854's rules, decided for each name on its own, as other names' lines may move or go:
    - Its lines only moved: nothing changes.
    - Same number of lines: its old and new lines are paired in order. One line changed: its credits in the old role
      take the new one (rule 2), even a role it already has on another line. Two or more changed: can't be carried
      (rule 5). Pairing, not the roles it has before and after, as roles alone read guest-to-main plus remixer-to-guest
      as remixer to main, and a remixer line changed to main as the remixer credit deleted.
    - Another number of lines: a role it lost and none gained, the credits in each role it no longer has are removed
      (rule 3); a role lost and another gained can't be carried (rule 5), as which credit took it can't be told; a
      role only added is on no track yet, so nothing changes.
    - Gone from the list: its credits stay (rule 4), as a track can't tell a typo fixed from an artist removed.
    """
    old_lines: dict[str, list[str]] = {}
    new_lines: dict[str, list[str]] = {}
    for name, role in old:
        old_lines.setdefault(_artist_key(name), []).append(role)
    for name, role in new:
        new_lines.setdefault(_artist_key(name), []).append(role)

    changes: dict[tuple[str, str], str | None] = {}
    unclear: set[str] = set()
    for key, was in old_lines.items():
        now = new_lines.get(key)
        if now is None or sorted(was) == sorted(now):  # Gone, or its lines only moved.
            continue
        if len(was) == len(now):
            changed = [(before, after) for before, after in zip(was, now, strict=True) if before != after]
            if len(changed) == 1:
                changes[(key, changed[0][0])] = changed[0][1]
            elif changed:
                unclear.add(key)
        else:
            lost, gained = set(was) - set(now), set(now) - set(was)
            if lost and gained:
                unclear.add(key)
            else:
                changes.update(((key, role), None) for role in lost)
    return changes, unclear


def _slot(key: str, role: str) -> tuple[str, str]:
    """A track holds one credit per slot: main and guest are one, the ARTIST credit, as filter_artists keeps them."""
    return (key, "" if role in {"main", "guest"} else role)


def _track_list(on: list[tuple[str, str]]) -> str:
    """(disc, track) pairs as the trac[k]s editor names them, one disc at a time: "Disc 1 Tracks 2, 4"."""
    discs: dict[str, list[str]] = {}
    for dnum, tnum in on:
        discs.setdefault(dnum, []).append(tnum)
    return "; ".join(
        f"Disc {dnum} Track{'s' if len(tnums) > 1 else ''} {', '.join(tnums)}" for dnum, tnums in discs.items()
    )


def _artist_key(name: str) -> str:
    """An artist's name as artists_from_tracks matches it (artist_spellings), in any case and with any
    accents: trac[k]s respells a name by this key, so a match by any other key would miss or merge names."""
    return cast("str", normalize_accents(name.lower()))  # One string in, one out.


async def _alias_artists(metadata):
    existing_artists = {a for a, _ in metadata["artists"]}
    marker = "Enter aliases below this line:"
    while True:
        artist_aliases = defaultdict(list)
        artists_to_delete = []
        artist_list_str = (
            "\n".join({a for a, _ in metadata["artists"]})
            + "\n\nOne alias per line as: existing name --> new name. Two lines with the same existing name split it"
            + " into two artists; nothing after --> removes the artist.\n"
            + f"{marker}\n\n"
        )
        artist_list = await interaction.edit(artist_list_str, editor=cfg.upload.default_editor)
        try:
            if artist_list is None:
                return
            artist_text = artist_list.split(marker)[1].strip()
            for line in artist_text.split("\n"):
                if line:
                    existing, new = [a.strip() for a in line.split("-->", 1)]
                    if existing not in existing_artists:
                        raise ValueError  # Too lazy to create new exception.
                    if new:
                        artist_aliases[existing.lower()].append(new)
                    else:
                        artists_to_delete.append(existing.lower())
            break
        except (IndexError, ValueError):
            await interaction.confirm(
                click.style("Invalid artist list. Retry?", fg="red"),
                default=True,
                abort=True,
            )
        except AttributeError:
            return

    def apply_aliases(credits):
        updated = []
        for artist, importa in credits:
            key = artist.lower()
            if key in artist_aliases:
                updated.extend((artist_name, importa) for artist_name in artist_aliases[key] if artist_name)
            elif key not in artists_to_delete:
                updated.append((artist, importa))
        return updated

    metadata["artists"] = apply_aliases(metadata["artists"])
    for disc in metadata["tracks"].values():
        for track in disc.values():
            track["artists"] = apply_aliases(track["artists"])


# Where the track count stops meaning a single, then an EP. Past 30 minutes, any release is an album.
_SINGLE_MAX_TRACKS = 3
_EP_MAX_TRACKS = 6
_ALBUM_MIN_SECONDS = 30 * 60
# A single's track past this length makes it an EP.
_SINGLE_TRACK_MAX_SECONDS = 10 * 60
_TITLE_SAYS_EP = re.compile(r"\bE\.?P\b\.?", re.IGNORECASE)
_TITLE_SAYS_SINGLE = re.compile(r"\bsingle\b", re.IGNORECASE)
# A release type by its name in any case: what the prompt takes, and a library folder names.
_RELEASE_TYPE_BY_NAME = {name.lower(): name for name in RELEASE_TYPES}


def suggest_release_type(title: str | None, durations: Sequence[float], album_folder: str | None = None) -> str | None:
    """The release type prompt's default: the album's type folder or the files' type, unless the title names another.

    Args:
        title: The release title from the tags.
        durations: Each audio file's length in seconds; unknown lengths are 0.
        album_folder: The album folder the user gave (not a copy staged elsewhere), or None.
    """
    rls_type = _release_type_of_folder(album_folder) or _release_type_of_files(durations)
    title = title or ""
    if _TITLE_SAYS_EP.search(title) and rls_type != "EP":
        return None
    if _TITLE_SAYS_SINGLE.search(title) and rls_type != "Single":
        return None
    return rls_type


def _release_type_of_folder(album_folder: str | None) -> str | None:
    """The release type an Artist/Type/Album library names in the album folder's parent, in any case."""
    if not album_folder:
        return None
    parent = os.path.basename(os.path.dirname(os.path.abspath(album_folder)))
    rls_type = _RELEASE_TYPE_BY_NAME.get(parent.lower())
    # "Unknown" is a placeholder, not a type anyone chose.
    return None if rls_type == "Unknown" else rls_type


def _release_type_of_files(durations: Sequence[float]) -> str | None:
    """The release type the files' track count and length imply, by the thresholds above."""
    if not durations:
        return None
    if sum(durations) >= _ALBUM_MIN_SECONDS or len(durations) > _EP_MAX_TRACKS:
        return "Album"
    if len(durations) > _SINGLE_MAX_TRACKS or max(durations) > _SINGLE_TRACK_MAX_SECONDS:
        return "EP"
    return "Single"


async def _edit_release_type(metadata, default: str | None = None):
    _print_release_types()
    while True:
        rtype = (
            (
                await interaction.prompt(
                    click.style("\nWhich release type corresponds to this release? (case insensitive)", fg="magenta"),
                    type=click.STRING,
                    default=default,
                )
            )
            .strip()
            .lower()
        )
        if rtype in _RELEASE_TYPE_BY_NAME:
            metadata["rls_type"] = _RELEASE_TYPE_BY_NAME[rtype]
            return
        click.secho(f"{rtype} is not a valid release type.", fg="red")


def _print_release_types():
    types = RELEASE_TYPES.keys()
    longest = max(len(r) for i, r in enumerate(types) if i % 2 == 0)
    click.secho("\nRelease Types:", fg="yellow", bold=True)
    for i, rtype in enumerate(types):
        click.echo(f"  {rtype.ljust(longest)}", nl=False)
        if i % 2 == 1:
            click.echo()
    click.echo()


async def _edit_title(metadata):
    title = await interaction.edit(metadata["title"], editor=cfg.upload.default_editor)
    if title:
        metadata["title"] = title.strip()


_YEAR_KEYS = ("year", "group_year")
# How the questions name each year.
_YEAR_NAMES = {"year": "the edition", "group_year": "the original release (the group)"}
# The metadata key listing the years the user chose to leave empty: the release prints none.
CHOSEN_UNKNOWN_YEARS = "chosen_unknown_years"


def unchosen_unknown_years(metadata) -> list[str]:
    """The empty years of the metadata that the user has not said the release leaves out.

    An empty year can also be one no metadata source found, such as a store's date its scraper could not read.
    """
    chosen = metadata.get(CHOSEN_UNKNOWN_YEARS) or ()
    return [key for key in _YEAR_KEYS if key in metadata and not metadata[key] and key not in chosen]


async def confirm_unknown_years(metadata, validator) -> bool:
    """Make sure every empty year is one the user chose, before it goes up as unknown.

    The user chose it by leaving both years empty in the years editor, or by answering yes here. A no opens the editor,
    again until the validator takes what was typed.

    Returns:
        False to stop: -yyy (upload.yes_all) cannot ask.
    """
    while missing := unchosen_unknown_years(metadata):
        names = " or ".join(_YEAR_NAMES[key] for key in missing)
        if await interaction.assume_defaults():
            click.secho(
                f"\nNo year was found for {names}. Not uploading it as one that prints no year with -yyy "
                "(upload.yes_all): run without -yyy to enter the year or confirm there is none.",
                fg="red",
                bold=True,
            )
            return False
        if await interaction.confirm(
            click.style(f"\nNo year for {names}: does the release print none?", fg="magenta"),
            default=False,
            labels=("It prints none", "Enter the year"),
        ):
            metadata[CHOSEN_UNKNOWN_YEARS] = [*(metadata.get(CHOSEN_UNKNOWN_YEARS) or ()), *missing]
            return True
        await edit_until_valid(metadata, validator, _edit_years)
    return True


async def edit_until_valid(metadata, validator, editor) -> None:
    """Open an editor on metadata the review validated, again until the validator takes what was typed."""
    await editor(metadata)
    while True:
        try:
            validator(metadata)
            return
        except InvalidMetadataError as e:
            await interaction.confirm(
                click.style(str(e) + " Revisit metadata step?", fg="magenta"),
                default=True,
                abort=True,
            )
            await editor(metadata)


def _chosen_in_editor(typed: dict[str, str | None], before: dict, chosen) -> list[str]:
    """The empty years of what the years editor gave back that count as ones the release does not print.

    Both left empty are. One left empty beside a typed one is not, so that confirm_unknown_years asks about it: both
    lines open empty when no year is known, and one is easily left so. Unless it was chosen already and the other
    year is as it was: the answer stands.
    """
    empty = [key for key in _YEAR_KEYS if not typed[key]]
    if len(empty) != 1:
        return empty
    other = next(key for key in _YEAR_KEYS if key not in empty)
    settled = empty[0] in chosen and str(typed[other]) == str(before[other])
    return empty if settled else []


async def _edit_years(metadata):
    while True:
        text = f"Year      : {metadata['year'] or ''}\nGroup Year: {metadata['group_year'] or ''}"
        text = await interaction.edit(text, editor=cfg.upload.default_editor)
        problem = "Invalid values or formatting in the years file."
        try:
            if not text:
                return
            year_line, group_year_line = (line.strip() for line in text.strip().split("\n", 1))
            # An empty year is one nobody knows: the tracker gets its Unknown Year mark instead.
            year_match = re.fullmatch(r"Year *: *(\d{4})?", year_line)
            group_year_match = re.fullmatch(r"Group Year *: *(\d{4})?", group_year_line)
            if not year_match or not group_year_match:
                raise ValueError("Invalid year format")
            typed = {"year": year_match[1], "group_year": group_year_match[1]}
            # The rest of the code reads 0 as a year nobody knows: in the editor that is an empty one.
            zeros = [_YEAR_NAMES[key] for key, year in typed.items() if year and not int(year)]
            if zeros:
                problem = f"0000 is not a year for {' or '.join(zeros)}. Leave a year empty if it is not known."
                raise ValueError(problem)
            chosen = metadata.get(CHOSEN_UNKNOWN_YEARS) or ()
            metadata[CHOSEN_UNKNOWN_YEARS] = _chosen_in_editor(typed, metadata, chosen)
            metadata.update(typed)
            return
        except (TypeError, KeyError, ValueError):
            await interaction.confirm(
                click.style(
                    f"{problem} Retry?",
                    fg="magenta",
                ),
                default=True,
                abort=True,
            )


async def _edit_genres(metadata):
    genres = await interaction.edit("\n".join(metadata["genres"]), editor=cfg.upload.default_editor)
    if genres:
        standardized = standardize_genres([g.strip() for g in genres.split("\n") if g.strip()])
        if not standardized:
            click.secho("Those genres normalize to nothing; keeping the previous ones.", fg="red")
            return
        metadata["genres"] = standardized


async def _edit_urls(metadata):
    urls = await interaction.edit("\n".join(metadata["urls"]), editor=cfg.upload.default_editor)
    if urls:
        metadata["urls"] = [g for g in urls.split("\n") if g.strip()]


async def _edit_edition_info(metadata):
    while True:
        text = (
            f"Label         : {metadata['label'] or ''}\n"
            f"Catalog Number: {metadata['catno'] or ''}\n"
            f"Edition Title : {metadata['edition_title'] or ''}\n"
            f"UPC           : {metadata['upc'] or ''}"
        )
        text = await interaction.edit(text, editor=cfg.upload.default_editor)
        try:
            if not text:
                return
            label_line, cat_line, title_line, upc_line = (line.strip() for line in text.strip().split("\n", 3))
            label_match = re.match(r"Label *: *(.*)", label_line)
            catno_match = re.match(r"Catalog Number *: *(.*)", cat_line)
            edition_match = re.match(r"Edition Title *: *(.*)", title_line)
            upc_match = re.match(r"UPC *: *(.*)", upc_line)
            if not label_match or not catno_match or not edition_match or not upc_match:
                raise ValueError("Invalid format")
            metadata["label"] = label_match[1] or None
            metadata["catno"] = catno_match[1] or None
            metadata["edition_title"] = edition_match[1] or None
            metadata["upc"] = upc_match[1] or None
            return
        except (TypeError, KeyError, ValueError):
            await interaction.confirm(
                click.style(
                    "Invalid values or formatting in the editions file. Retry?",
                    fg="magenta",
                ),
                default=True,
                abort=True,
            )


async def _edit_comment(metadata):
    review = await interaction.edit(metadata["comment"], editor=cfg.upload.default_editor)
    metadata["comment"] = review.strip() if review else None


async def _edit_tracks(metadata):
    text_tracks_li = []
    for dnum, disc in metadata["tracks"].items():
        for tnum, track in disc.items():
            text_tracks_li.append(
                f"Disc {dnum} Track {tnum}\n"
                f"Title: {track['title']}\n"
                f"Artists:\n" + "\n".join(f"> {a} ({i})" for a, i in track["artists"])
            )

    text_tracks = "\n\n-----\n\n".join(text_tracks_li)
    while True:
        text_tracks = await interaction.edit(text_tracks, editor=cfg.upload.default_editor)
        if not text_tracks:
            return
        try:
            edits = _parse_edited_tracks(text_tracks, metadata["tracks"])
        except ValueError as e:
            await interaction.confirm(
                click.style(f"The tracks file is invalid ({e}), retry?", fg="red"),
                default=True,
                abort=True,
            )
            continue
        # Nothing is applied before all of the text is valid, so an error leaves the metadata as it was.
        for discnum, tracknum, title, artists in edits:
            metadata["tracks"][discnum][tracknum]["title"] = title
            metadata["tracks"][discnum][tracknum]["artists"] = artists
        artists, metadata["tracks"] = artists_from_tracks(metadata["tracks"])
        metadata["artists"] = _in_release_order(artists, metadata["artists"])
        return


def _in_release_order(artists, release):
    """`artists`, which artists_from_tracks lists in the tracks' order, in the order of the release's credits `release`.

    artists_from_tracks alone would undo an order set in [a]rtists (#868) at every trac[k]s save. A credit the release
    holds keeps its place; a credit whose role changed takes the place of the credit of that name the tracks no
    longer hold; any other goes last, in the tracks' order.
    """
    place: dict[tuple[str, str], int] = {}
    for name, role in release:
        place.setdefault((_artist_key(name), role), len(place))
    held = {(_artist_key(name), role) for name, role in artists}
    dropped: dict[str, int] = {}
    for (key, role), rank in place.items():
        if (key, role) not in held:
            dropped.setdefault(key, rank)

    def rank_of(credit: tuple[str, str]) -> int:
        key = _artist_key(credit[0])
        return place.get((key, credit[1]), dropped.get(key, len(place)))

    return sorted(artists, key=rank_of)  # Stable: credits that tie keep the tracks' order.


def _parse_edited_tracks(text, tracks):
    """The (disc, track, title, artists) of each block of the edited tracks text.

    Raises ValueError, whose message says what is wrong and on which line, before anything is applied."""
    blocks: list[list[tuple[int, str]]] = [[]]
    for number, line in enumerate(text.split("\n"), 1):
        if re.fullmatch(r"-+", line.strip()):
            blocks.append([])
        elif line.strip():
            blocks[-1].append((number, line.strip()))

    edits = []
    seen: set[tuple[str, str]] = set()
    for block in filter(None, blocks):
        if len(block) < 3:
            raise ValueError(f"line {block[0][0]}: a track needs a Disc/Track line, a Title line and an Artists line")
        (id_no, ident), (title_no, title), (artists_no, artists_header) = block[:3]
        r_ident = re.fullmatch(r"Disc ([^ ]+) Track ([^ ]+)", ident)
        if not r_ident:
            raise ValueError(f'line {id_no}: "{ident}" is not a "Disc X Track Y" line')
        discnum, tracknum = r_ident[1], r_ident[2]
        if tracknum not in tracks.get(discnum, {}):
            raise ValueError(
                f'line {id_no}: "Disc {discnum} Track {tracknum}" is not a track of this release: the Disc/Track '
                "lines can't be changed, only the titles and artists under them."
            )
        if (discnum, tracknum) in seen:
            raise ValueError(f'line {id_no}: "Disc {discnum} Track {tracknum}" is named twice')
        seen.add((discnum, tracknum))
        title_match = re.fullmatch(r"Title *: *(.+)", title)
        if not title_match:
            raise ValueError(f'line {title_no}: "{title}" is not a "Title: ..." line')
        if not re.fullmatch(r"Artists *:", artists_header):
            raise ValueError(f'line {artists_no}: "{artists_header}" is not the "Artists:" line')
        artists = []
        for artist_no, artist_line in block[3:]:
            name_part, _, role_part = artist_line.rpartition(" ")
            role_match = re.fullmatch(r"\((.+)\)", role_part)
            name_match = re.fullmatch(r"> *(.+)", name_part)
            if not role_match or not name_match:
                raise ValueError(f'line {artist_no}: "{artist_line}" is not an artist line like "> Name (role)"')
            artists.append((name_match[1], role_match[1].lower()))
        edits.append((discnum, tracknum, title_match[1], artists))
    return edits
