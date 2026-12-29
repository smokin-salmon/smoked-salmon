"""Which conversions an upload makes: the options a source allows, the held ones, and the choice."""

from collections.abc import Mapping
from typing import Any

import asyncclick as click

from salmon import cfg, interaction
from salmon.config.validations import CONVERSION_KINDS, canonical_conversions
from salmon.converter.tiers import Kind, tier_plan
from salmon.trackers.base import TagRules
from salmon.uploader.rate_places import UploadFormat


def validate_conversions(ctx, param, value: str | None) -> tuple[str, ...] | None:
    """Parse --conversions: comma-separated kinds in any case, or none, or all. None when not given.

    Raises:
        click.BadParameter: A value is not a conversion kind; the message lists the choices.
    """
    if value is None:
        return None
    text = value.strip().lower()
    if text == "all":
        return CONVERSION_KINDS
    if text == "none":
        return ()
    try:
        return canonical_conversions(entry.strip() for entry in value.split(","))
    except ValueError as e:
        raise click.BadParameter(f"{e}, or use none or all.") from None


def get_downconversion_options(
    rls_data, track_data, quiet: bool = False, rules: TagRules | None = None, no_lossless: str | None = None
):
    """
    Determine available downconversion options based on current format.
    Returns a list of downconversion tasks

    Tier hierarchy:
    1. 24bit 176.4 ~ 192 kHz
    2. 24bit 44.1 ~ 96 kHz
    3. 16bit 44.1 ~ 48 kHz
    4. mp3 320
    5. mp3 v0

    A WEB release whose files differ in sample rate gets its lossless conversions by tier (tier_plan); one of another
    media gets only the MP3 transcodes: a lossless downconversion has one target rate, and would upsample the files
    below it. `rules` are the tracker's, which may take no conversion whose files differ (None: not known, refused).
    `quiet` leaves out the messages saying so, for a caller that only asks whether there are options.
    `no_lossless` is why the tracker takes no FLAC conversion of this release, if it takes none (uploader.lineage).
    """
    if not track_data:
        return []

    verdicts = _conversion_verdicts(rls_data, track_data, rules, no_lossless)
    if not quiet:
        _say_why_no_lossless(rls_data, track_data, verdicts)

    return [option for option, _reason in verdicts.values() if option is not None]


# Why a tracker whose rules do not say it takes a conversion whose files differ in bit depth or rate gets none.
HYBRID_REFUSED = "the tracker takes no conversion whose files differ in bit depth or sample rate."

Verdict = tuple[dict[str, Any] | None, str | None]


def _say_why_no_lossless(rls_data, track_data, verdicts: dict[str, Verdict]) -> None:
    """Print why a 24-bit release whose files differ in sample rate is offered no lossless conversion (#1289)."""
    rates = sorted({track["sample rate"] for track in track_data.values()})
    if len(rates) < 2 or rls_data["encoding"] != "24bit Lossless":
        return
    if rls_data.get("source") != "WEB":
        listed = ", ".join(f"{rate / 1000:g}" for rate in rates)
        click.secho(f"No lossless downconversion: the files have different sample rates ({listed} kHz).", fg="yellow")
        return
    for kind in ("24bit", "16bit"):
        option, reason = verdicts[kind]
        # Below 176.4 kHz no track is of the 24bit tier, so there is nothing to say about it.
        if option is None and reason and (kind == "16bit" or max(rates) >= 176400):
            click.secho(f"No {kind} conversion: {reason}", fg="yellow")


def _conversion_verdicts(
    rls_data, track_data, rules: TagRules | None = None, no_lossless: str | None = None
) -> dict[str, Verdict]:
    """For each conversion kind, the option this release is offered, or None and the reason it is not.

    The one place the tiers' conditions are written: get_downconversion_options lists the options and
    choose_conversions gives the reasons from it. `no_lossless` refuses the FLACs the release could give.
    """
    lossless = rls_data["encoding"] in ("Lossless", "24bit Lossless")
    verdicts: dict[str, Verdict] = {
        # Tier 1: 24bit 176.4~192 kHz, down to 24bit at a lower rate. Tier 2: 24bit 44.1~96 kHz, down to 16bit.
        kind: _lossless_verdict(kind, rls_data, track_data, rules)
        for kind in ("24bit", "16bit")
    }
    if no_lossless is not None:
        verdicts = {kind: verdict if verdict[0] is None else (None, no_lossless) for kind, verdict in verdicts.items()}
    # Tier 3: any lossless release can be transcoded to MP3
    if lossless:
        verdicts["320"] = ({"name": "MP3 320", "action": "transcode", "encoding": "320"}, None)
        verdicts["V0"] = ({"name": "MP3 V0", "action": "transcode", "encoding": "V0"}, None)
    else:
        verdicts["320"] = verdicts["V0"] = (None, "this release is not lossless.")
    return verdicts


