"""Uploading a conversion in place of a torrent the tracker flags trumpable (#1299).

A format the edition holds is a duplicate, unless the torrent holding it is flagged trumpable and ours does not have
its fault. salmon can't check the fault: it asks, no by default, and never with -yyy. Whoever replaces a torrent has to
report it, or theirs is deleted as a dupe: salmon sends no report, and says what to report once the replacement is up
and again as the last thing of the run.
"""

import html
from collections import Counter
from collections.abc import Callable, Iterator, Set
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NamedTuple

import asyncclick as click

from salmon import dryrun, interaction
from salmon.common.strings import clean_name, has_visible_chars
from salmon.config.validations import CONVERSION_KINDS
from salmon.errors import RequestError, UnknownOutcomeError
from salmon.trackers.base import TagRules, tag_rules
from salmon.uploader.dupe_checker import describe_torrent, shown_size
from salmon.uploader.held_edition import held_editions, in_edition_of, site_edition
from salmon.uploader.missing_formats import EditionHoldings, Holding
from salmon.uploader.rate_places import read_place

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

# A reason is a few words: a longer text is cut.
_LONGEST_FAULT = 300
# The requests a run sends a tracker for reasons, whatever its group turns into meanwhile: one per conversion offered.
_MOST_READS = len(CONVERSION_KINDS)

FiledIn = Callable[[dict[str, Any]], bool]


class Verdict(NamedTuple):
    """Whether our conversion may go up in place of the torrent holding its format."""

    replaceable: bool
    reason: str
    # The flagged torrents ours would stand in for, picked by number too. None when an unflagged one stays beside it.
    flagged: tuple[dict[str, Any], ...] = ()
    # The reason is news to the user: a torrent holding it is flagged, on a tracker whose rule is known.
    said: bool = False


def can_replace(holding: Holding, rules: TagRules, filed_in: FiledIn) -> Verdict:
    """Decide whether the user may be asked to replace the torrent that holds this conversion's format.

    The one place that decides it. It reads only the holding, and says nothing of the fault, which only the user knows.

    Args:
        holding: What the edition holds of the conversion's format (missing_formats.edition_holdings).
        rules: The tracker's rules.
        filed_in: Whether our conversions are filed in this torrent's edition.
    """
    if not holding.torrents:
        return Verdict(False, "Nothing there holds it.")
    if not rules.replaces_trumpable:
        return Verdict(False, "Whether the tracker lets an upload replace a flagged torrent is not known.")
    if not any(torrent.get("trumpable") for torrent in holding.torrents):
        return Verdict(False, "No torrent holding it is flagged trumpable.")
    beside = [torrent for torrent in holding.torrents if filed_in(torrent)]
    flagged = tuple(beside) if all(torrent.get("trumpable") for torrent in beside) else ()
    if len(holding.torrents) > 1:
        reason = "A torrent holding it is flagged trumpable, but another holds it too: yours would still be a dupe."
        return Verdict(False, reason, flagged, said=True)
    if not flagged:
        reason = "The torrent there is flagged trumpable, but it is filed under another edition than yours would be."
        return Verdict(False, reason, said=True)
    if holding.unsure:
        reason = "The torrent there is flagged trumpable, but its sample rate is not known: it may be another format."
        return Verdict(False, reason, flagged, said=True)
    reason = "The torrent there is flagged trumpable: yours can replace it only if it does not have that fault."
    return Verdict(True, reason, flagged, said=True)


def filed_under(metadata: dict[str, Any]) -> FiledIn:
    """can_replace's filed_in for conversions uploaded with this metadata, as it is sent."""
    return lambda torrent: in_edition_of(torrent, metadata)


def may_be_filed_under(metadata: dict[str, Any], group: dict[str, Any], source: dict[str, Any] | None) -> FiledIn:
    """can_replace's filed_in before the turn settles the edition: ours, or one it may take the site's wording from.

    What it lets through is decided again once the edition is settled (filed_under).

    Args:
        source: The held torrent the conversions are filed with; None when our own FLAC goes up.
    """
    editions = [site_edition(source)] if source is not None else held_editions(group, metadata)
    return lambda torrent: (
        in_edition_of(torrent, metadata) or ((edition := site_edition(torrent)) is not None and edition in editions)
    )


def flag_reason(torrent: dict[str, Any]) -> str:
    """Why the site flags this torrent, in one line; "" when it does not say.

    No flagged torrent has been recorded, so the form of a reason is not known: a list is read as cross-upload reads
    it, and a text or an object of them as well. It is text from the site: unescaped, with no control character.
    """
    given = torrent.get("trumpable_reasons")
    if isinstance(given, dict):
        given = list(given.values())
    elif isinstance(given, str):
        given = [given]
    if not isinstance(given, list):
        return ""
    texts = (" ".join(html.unescape(str(entry)).split()) for entry in given if entry)
    text = ", ".join(clean_name(text) for text in texts if has_visible_chars(text))
    return text if len(text) <= _LONGEST_FAULT else f"{text[:_LONGEST_FAULT]}..."


