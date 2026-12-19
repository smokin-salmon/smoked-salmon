"""Each track's target in a 16-bit or 24-bit conversion, by sample-rate tier (#1282).

The tiers are 44.1/48, 88.2/96 and 176.4/192 kHz. A track only goes down a tier, never within one and never up, so a
conversion of a release whose files differ in rate keeps what the store delivered at the tier it goes to. tier_plan
decides every track, with its reason; the uploader offers what it gives and the converter applies it.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

from salmon.converter.downconverting import BitDepth

Kind = Literal["16bit", "24bit"]

# The two rates of each tier, the 44.1 kHz family's first.
TIERS = ((44100, 48000), (88200, 96000), (176400, 192000))
# The rates the tiers name, and those above them a track goes down from. One between them (64 kHz, say) is in no tier.
NAMED_RATES = frozenset({*(rate for tier in TIERS for rate in tier), 352800, 384000, 705600, 768000})


class TrackTarget(NamedTuple):
    rate: int | None  # The rate the track is converted to, at the plan's bit depth; None: copied as it is
    reason: str


@dataclass(frozen=True)
class TierPlan:
    """What a conversion does with each track of a release."""

    bit_depth: BitDepth
    targets: Mapping[str, TrackTarget]  # By file, as gather_audio_info names them
    output: Mapping[str, tuple[int, int]]  # Each file's (bit depth, sample rate) once converted

    @property
    def hybrid(self) -> bool:
        """Whether the converted files do not all share one bit depth and sample rate."""
        return len(set(self.output.values())) > 1

    @property
    def label(self) -> tuple[int, int]:
        """The conversion's highest bit depth and highest sample rate: what it is named and labelled by."""
        return max(bits for bits, _rate in self.output.values()), max(rate for _bits, rate in self.output.values())

    @property
    def rates(self) -> tuple[int, ...]:
        """The rates the converted files go to, lowest first."""
        return tuple(sorted({target.rate for target in self.targets.values() if target.rate is not None}))

    def file_targets(self) -> dict[str, int | None]:
        """Each file's target rate, None for a file copied as it is."""
        return {name: target.rate for name, target in self.targets.items()}

    def groups(self) -> list[tuple[str, list[str]]]:
        """Each reason and its files, in the order of their first file; none when all share one."""
        groups: dict[str, list[str]] = {}
        for name in sorted(self.targets):
            groups.setdefault(self.targets[name].reason, []).append(name)
        return list(groups.items()) if len(groups) > 1 else []

    def lines(self) -> list[str]:
        """One line per reason, naming its files (see groups)."""
        return [f"{reason}: {', '.join(names)}" for reason, names in self.groups()]


def tier_plan(kind: Kind, audio_info: Mapping[str, Mapping[str, Any]]) -> TierPlan | str:
    """What a 16-bit (target tier 44.1/48) or 24-bit (target tier 88.2/96) conversion does with each track, or the
    reason none is offered.

    16-bit tracks are copied. In a 16-bit conversion every other track goes to 16-bit, keeping its rate at the
    target tier; in a 24-bit one, tracks at or below the target tier are copied. Tracks above it go down to it.
    """
    tracks = {name: (info["precision"], info["sample rate"]) for name, info in audio_info.items()}
    if refusal := _refusal(kind, tracks):
        return refusal
    target_tier = 0 if kind == "16bit" else 1
    bit_depth: BitDepth = 16 if kind == "16bit" else 24
    going_down = {name: rate for name, (bits, rate) in tracks.items() if bits != 16 and _tier(rate) > target_tier}
    down = _down_targets(target_tier, {rate for _bits, rate in tracks.values()}, going_down)
    targets: dict[str, TrackTarget] = {}
    output: dict[str, tuple[int, int]] = {}
    for name, (bits, rate) in tracks.items():
        target = targets[name] = down.get(name) or _staying(kind, target_tier, bits, rate)
        output[name] = (bits, rate) if target.rate is None else (bit_depth, target.rate)
    return TierPlan(bit_depth, targets, output)