def _lossless_verdict(kind: Kind, rls_data, track_data, rules: TagRules | None) -> Verdict:
    """The 24bit or 16bit FLAC this release is offered, or None and the reason it is not."""
    encoding = rls_data["encoding"]
    if encoding not in ("Lossless", "24bit Lossless"):
        return None, "this release is not lossless."
    if encoding != "24bit Lossless":
        return None, "this release is 16-bit, not 24-bit." if kind == "24bit" else "this release is already 16-bit."
    rates = sorted({track["sample rate"] for track in track_data.values()}) if track_data else []
    if len(rates) > 1 and rls_data.get("source") != "WEB":
        return None, f"the files have different sample rates ({', '.join(f'{rate / 1000:g}' for rate in rates)} kHz)."
    if len(rates) > 1:
        return _tier_verdict(kind, track_data, rules)
    sample_rate = rates[0] if rates else 0
    needed = 176400 if kind == "24bit" else 44100
    if sample_rate < needed:
        return None, f"its sample rate is {sample_rate / 1000:g} kHz; this needs {needed / 1000:g} kHz or more."
    in_48k_family = sample_rate % 48000 == 0
    if kind == "24bit":
        return _downconvert_option(24, 96000 if in_48k_family else 88200), None
    return _downconvert_option(16, 48000 if in_48k_family else 44100), None


def _tier_verdict(kind: Kind, track_data, rules: TagRules | None) -> Verdict:
    """The option of a WEB release whose files differ in sample rate: each track to its tier's target (#1282)."""
    plan = tier_plan(kind, track_data)
    if isinstance(plan, str):
        return None, plan
    if plan.hybrid and not (rules and rules.hybrid_conversions):
        return None, HYBRID_REFUSED
    return {**_downconvert_option(plan.bit_depth, plan.label[1], hybrid=plan.hybrid), "plan": plan}, None


def _downconvert_option(bits: int, rate: int, *, hybrid: bool = False) -> dict[str, Any]:
    """A downconversion task, named by its bit depth and its highest rate, and " (hybrid)" when its files differ."""
    return {
        "name": f"{bits}bit {rate / 1000:.1f} kHz{' (hybrid)' if hybrid else ''}",
        "action": "downconvert",
        "target_bitdepth": bits,
        "target_sample_rate": rate,
    }


def downconversion_format(task: dict[str, Any]) -> tuple[str, str]:
    """Give the format and encoding of the torrent a downconversion task makes."""
    if task["action"] == "transcode":
        return "MP3", {"320": "320", "V0": "V0 (VBR)"}[task["encoding"]]
    return "FLAC", "Lossless" if task["target_bitdepth"] == 16 else "24bit Lossless"


def upload_format(task: dict[str, Any]) -> UploadFormat:
    """The format of the torrent a downconversion task makes, with its sample rate (a hybrid's highest) for a FLAC."""
    return UploadFormat(*downconversion_format(task), task.get("target_sample_rate"))


def conversion_kind(task: dict[str, Any]) -> str:
    """Name a downconversion task by its kind, whatever the release's rates: 24bit, 16bit, 320 or V0."""
    if task["action"] == "transcode":
        return task["encoding"]
    return f"{task['target_bitdepth']}bit"


