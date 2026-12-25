"""`salmon cross-upload INPUT... TRACKER TRACKER`: a FLAC torrent's missing conversions, into its own group (ADR 0009).

Each torrent is read, and its files on disk checked against it, as a cross-upload does. Its group is then read once,
before the plan, for what its edition already holds: only the conversions asked for that it does not hold are made
and uploaded, into the torrent's group under its edition as the tracker words it, each citing the torrent. The
torrent's own format is never uploaded: it is the torrent the run starts from. A release with nothing missing sends
nothing more, and makes nothing.
"""

from pathlib import Path
from typing import Any

import asyncclick as click

from salmon import interaction
from salmon.checks.do_not_upload import Candidate, do_not_upload_reason
from salmon.common.file_list import file_list
from salmon.cross_upload import (
    CrossUploadOptions,
    CrossUploadRefused,
    FolderClaim,
    Release,
    Stopped,
    _check_invisible_names,
    _check_pieces,
    _conversion_tasks,
    _edition,
    _lossy_approval,
    _release_path,
    _source_response,
    _track_data,
    _verify_release_files,
    compile_data,
    read_each,
    shown_year,
    standing_notes,
    upload_each,
    upload_requests,
)
from salmon.cross_upload_files import SourceFiles, left_out_note
from salmon.placement import PlacedFolders
from salmon.trackers.base import BaseGazelleApi
from salmon.uploader.conversion_choice import downconversion_format, upload_format
from salmon.uploader.conversion_upload import execute_downconversion_tasks
from salmon.uploader.dupe_checker import filed_edition
from salmon.uploader.held_edition import site_edition
from salmon.uploader.missing_formats import edition_holdings
from salmon.uploader.rate_question import settle_rates
from salmon.uploader.seedbox import UploadManager


async def run_same_tracker(
    items: list[int | Path], site: BaseGazelleApi, options: CrossUploadOptions, claim_folder: FolderClaim | None
) -> None:
    """Read and check every release, confirm the plan, then upload each one's missing conversions.

    Raises:
        Stopped: No release could be read and checked, the tracker could not be read, or an upload failed.
    """
    seen: set[int] = set()

    async def read(item: int | Path) -> Release:
        return await _prepare(item, site, seen, options, claim_folder)

    releases, _ = await read_each(items, site, read, refused="Not uploading the conversions of")
    if not releases:
        click.secho("\nNothing to upload.", fg="red")
        raise Stopped("Nothing to upload.")
    missing = [release for release in releases if release.tasks]
    if not missing:
        # Each release read has what was asked for, as its line said: no failure. Those refused said so too.
        checked = "" if len(releases) == len(items) else " for the releases that passed their checks"
        click.secho(f"\nNothing left to upload{checked}.", fg="green")
        return
    _note_shared(missing)
    _print_plan(missing, site)
    if not await interaction.assume_defaults() and not await interaction.confirm(
        click.style(f"\nUpload these conversions to {site.site_string}?", fg="magenta"), default=True
    ):
        raise click.Abort

    made: Made = {}

    async def upload(release: Release, seedbox: UploadManager, uploaded: list[str], placed: PlacedFolders) -> None:
        await _upload(release, site, seedbox, uploaded, placed, made)

    await upload_each(missing, upload)
    if left := _left_out(missing, made):
        # The conversions are the whole run: one left out is a failure a script must see, once the others are up.
        reason = f"Not uploaded: {'; '.join(left)}."
        click.secho(f"\n{reason}", fg="red", bold=True)
        raise Stopped(reason)


async def _prepare(
    item: int | Path,
    site: BaseGazelleApi,
    seen: set[int],
    options: CrossUploadOptions,
    claim_folder: FolderClaim | None,
) -> Release:
    """Read a release and check it, then keep the conversions asked for that its edition does not hold.

    The group is read once the files' names and sizes are checked, and before their pieces: a release with nothing
    missing needs no .torrent, the costlier read.

    Raises:
        CrossUploadRefused: If the release cannot go, saying why.
        RequestError: If the tracker could not be read.
        click.Abort: If a check stopped and the user chose to stop.
    """
    response, given = await _source_response(item, site)
    torrent_id = int(response["torrent"]["id"])
    if torrent_id in seen:
        raise CrossUploadRefused(f"torrent {torrent_id} is already in this run")
    seen.add(torrent_id)
    release = Release(label=str(item), response=response, path=Path(), data={})
    release.notes = standing_notes(release.torrent, site)
    release.data = compile_data(response, site, site) | _as_filed(release.torrent)
    # The list may have grown since the torrent went up: no conversion of a release it names now.
    if reason := do_not_upload_reason(site.site_code, Candidate.from_form(release.data)):
        raise CrossUploadRefused(reason)
    release.path = _release_path(response, options.path, site.site_code)
    if claim_folder is not None and (refusal := await claim_folder(release.path)):
        raise CrossUploadRefused(refusal)
    files = _verify_release_files(response, release.path, site)
    release.torrent_files = SourceFiles(frozenset(files.kept), site.site_string)
    if note := left_out_note(files.left_out, of="the conversions", not_in="the torrent"):
        release.notes.append(note)
    _check_invisible_names(release.path, file_list(release.torrent), site)
    noted = len(release.notes)
    if not (tasks := _conversion_tasks(release, options, site.TAG_RULES)):
        # It noted a line for each kind asked for that this FLAC cannot give.
        cannot = "; ".join(release.notes[noted:])
        raise CrossUploadRefused(f"none of the conversions asked for can be made of this FLAC ({cannot})")
    release.tasks = await _missing(release, tasks, site)
    if not release.tasks:
        return release
    await _check_pieces(release, given, site)
    release.lossy_report = await _lossy_report(release, site)
    if site_edition(release.torrent) is None:
        data = release.data
        edition = (data["remaster_year"], data["remaster_record_label"], data["remaster_catalogue_number"])
        release.notes.append(
            f"filed as an original release on {site.site_string}: the conversions go up as edition "
            f"{' / '.join(str(part) for part in edition if part)}"
        )
    return release


