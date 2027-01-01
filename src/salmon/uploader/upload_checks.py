"""The checks an upload makes on a release before it goes up, and the refusals they lead to."""

import os
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import asyncclick as click

import salmon.trackers
from salmon import interaction
from salmon.checks.do_not_upload import Candidate, do_not_upload_reason
from salmon.checks.high_rate import sixteen_bit_notice
from salmon.checks.logs import check_log_cambia
from salmon.common.dsd import dsd_refusal
from salmon.common.files import is_apple_double
from salmon.errors import CRCMismatchError, EditedLogError, LogCheckSkipped, LogParserUnavailable
from salmon.tagger.review import _edit_edition_info, edit_until_valid
from salmon.uploader.dupe_checker import year_unsure
from salmon.uploader.missing_formats import held_sources
from salmon.uploader.spectrals import SPECTRAL_FORMATS, prompt_lossy_master
from salmon.uploader.upload import edition_told_apart, missing_year

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi, TagRules

# Whether this run's user agreed to upload logs salmon's parser could not check: one yes covers the rest of the run. A
# context value, as -yyy is, so it never outlives the run (the command, or the web job's thread).
_unchecked_logs_accepted: ContextVar[bool] = ContextVar("unchecked_logs_accepted", default=False)

_NOTHING_APART = "nothing tells this edition apart (no year, record label, catalogue number or edition title)"


async def _accept_unchecked_logs(why: LogParserUnavailable) -> bool:
    """Whether to go on with a log nothing checked: asked once a run, no by default, and -yyy takes the default."""
    if _unchecked_logs_accepted.get():
        click.secho(f"Log not checked: {why}", fg="yellow")
        return True
    if await interaction.assume_defaults():
        click.secho(f"Error: {why}", fg="red", bold=True)
        click.secho("Without -yyy (upload.yes_all), salmon asks whether to go on without that check.", fg="red")
        return False
    accepted = await interaction.confirm(
        click.style(
            f"{why} Do you want to continue upload without checking it, or any other log salmon cannot check?",
            fg="magenta",
        ),
        default=False,
    )
    _unchecked_logs_accepted.set(accepted)
    return accepted


async def _check_logs(path: str) -> None:
    """Score every rip log under the album and check its CRCs against the audio.

    Args:
        path: Album folder.

    Raises:
        click.Abort: If a log was edited, the audio could not be verified, or the user declines to
            continue after a CRC mismatch or with a log salmon's parser could not check.
    """
    click.secho("\nChecking logs", fg="green")

    def _abort_on_scan_error(error: OSError) -> None:
        # os.walk would otherwise skip the folder, and its log, silently.
        click.secho(f"Could not scan {error.filename} for logs: {error}", fg="red")
        raise click.Abort() from error

    for root, _, files in os.walk(path, onerror=_abort_on_scan_error):
        for f in files:
            if not f.lower().endswith(".log") or is_apple_double(f):
                continue
            filepath = os.path.join(root, f)
            click.secho(f"\nScoring {filepath}...", fg="cyan", bold=True)
            try:
                await check_log_cambia(filepath, path)
            except EditedLogError as e:
                click.secho("Error: Edited logs detected!", fg="red", bold=True)
                raise click.Abort() from e
            except CRCMismatchError as e:
                click.secho("Error: CRC mismatch between log and audio files!", fg="red", bold=True)
                if not await interaction.confirm(
                    click.style(
                        "Log file CRC does not match audio files. Do you want to continue upload anyway?",
                        fg="magenta",
                    ),
                    default=False,
                ):
                    raise click.Abort() from e
            except LogParserUnavailable as e:
                if not await _accept_unchecked_logs(e):
                    raise click.Abort() from e
            except LogCheckSkipped as e:
                click.secho(f"Log not checked: {e}", fg="yellow")
            except Exception as e:
                # Any other failure is one while verifying the audio, which must not pass as verified.
                click.secho(f"Could not verify the audio against {filepath}: {e}", fg="red")
                raise click.Abort() from e


def _do_not_upload_refusal(tracker: str, release: dict[str, Any], said: str | None = None) -> str | None:
    """Why the tracker's Do-Not-Upload list forbids the release, if it does, saying it unless it was said already.

    Nothing skips it, -yyy included.

    Args:
        release: The release's rls_data or metadata.
        said: The reason a check of the same tracker gave before the review, if any.
    """
    reason = do_not_upload_reason(tracker, Candidate.from_metadata(release))
    if reason is not None and reason != said:
        click.secho(f"\nNot uploading to {tracker}: {reason}", fg="red", bold=True)
    elif reason is None and said is not None:
        click.secho(f"\nAs reviewed, the release is not on {tracker}'s Do-Not-Upload list.", fg="yellow")
    return reason


def _year_refusal(gazelle_site: "BaseGazelleApi", metadata: dict[str, Any], new_group: bool) -> bool:
    """Whether the tracker's upload form needs a year the release does not have, saying so (see missing_year)."""
    missing = missing_year(gazelle_site, metadata, new_group)
    if missing is None:
        return False
    click.secho(
        f"\nNot uploading to {gazelle_site.site_code}: its form needs a year, and this release has no {missing}.",
        fg="red",
        bold=True,
    )
    return True