def wanted_conversions(
    options: list[dict[str, Any]],
    held: set[str] | frozenset[str] = frozenset(),
    conversions: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """The options selected by default: those of a kind in `conversions` (None: upload.conversions) not in `held`."""
    kinds = cfg.upload.conversions if conversions is None else conversions
    return [option for option in options if conversion_kind(option) in kinds and option["name"] not in held]


def _applicable_conversions(options: list[dict[str, Any]], conversions: tuple[str, ...] | None) -> bool:
    """Whether any offered option is of a kind in `conversions` (None: upload.conversions), held or not."""
    kinds = cfg.upload.conversions if conversions is None else conversions
    return any(conversion_kind(option) in kinds for option in options)


def _unavailable_reason(
    kind: str, rls_data, track_data, rules: TagRules | None = None, no_lossless: str | None = None
) -> str:
    """Why a release is offered no conversion of this kind, from the rules get_downconversion_options applies."""
    return _conversion_verdicts(rls_data, track_data, rules, no_lossless)[kind][1] or "this release can't give it."


def _plan_lines(option: dict[str, Any]) -> list[str]:
    """What a conversion by tier does with each track (TierPlan.lines): none for another conversion."""
    plan = option.get("plan")
    return plan.lines() if plan is not None else []


def _with_note(line: str, name: str, notes: Mapping[str, str] | None) -> str:
    """A line about a held conversion, with what its torrent being flagged means for it, if anything (replacing)."""
    return f"{line} {notes[name]}" if notes and name in notes else line


def _card(
    option: dict[str, Any], held: set[str] | frozenset[str], notes: Mapping[str, str] | None = None
) -> interaction.Card | None:
    """The web's card of a conversion option: its plan, a row per reason (its files, then the reason), and the dupe
    risk when the edition holds it."""
    plan = option.get("plan")
    fields = tuple((", ".join(names), reason) for reason, names in plan.groups()) if plan is not None else ()
    risk = "DUPE RISK: this edition already has it"
    if notes and option["name"] in notes:
        risk = _with_note(f"{risk}.", option["name"], notes)
    note = risk if option["name"] in held else None
    return interaction.Card(fields=fields, note=note) if fields or note else None


def _warn_held_conversions(held: set[str] | frozenset[str], notes: Mapping[str, str] | None) -> None:
    for name in sorted(held):
        risk = f"\nDUPE RISK: this edition already has {name}; the site removes exact duplicates."
        click.secho(_with_note(risk, name, notes), fg="red", bold=True)


async def choose_conversions(
    rls_data,
    track_data,
    options: list[dict[str, Any]],
    held: set[str] | frozenset[str] = frozenset(),
    conversions: tuple[str, ...] | None = None,
    *,
    ask_first: bool = True,
    rules: TagRules | None = None,
    no_lossless: str | None = None,
    held_notes: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Choose the conversions to make after an upload to one tracker, asking only what the run leaves open.

    A selection for the run (`conversions`, from --conversions) is final: what it names, minus `held`, is made
    without a question. A selection that names nothing offered (an empty one, or kinds this release cannot give,
    or the same from upload.conversions) makes none, also without a question. Only a run that relies on an
    upload.conversions that names something offered is asked: whether to check the options (unless `ask_first`
    is false: transcodes only), then which. -yyy takes the default choice.

    Args:
        rls_data: The release data the conversions are offered for.
        track_data: The tracks' audio info.
        options: The conversions offered for this upload.
        held: The names of the conversions the edition already holds.
        conversions: The kinds selected for this run (--conversions), or None to follow upload.conversions.
        ask_first: Whether to ask "check downconversion options?" before the choice.
        rules: The tracker's rules, for the conversions it takes.
        no_lossless: Why the tracker takes no FLAC conversion of this release, if so: `options` then has none.
        held_notes: What to add to the warning about a held conversion, by its name (uploader.replacing).
    """
    if not _applicable_conversions(options, conversions):
        kinds = cfg.upload.conversions if conversions is None else conversions
        if kinds:
            click.secho("\nNo conversion made for this upload:", fg="yellow")
            for kind in kinds:
                # One the edition holds is not missed, whatever the tracker makes of ours.
                option = _conversion_verdicts(rls_data, track_data, rules)[kind][0]
                reason = (
                    "this edition already has it."
                    if option is not None and option["name"] in held
                    else _unavailable_reason(kind, rls_data, track_data, rules, no_lossless)
                )
                click.secho(f"  {kind}: {reason}", fg="yellow")
        else:
            click.secho("\nNo conversions selected for this upload.", fg="yellow")
        return []
    # One that is not offered is no dupe risk.
    held = {option["name"] for option in options} & held
    if conversions is not None:
        _warn_held_conversions(held, held_notes)
        return wanted_conversions(options, held, conversions)
    if (
        ask_first
        and not await interaction.assume_defaults()
        and not await interaction.confirm(
            click.style("\nWould you like to check downconversion options?", fg="magenta"),
            default=bool(wanted_conversions(options, held, conversions)),
        )
    ):
        return []
    return await prompt_downconversion_choice(
        rls_data, track_data, held, conversions, rules=rules, no_lossless=no_lossless, held_notes=held_notes
    )


async def prompt_downconversion_choice(
    rls_data,
    track_data,
    held: set[str] | frozenset[str] = frozenset(),
    conversions: tuple[str, ...] | None = None,
    *,
    rules: TagRules | None = None,
    no_lossless: str | None = None,
    held_notes: Mapping[str, str] | None = None,
):
    """
    Prompt user to select downconversion formats.
    Returns a list of selected task dictionaries.
    Options named in `held` are already in the edition: they are flagged as a dupe risk and left out
    of the default choice and of -yyy, but can still be picked by number.
    `conversions` (None: upload.conversions) names the kinds selected by default and made with -yyy:
    every option is still listed, and any can be picked by number.
    `rules` are the tracker's, for the conversions it takes. `no_lossless` is why it takes no FLAC one, if so.
    `held_notes` adds to the warning about a held conversion, by its name.
    """
    options = get_downconversion_options(rls_data, track_data, rules=rules, no_lossless=no_lossless)

    if not options:
        return []

    _warn_held_conversions(held, held_notes)
    wanted = wanted_conversions(options, held, conversions)
    if await interaction.assume_defaults():
        return wanted

    click.secho("\nDownconversion Options", fg="cyan", bold=True)

    # Get current format info for display
    encoding = rls_data["encoding"]
    if track_data:
        sample_rate = next(iter(track_data.values()))["sample rate"]
        current_format = f"{encoding}"
        if encoding == "24bit Lossless" or encoding == "Lossless":
            current_format += f" ({sample_rate / 1000:.1f} kHz)"
    else:
        current_format = encoding

    click.secho(f"Current format: {current_format}", fg="yellow")
    kinds = cfg.upload.conversions if conversions is None else conversions
    if left_out := [option["name"] for option in options if conversion_kind(option) not in kinds]:
        click.secho(f"Not selected by default (upload.conversions / --conversions): {', '.join(left_out)}", fg="yellow")
    click.secho("Available downconversion formats:", fg="green")

    for i, option in enumerate(options, 1):
        click.secho(f"  {i}. {option['name']}", fg="white")
        for line in _plan_lines(option):
            click.secho(f"       {line}", fg="white")

    click.secho("  0. Skip downconversion", fg="white")
    click.secho("  *. All formats", fg="white")
    if len(wanted) == len(options):
        default = "*"
    else:
        default = " ".join(str(i) for i, option in enumerate(options, 1) if option in wanted) or "0"

    selected_tasks = []

    while True:
        try:
            choices = await interaction.prompt(
                click.style(
                    '\nSelect formats to convert (space-separated list of IDs, "0" for none, "*" for all)', fg="magenta"
                ),
                default=default,
                options=interaction.Options(
                    (
                        *(
                            interaction.Option(
                                str(i),
                                option["name"],
                                card=_card(option, held, held_notes),
                            )
                            for i, option in enumerate(options, 1)
                        ),
                        interaction.Option("*", "All formats", alone=True),
                        interaction.Option("0", "None", alone=True),
                    ),
                    several=True,
                ),
            )

            if choices.strip() == "0":
                break

            if choices.strip() == "*":
                selected_tasks = options
                break

            # Parse choices - now using space separation
            choice_nums = [int(word) for word in choices.split()]

            # Validate choices
            invalid_choices = [x for x in choice_nums if x < 1 or x > len(options)]
            if invalid_choices:
                click.secho(
                    f"Invalid choices: {invalid_choices}. Please enter numbers between 1-{len(options)}.", fg="red"
                )
                continue

            # Get selected tasks
            selected_tasks = [options[i - 1] for i in choice_nums]

            # Confirm selection
            if selected_tasks:
                display_names = [task["name"] for task in selected_tasks]
                click.secho(f"\nSelected formats: {', '.join(display_names)}", fg="green")
                if await interaction.confirm(click.style("Confirm selection?", fg="magenta"), default=True):
                    break
            else:
                break

        except (ValueError, IndexError):
            click.secho("Invalid input format, please enter numeric options", fg="red")
            continue

    return selected_tasks