def report_page(gazelle_site: "BaseGazelleApi", torrent_id: Any) -> str:
    """The page to report a torrent on. salmon only links to it."""
    return f"{gazelle_site.base_url}/reportsv2.php?action=report&id={torrent_id}"


def _torrent_page(gazelle_site: "BaseGazelleApi", torrent_id: Any) -> str:
    return f"{gazelle_site.base_url}/torrents.php?torrentid={torrent_id}"


@dataclass(frozen=True, kw_only=True)
class Settled:
    """The conversions an edition holds, once the user was asked about those that can replace a flagged torrent."""

    holdings: EditionHoldings
    replaced: frozenset[str] = frozenset()
    # Those the user said yes to, and that can't be replaced after all: the edition was settled since.
    withdrawn: frozenset[str] = frozenset()
    # What the lines about a held conversion add when its torrent is flagged, by the conversion's name.
    notes: dict[str, str]
    # The flagged torrents each held conversion would stand in for, by its name.
    flagged: dict[str, tuple[dict[str, Any], ...]]

    @property
    def left(self) -> EditionHoldings:
        """The holdings, with what is replaced counted as missing."""
        conversions = tuple(
            replace(holding, torrents=(), unsure=False) if holding.name in self.replaced else holding
            for holding in self.holdings.conversions
        )
        return replace(self.holdings, conversions=conversions)


@dataclass(frozen=True, kw_only=True)
class _Reminder:
    """A torrent to report by hand: ours went up in its place, or may have."""

    site: str
    name: str
    old: str
    report: str
    fault: str
    new: str | None  # None: whether ours is up is not known
    group: str
    unsure: bool  # The old one's sample rate is not known: it may be another format than ours

    def say(self) -> None:
        if dryrun.active():
            dryrun.say(
                f"would remind you to report {self.old} once your {self.name} is up in its place, at {self.report}."
            )
            return
        if self.new is None:
            click.secho(
                f"\nsalmon can't tell whether your {self.name} went up on {self.site}. Look for it in the group "
                f"({self.group}), and report the old torrent only if yours is there: it is then deleted as a dupe "
                "without the report.",
                fg="yellow",
                bold=True,
            )
        else:
            click.secho(
                f"\nReport the torrent your {self.name} replaces on {self.site}, or yours is deleted as a dupe:",
                fg="yellow",
                bold=True,
            )
        click.echo(f"  Old torrent: {self.old}")
        if self.unsure:
            click.echo("  Its sample rate is not known: report it only if it is the same format as yours.")
        if self.new is not None:
            click.echo(f"  Yours: {self.new}")
        click.echo(f"  Report page: {self.report}")
        if self.new is not None:
            fault = f" ({self.fault})" if self.fault else ""
            click.echo(f"  To paste into the report: {self.old} is flagged trumpable{fault}. {self.new} replaces it.")
        elif self.fault:
            click.echo(f"  Its fault, for the report: {self.fault}")


# Around the upload of the conversion of this name into this group: what it gives is called with the new torrent's URL.
Watch = Callable[[str, int | None], AbstractContextManager[Callable[[str], None]]]