# Two FLACs of one edition, given in one run, each miss a conversion until one has uploaded it: the group is read
# before any upload. Each conversion that went up in the run, by _conversion_key, with the torrent it was made from.
Made = dict[tuple[Any, ...], int]


def _conversion_key(release: Release, task: dict[str, Any]) -> tuple[Any, ...]:
    """A conversion as the held check sees it: group, the source's edition as filed_edition compares it (CAT1 and
    CAT-1 name one release), media, format and encoding. A run never uploads what a later run would call held."""
    edition = filed_edition(release.torrent, release.response)
    return (release.group["id"], edition, release.torrent["media"], *downconversion_format(task))


def _note_shared(releases: list[Release]) -> None:
    """Note in the plan each conversion a release shares with one given before it: the first one's goes up first."""
    first: Made = {}
    for release in releases:
        torrent_id = int(release.torrent["id"])
        for task in release.tasks:
            if (other := first.setdefault(_conversion_key(release, task), torrent_id)) != torrent_id:
                release.notes.append(
                    f"{task['name']}: torrent {other}'s goes up first in this run, this one's only if that fails"
                )


def _left_out(releases: list[Release], made: Made) -> list[str]:
    """Each conversion planned that no release of the run uploaded, named once, by the first release planning it."""
    left: dict[tuple[Any, ...], str] = {}
    for release in releases:
        for task in release.tasks:
            if (key := _conversion_key(release, task)) not in made:
                left.setdefault(key, f"{task['name']} of {release.label}")
    return list(left.values())


def _as_filed(torrent: dict[str, Any]) -> dict[str, Any]:
    """The form's edition fields as the tracker files the torrent, word for word; none for an original release.

    compile_data gives an edition of the group's year with no title the group's label and catalogue number, as
    another tracker should file it (OPS sends no remastered flag). Here the conversions go beside the torrent itself.
    """
    if (filed := site_edition(torrent)) is None:
        return {}
    return {
        # An edition filed with an unknown year has none here, so it keeps compile_data's 0 and the tracker's mark.
        "remaster_year": filed["year"] or 0,
        "remaster_title": filed["edition_title"],
        "remaster_record_label": filed["label"],
        "remaster_catalogue_number": filed["catno"],
    }


async def _missing(release: Release, tasks: list[dict[str, Any]], site: BaseGazelleApi) -> list[dict[str, Any]]:
    """The tasks whose conversion the source's edition does not hold, from one read of its group.

    Only the torrents filed under the source's own edition count (missing_formats.edition_holdings), and a 24-bit FLAC
    whose sample rate can't be read is asked about (settle_rates). The plan notes each held one; a release with none
    missing says so here.
    """
    formats = {task["name"]: upload_format(task) for task in tasks}
    group = await site.torrentgroup(int(release.group["id"]))
    source = {"id": release.torrent["id"]}
    group = await settle_rates(site, group, _edition(release), formats.values(), source=source)
    holdings = edition_holdings(
        group,
        _edition(release),
        formats,
        source=source,
        same_edition=True,
        rules=site.TAG_RULES,
    )
    held = [holding for holding in holdings.conversions if holding.torrent is not None]
    missing = [task for task in tasks if task["name"] not in holdings.held_conversions]
    if not missing:
        has = "may already have" if holdings.unsure else "already has"
        names = _listed([holding.name for holding in held])
        click.secho(f"{site.site_string} {has} {names} in this edition: nothing to upload.", fg="yellow")
        for holding in held:
            if holding.unsure:
                click.secho(f"  {holding.name}: {holding.reason}.", fg="yellow")
    for holding in held:
        up = f"{holding.name} (torrentid={(holding.torrent or {}).get('id')})"
        release.notes.append(f"counts as up: {up}: {holding.reason}" if holding.unsure else f"already up: {up}")
    return missing