def _staying(kind: Kind, target_tier: int, bits: int, rate: int) -> TrackTarget:
    """The target of a track that does not go down a tier."""
    if bits == 16:
        return TrackTarget(None, "16-bit, left as it is")
    if kind == "16bit":
        return TrackTarget(rate, f"at {_khz(rate)} kHz, to 16-bit at the same rate")
    if _tier(rate) == target_tier:
        return TrackTarget(None, f"already at {_khz(rate)} kHz, left as it is")
    return TrackTarget(None, "below the 88.2/96 kHz tier, left as it is")


def _refusal(kind: Kind, tracks: Mapping[str, tuple[int, int]]) -> str | None:
    """Why the conversion is not offered for these (bit depth, rate) tracks, or None."""
    rates = {rate for _bits, rate in tracks.values()}
    high_res = [rate for bits, rate in tracks.values() if bits != 16]
    if kind == "16bit" and not high_res:
        return "this release is already 16-bit."
    if above := [rate for bits, rate in tracks.values() if bits == 16 and rate > 48000]:
        return f"a 16-bit track is at {_khz(max(above))} kHz, above 48 kHz; it could not be left as it is."
    needed = 44100 if kind == "16bit" else 176400
    if len(rates) == 1:
        (rate,) = rates
        if rate < needed:
            return f"its sample rate is {_khz(rate)} kHz; this needs {_khz(needed)} kHz or more."
        return None
    if unnamed := sorted(rate for rate in rates if rate >= 44100 and rate not in NAMED_RATES):
        return f"a track is at {_khz(unnamed[0])} kHz, a rate no tier names."
    if kind == "24bit" and max(rates) < needed:
        return "no track is at 176.4 kHz or more."
    if kind == "16bit" and (below := [rate for rate in high_res if rate < needed]):
        return f"a 24-bit track is at {_khz(min(below))} kHz; a 16-bit FLAC needs 44.1 kHz or more."
    return None


def _down_targets(tier: int, rates: set[int], going_down: Mapping[str, int]) -> dict[str, TrackTarget]:
    """The target of each track going down to the tier, by the rates the release has (any bit depth)."""
    if not going_down:
        return {}
    low, high = TIERS[tier]
    tier_name = f"{_khz(low)}/{_khz(high)}"
    present = [rate for rate in (low, high) if rate in rates]
    if len(present) == 1:
        why, choose = f"the {tier_name} kHz tier's only rate in this release", lambda _rate: present[0]
    elif present:
        why, choose = f"its own family's rate in the {tier_name} kHz tier", lambda rate: _in_family(rate, low, high)
    else:
        families = Counter(_family(rate) for rate in going_down.values())
        tied = families[44100] == families[48000]
        family = _family(max(going_down.values())) if tied else families.most_common(1)[0][0]
        target = high if family == 48000 else low
        tie = "the family of the highest rate, as many tracks going down are in each"
        why, choose = (tie if tied else "the family most of the tracks going down are in"), lambda _rate: target
    return {
        name: TrackTarget(choose(rate), f"{_khz(rate)} kHz to {_khz(choose(rate))} kHz, {why}")
        for name, rate in going_down.items()
    }


def _tier(rate: int) -> int:
    """The tier a rate is in: -1 below 44.1 kHz, then 0 to 2 for TIERS, 3 above 192 kHz."""
    return sum(rate >= bound for bound in (44100, 88200, 176400, 352800)) - 1


def _family(rate: int) -> int:
    """44100 or 48000: the family a rate belongs to (one not a multiple of 48 kHz goes with 44.1, as today)."""
    return 48000 if rate % 48000 == 0 else 44100


def _in_family(rate: int, low: int, high: int) -> int:
    return high if _family(rate) == 48000 else low


def _khz(rate: int) -> str:
    return f"{rate / 1000:g}"