class Replacements:
    """What a run asked and found out about flagged torrents, and the ones it has to remind the user to report."""

    def __init__(self) -> None:
        # By site code and torrent id. A torrent is asked about once a run: `m` asks before the edition is settled.
        self._answers: dict[tuple[str, str], bool] = {}
        self._faults: dict[tuple[str, str], str] = {}
        self._reads: Counter[str] = Counter()  # By site code
        self._reminders: list[_Reminder] = []

    async def settle(
        self, gazelle_site: "BaseGazelleApi", holdings: EditionHoldings, wanted: Set[str], filed_in: FiledIn
    ) -> Settled:
        """Ask about each held conversion the run makes by default that can replace a flagged torrent.

        Args:
            holdings: What the edition holds.
            wanted: The names of the conversions the run makes by default: another can only be picked by number.
            filed_in: See can_replace.
        """
        rules = tag_rules(gazelle_site)
        assumed = await interaction.assume_defaults()
        replaced, withdrawn, notes, flagged = set(), set(), {}, {}
        for holding in holdings.conversions:
            verdict = can_replace(holding, rules, filed_in)
            if verdict.flagged:
                flagged[holding.name] = verdict.flagged
            if verdict.said:
                notes[holding.name] = verdict.reason
            agreed = any(self._answer(gazelle_site, torrent) for torrent in holding.torrents)
            if agreed and not verdict.replaceable:
                withdrawn.add(holding.name)
            # One agreed to is not held any more, also when the tracker turns out to take no such conversion of ours
            # (uploader.lineage): that is then the reason given.
            if not verdict.replaceable or (holding.name not in wanted and not agreed):
                continue
            if assumed:
                notes[holding.name] = (
                    "The torrent there is flagged trumpable: a run without -yyy (upload.yes_all) asks whether yours "
                    "replaces it."
                )
            elif await self._ask(gazelle_site, holding.name, verdict.flagged[0]):
                replaced.add(holding.name)
            else:
                notes[holding.name] = "The torrent there is flagged trumpable, and you chose not to replace it."
        return Settled(
            holdings=holdings,
            replaced=frozenset(replaced),
            withdrawn=frozenset(withdrawn),
            notes=notes,
            flagged=flagged,
        )

    def _answer(self, gazelle_site: "BaseGazelleApi", torrent: dict[str, Any]) -> bool | None:
        """What the user said to replacing this torrent; None when it was not asked."""
        return self._answers.get((gazelle_site.site_code, str(torrent.get("id"))))

    async def _ask(self, gazelle_site: "BaseGazelleApi", name: str, torrent: dict[str, Any]) -> bool:
        key = (gazelle_site.site_code, str(torrent["id"]))
        if key not in self._answers:
            site = gazelle_site.site_string
            fault = await self._read_fault(gazelle_site, torrent)
            flagged = f": {fault}" if fault else ". The reason is not known: see its page."
            click.secho(f"\nThis edition's {name} on {site} is flagged trumpable{flagged}", fg="yellow", bold=True)
            size = shown_size(torrent)
            described = html.unescape(describe_torrent(torrent, {}))
            page = _torrent_page(gazelle_site, torrent["id"])
            click.echo(f"  {described}{f' ({size})' if size else ''}: {page}")
            if torrent.get("reported"):
                click.secho("It is already reported: someone may be replacing it.", fg="yellow")
            click.secho(
                "Yours may replace it only if it does not have that fault. You then have to report the old torrent, or "
                "yours is deleted as a dupe.",
                fg="yellow",
            )
            self._answers[key] = await interaction.confirm(
                click.style("Upload yours to replace it?", fg="magenta"), default=False
            )
        return self._answers[key]

    async def _read_fault(self, gazelle_site: "BaseGazelleApi", torrent: dict[str, Any]) -> str:
        """The torrent's fault, "" when it is not known. One request where the group's answer has no reasons (RED's),
        only for a torrent about to be asked about, and at most _MOST_READS on a tracker."""
        key = (gazelle_site.site_code, str(torrent["id"]))
        if "trumpable_reasons" not in torrent and self._reads[gazelle_site.site_code] < _MOST_READS:
            self._reads[gazelle_site.site_code] += 1
            try:
                answer = await gazelle_site.api_call("torrent", params={"id": torrent["id"]})
            except RequestError as error:
                click.secho(f"\nCould not read why torrent {torrent['id']} is flagged: {error}", fg="yellow")
                answer = {}
            torrent = read if isinstance(read := answer.get("torrent"), dict) else {}
        self._faults[key] = flag_reason(torrent)
        return self._faults[key]

    def watch(self, gazelle_site: "BaseGazelleApi", settled: Settled | None) -> Watch:
        """What notes the reports a tracker's conversions leave to file, as each goes up (see Watch)."""

        @contextmanager
        def uploading(name: str, group_id: int | None) -> Iterator[Callable[[str], None]]:
            torrents = settled.flagged.get(name, ()) if settled is not None else ()

            def note(new: str | None) -> None:
                for torrent in torrents:
                    self._note(gazelle_site, name, torrent, group_id, new)

            try:
                yield note
            except BaseException as error:
                # The tracker did not take it when it says so. Anything else (a stop, a bug) may come after the POST,
                # as prepare_and_upload counts it: that only costs a person a look.
                if isinstance(error, UnknownOutcomeError) or not isinstance(error, RequestError):
                    note(None)
                raise

        return uploading

    def _note(
        self, gazelle_site: "BaseGazelleApi", name: str, torrent: dict[str, Any], group_id: int | None, new: str | None
    ) -> None:
        fault = self._faults.get((gazelle_site.site_code, str(torrent["id"]))) or flag_reason(torrent)
        reminder = _Reminder(
            site=gazelle_site.site_string,
            name=name,
            old=_torrent_page(gazelle_site, torrent["id"]),
            report=report_page(gazelle_site, torrent["id"]),
            fault=fault,
            new=new,
            group=f"{gazelle_site.base_url}/torrents.php?id={group_id}",
            # Of this torrent alone: another one holding the format may say its rate.
            unsure=tag_rules(gazelle_site).splits_24bit_by_rate
            and torrent.get("encoding") == "24bit Lossless"
            and read_place(torrent).place is None,
        )
        self._reminders.append(reminder)
        reminder.say()

    def remind(self) -> None:
        for reminder in self._reminders:
            reminder.say()


@contextmanager
def reminding() -> Iterator[Replacements]:
    """What a run replaces, with every report left to file said again when the block ends, however it ends."""
    replacements = Replacements()
    try:
        yield replacements
    finally:
        replacements.remind()


@contextmanager
def nothing_replaced(_name: str, _group_id: int | None) -> Iterator[Callable[[str], None]]:
    """The Watch of conversions that replace nothing: cross-upload's."""
    yield lambda _url: None