async def _lossy_report(release: Release, site: BaseGazelleApi) -> str | None:
    """The lossy report each conversion gets after its upload, quoting the source's approval; None for none.

    A source approved as lossy master or lossy WEB has its conversions reported, as `up` reports those of a torrent
    it reports. The tracker shows that approval itself, so no comment is asked for. When it cannot be told, the user
    is asked, no by default, and no report goes under -yyy.
    """
    page = _source_url(release, site)
    approved = await _lossy_approval(release, site)
    if approved is None:
        click.secho(
            f"Could not tell whether {site.site_string} approved torrent {release.torrent['id']} as lossy master or "
            "lossy WEB.",
            fg="yellow",
        )
        if await interaction.assume_defaults():
            release.notes.append(f"lossy approval unknown on {site.site_string}: no lossy report, check {page}")
            return None
        approved = await interaction.confirm(
            click.style(f"Report its conversions as lossy on {site.site_string}?", fg="magenta"), default=False
        )
    if not approved:
        return None
    then = (
        "each conversion is reported after its upload"
        if site.has_session_cookie
        # report_lossy_master prints it instead.
        else "with no session cookie, no lossy report is sent: each one is printed after its upload, to file by hand"
    )
    release.notes.append(f"approved as lossy on {site.site_string}: {then}")
    return f"Approved as lossy on {site.site_string}: {page}"


def _listed(names: list[str]) -> str:
    """The names as a sentence lists them: "a", "a and b", "a, b and c"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def most_requests(release: Release, site: BaseGazelleApi) -> tuple[int, int]:
    """The most GETs and POSTs the release's uploads can still send, retries aside: none when nothing is missing.

    The reads before the plan (the torrent, its group, its .torrent) are sent by then, and not counted.
    """
    if not release.tasks:
        return 0, 0
    return upload_requests(len(release.tasks), site, lossy_report=release.lossy_report is not None)


def _source_url(release: Release, site: BaseGazelleApi) -> str:
    return f"{site.base_url}/torrents.php?torrentid={release.torrent['id']}"


def _print_plan(releases: list[Release], site: BaseGazelleApi) -> None:
    click.secho(f"\nThe plan: conversions on {site.site_string}", fg="cyan", bold=True)
    for number, release in enumerate(releases, 1):
        data = release.data
        artists = ", ".join(data["artists[]"][:3]) + (" ..." if len(data["artists[]"]) > 3 else "")
        click.echo(f"{number}. {artists} - {data['title']} ({shown_year(data['remaster_year'])}), {data['media']}")
        click.echo(f"   from {_source_url(release, site)}")
        click.echo(f"   files: {release.path}")
        click.echo(f"   uploads: {', '.join(task['name'] for task in release.tasks)}")
        for note in release.notes:
            click.echo(f"   {note}")
        gets, posts = most_requests(release, site)
        click.echo(f"   at most {gets} GET and {posts} POST to {site.site_string}")


async def _upload(
    release: Release,
    site: BaseGazelleApi,
    seedbox: UploadManager,
    uploaded: list[str],
    placed: PlacedFolders,
    made: Made,
) -> None:
    """Make each missing conversion from the album folder, which is only read, and upload it into the group, but one
    an earlier release of the run uploaded into the same edition. Adds each one uploaded to made.

    A conversion that cannot be made or placed is said and left out (execute_downconversion_tasks): a later release
    of the same edition then makes it.
    """
    click.secho(f"\nUploading the conversions of {release.data['title']} to {site.site_string}", fg="cyan", bold=True)
    torrent_id = int(release.torrent["id"])
    for task in release.tasks:
        key = _conversion_key(release, task)
        if (other := made.get(key)) is not None:
            click.secho(
                f"Not uploading {task['name']} of torrent {torrent_id}: torrent {other}'s went up.", fg="yellow"
            )
            continue
        before = len(uploaded)
        # One at a time, to know which went up.
        await execute_downconversion_tasks(
            [task],
            str(release.path),
            site,
            int(release.group["id"]),
            _edition(release),
            cover_url=None,
            track_data=_track_data(release),
            hybrid=False,
            lossy_master=release.lossy_report is not None,
            spectral_urls=None,
            spectral_ids=None,
            lossy_comment=release.lossy_report,
            request_id=None,
            source_url=None,
            seedbox_uploader=seedbox,
            source=release.torrent["media"],
            base_url=_source_url(release, site),
            uploaded=uploaded,
            max_path_length=site.TAG_RULES.max_path_length,
            placed=placed,
            files=release.torrent_files,
        )
        if len(uploaded) > before:
            made[key] = torrent_id