def _no_tracker_takes_the_years(trackers: Sequence[str], metadata: dict[str, Any]) -> bool:
    """Whether every one of these trackers refuses the release for a year, whatever its group, saying so once."""
    # An existing group needs no group year, and the group may still change: only the edition's year counts here.
    missing = [missing_year(salmon.trackers.tracker_classes[code], metadata, new_group=False) for code in trackers]
    if not missing or not all(missing):
        return False
    click.secho(
        f"\nNot uploading: every tracker of this run ({', '.join(trackers)}) needs a year, and it has no {missing[0]}.",
        fg="red",
        bold=True,
    )
    return True


async def _held_flac_gives_year(
    missing_group: dict[str, Any] | None, release: dict[str, Any], rules: "TagRules", *, spectrals_after: bool
) -> bool:
    """Whether a FLAC the edition holds may give the release the edition year it has none of (#1345).

    Only when the user chose to upload only what missing_group's edition is missing. The first tracker is then not
    refused for the year before the FLAC is picked and its edition offered: the upload form still refuses a release
    left with none. Never where the turn would transcode no held FLAC: with -yyy, which picks none for a release
    with no year (choose_source_flac), or with --spectrals-after (_only_missing).

    Args:
        release: The reviewed release, with its sample rate (rate_places.at_rate) where it is known.
    """
    if missing_group is None or spectrals_after or await interaction.assume_defaults():
        return False
    return year_unsure(list(held_sources(missing_group, release, rules=rules)), missing_group, release)


async def _ask_to_tell_apart(metadata: dict[str, Any], validator: Callable[[dict[str, Any]], Any]) -> bool:
    """Whether the reviewed edition has something to tell it by, asked for once in the edition editor if not."""
    if edition_told_apart(metadata):
        return True
    hint = ""
    if await interaction.assume_defaults():
        hint = " Run without -yyy (upload.yes_all) to enter one."
    else:
        click.secho(
            f"\n{_NOTHING_APART.capitalize()}: enter a label, catalogue number or edition title.",
            fg="yellow",
            bold=True,
        )
        await edit_until_valid(metadata, validator, _edit_edition_info)
        if edition_told_apart(metadata):
            return True
    click.secho(f"\nNot uploading: {_NOTHING_APART}.{hint}", fg="red", bold=True)
    return False


def _bare_edition_refusal(tracker: str, metadata: dict[str, Any]) -> bool:
    """Whether the upload is refused for an edition with nothing to tell it by, saying so."""
    if edition_told_apart(metadata):
        return False
    click.secho(f"\nNot uploading to {tracker}: {_NOTHING_APART}.", fg="red", bold=True)
    return True


def _sixteen_bit_refusal(tracker: str, audio_info: dict[str, Any]) -> bool:
    """Say what the tracker's rule on 16bit files above 48 kHz means for the files, and whether it refuses them.

    A tracker that only trumps them gets a warning and the upload goes on. Nothing skips a refusal, -yyy included.
    """
    site_class = salmon.trackers.tracker_classes.get(tracker)
    rule = site_class.TAG_RULES.sixteen_bit_above_48khz if site_class else ""
    notice = sixteen_bit_notice(tracker, rule, audio_info)
    if notice is None:
        return False
    if rule == "refused":
        click.secho(f"\nNot uploading to {tracker}: {notice}", fg="red", bold=True)
        return True
    click.secho(f"\n{notice}", fg="yellow")
    return False


def _dsd_refusal(tracker: str, release: dict[str, Any]) -> bool:
    """Whether the tracker refuses the release for its format, DSD, saying so. Nothing skips it, -yyy included."""
    if release.get("format") != "DSD":
        return False
    site_class = salmon.trackers.tracker_classes.get(tracker)
    reason = dsd_refusal(tracker, site_class.TAG_RULES.takes_dsd if site_class else None)
    if reason is None:
        return False
    click.secho(f"\nNot uploading to {tracker}: {reason}", fg="red", bold=True)
    return True


def _files_refusal(tracker: str, release: dict[str, Any], audio_info: dict[str, Any]) -> bool:
    """Whether the tracker refuses the release's files, saying why: DSD where it takes none (_dsd_refusal), or 16bit
    files above 48 kHz (_sixteen_bit_refusal)."""
    return _dsd_refusal(tracker, release) or _sixteen_bit_refusal(tracker, audio_info)


def _warn_about_provenance(provenance: dict[str, Any]) -> None:
    """Print each ripper or store marker in the tags that the audio contradicts.

    `provenance` is `gather_provenance` of the files as they were given: read before they are retagged, which can
    blank or replace their comments. Only warns: it never stops the upload or changes an answer, and prints
    nothing when no marker contradicts the audio.
    """
    if not provenance["files"]:
        click.secho("\nTag markers not checked: the tags could not be read.", fg="yellow")
        return
    if contradictions := provenance["contradictions"]:
        click.secho("\nTag markers the audio contradicts:", fg="yellow", bold=True)
        for note in contradictions:
            click.secho(f"  - {note}", fg="yellow")


async def _lossy_master_without_spectrals(lossy: bool | None, format: str) -> bool:
    """Whether the release is lossy mastered, when its spectrals were given by URL: none are made to look at.

    Asked as check_spectrals asks it, unless --lossy or --not-lossy said; only a FLAC or DSD release is asked about.
    """
    click.secho("\nSpectrals given by URL (--spectral-url): none are made, shown or uploaded.", fg="cyan")
    if lossy is not None or format not in SPECTRAL_FORMATS:
        return bool(lossy)
    while (answer := await prompt_lossy_master()) is None:
        click.secho("There are no spectrals to reopen: they were given by URL.", fg="yellow")
    return answer
