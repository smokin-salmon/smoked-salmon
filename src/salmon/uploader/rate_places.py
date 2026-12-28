"""Which of an edition's two places a 24-bit FLAC takes, by its sample rate (#1300).

On RED and OPS (TagRules.splits_24bit_by_rate) an edition holds one 24-bit FLAC at up to 96 kHz, the lower place, and
one at 176.4 or 192 kHz, the upper one. The sites file both as "24bit Lossless" and their API gives no sample rate:
read_place reads it from what the torrent says of itself. A wrong place would let a duplicate up, so it decides only
what that text settles, and gives its reason; the callers count an unknown place as held, or ask (rate_question).
"""

import html
import re
from collections.abc import Iterator, Mapping
from typing import Any, Literal, NamedTuple

from salmon.trackers.base import TagRules

Place = Literal["lower", "upper"]

_PLACES: dict[int, Place] = {
    44100: "lower",
    48000: "lower",
    88200: "lower",
    96000: "lower",
    176400: "upper",
    192000: "upper",
}


PLACE_NAMES: dict[Place, str] = {"lower": "96 kHz or below", "upper": "176.4 or 192 kHz"}


def place_of_rate(rate: int | None) -> Place | None:
    """The place of a 24-bit FLAC at this rate (Hz); None for a rate no place names."""
    return _PLACES.get(rate or 0)


class Reading(NamedTuple):
    """What a listed torrent says of its sample rate."""

    place: Place | None  # None: it can't be told
    rate: int | None  # In Hz, when only one is named in that place
    reason: str


class UploadFormat(NamedTuple):
    """A format we would upload: as the site files it, and the rate of its files (the highest), when known."""

    format: str
    encoding: str
    sample_rate: int | None = None


def at_rate(
    release: Mapping[str, Any],
    audio_info: Mapping[str, Mapping[str, Any]],
    given_files: dict[str, int] | None = None,
) -> dict[str, Any]:
    """The release with the highest rate of its files as sample_rate, for the checks of what an edition holds, and with
    the audio files the user gave (given_files.given_audio_files): a held torrent that lists the same is at that rate.
    None when they are no longer the files the rate was read from (given_files.still_as_given).

    Added where the release is handed to a check, not kept in its metadata: the manual metadata editor shows that as
    JSON, where a rate could be changed or dropped.
    """
    rates = [rate for info in audio_info.values() if (rate := info.get("sample rate"))]
    return {**release, "sample_rate": max(rates, default=None), "given_files": given_files}


def own_format(release: Mapping[str, Any]) -> UploadFormat:
    """The format of the release itself, with its sample rate when it has one (at_rate)."""
    return UploadFormat(release.get("format") or "", release.get("encoding") or "", release.get("sample_rate"))


def our_place(release: Mapping[str, Any], rules: TagRules | None) -> Place | None:
    """The place our release (see at_rate) takes in an edition; None when its rate makes no difference there: not a
    24-bit FLAC, a rate not known or that no place names, or a tracker without the two places."""
    if rules is None or not rules.splits_24bit_by_rate:
        return None
    if (release.get("format"), release.get("encoding")) != ("FLAC", "24bit Lossless"):
        return None
    return place_of_rate(release.get("sample_rate"))


# Media whose better rate in the same place takes it, and only when both rates are of that place (#1299).
_BETTER_IN_PLACE = {(88200, 96000): ("Vinyl", "Cassette"), (176400, 192000): ("Vinyl",)}


def could_replace(ours: int, held: int | None, media: str | None) -> bool:
    """Whether our rate could replace the one held in the same place. Not said of a soundboard: only an analog one's
    could, and nothing says which it is."""
    if held in (44100, 48000) and ours in (88200, 96000):
        return True
    return media in _BETTER_IN_PLACE.get((held or 0, ours), ())


def shown_rate(torrent: Mapping[str, Any], place: Place) -> str:
    """The rate read for the torrent, or its place's rates when it named none or several of them."""
    rate = read_place(torrent).rate
    return f"{rate / 1000:g} kHz" if rate else PLACE_NAMES[place]


def rate_note(torrent: Mapping[str, Any], release: Mapping[str, Any], rules: TagRules | None) -> str:
    """What to add after a torrent named as holding our release's format: its rate, and whether ours could replace it,
    or why it counts although its rate is not known. "" when rates make no difference."""
    if our_place(release, rules) is None:
        return ""
    place, rate, reason = read_place(torrent)
    if place is None:
        return f", which counts as the same format: {reason}"
    note = f", at {shown_rate(torrent, place)}"
    if not could_replace(release["sample_rate"], rate, media := torrent.get("media")):
        return note
    official = " if the store sells it so" if media == "WEB" else ""
    return f"{note} (yours could replace it{official}; salmon doesn't do that)"


# Not a field of any tracker's: the reading the user, or their own files, gave of a torrent.
_SETTLED = "salmon: settled rate"


def settled(torrent: dict[str, Any], place: Place | None, reason: str) -> dict[str, Any]:
    """A copy of the torrent whose place is this one, whatever its text says; None: asked, and still not known."""
    return {**torrent, _SETTLED: Reading(place, None, reason)}


def is_settled(torrent: Mapping[str, Any]) -> bool:
    return _SETTLED in torrent


# 44.1, 88.2 and 176.4 are also written 44, 88 and 176.
_RATE = r"(?P<rate>44(?:[.,]1)?|48|88(?:[.,]2)?|96|176(?:[.,]4)?|192)(?:[.,]0(?!\d))?(?![.,]?\d)(?!\s*kb)"
_SHORT = {"44": 44100, "88": 88200, "176": 176400}
_DASH = "\u2010-\u2015"
_BIT = rf"(?P<bit>\s*[-{_DASH}]?\s*(?:bits?|b)(?![a-z]))?"
_SEPARATOR = rf"(?P<sep>\s*[-{_DASH}/_,|:@]?\s*)"
_UNIT = r"(?P<unit>\s*khz)?"
# "24/96", "24bit 96kHz"; not the end of a date (12/24/96).
_DEPTH_THEN_RATE = re.compile(
    rf"(?<!\d)(?<!\d[/.-])(?P<depth>16|24|32){_BIT}(?:\s*float)?{_SEPARATOR}{_RATE}{_UNIT}", re.IGNORECASE
)
_RATE_THEN_DEPTH = re.compile(rf"(?<![\d.,]){_RATE}{_UNIT}{_SEPARATOR}(?P<depth>16|24|32){_BIT}(?!\d)", re.IGNORECASE)
# "96 kHz", "96-kHz", "96k", "96 k"; not "48 kids".
_RATE_ALONE = re.compile(rf"(?<![\d.,]){_RATE}(?:k|[\s{_DASH}-]khz|[ {_DASH}-]k(?![a-z]))", re.IGNORECASE)
# With no unit, the next step of a lineage: "24/192 > 96"; not "SNR > 96 dB". After "to" or "at", only
# where the words before speak of a conversion (_mentions): "Downsampled to 96", not "limited to 96 copies".
_BARE_RATE = rf"{_RATE}(?![a-z]|\s?%|\s?(?:db|[mg]i?b)\b)"
_RATE_AFTER_AN_ARROW = re.compile(rf"(?:(?<=[>\u2192])|(?<=[>\u2192]\s)){_BARE_RATE}", re.IGNORECASE)
_RATE_AFTER_TO = re.compile(rf"(?<=\b(?:to|at)\s){_BARE_RATE}", re.IGNORECASE)
# "24/192 to 96" speaks of one by itself.
_FROM_A_HIGHER_RATE = re.compile(r"(?<!\d)(?:176(?:[.,]4)?|192)(?:\s?k(?:hz)?)?\sto\s$", re.IGNORECASE)
# Nothing after it that it could be a number of, where what is before leads to a rate: "Output: 96", "Sample rate: 96",
# "Audition @ 96 > FLAC".
_RATE_AT_THE_END = re.compile(rf"(?<![\d.,/-]){_RATE}(?=\s?(?:$|[.,;)\]>\u2192]|[-=]+>))", re.MULTILINE)
# "96000", "96.000", and with its unit "96 000 Hz": without one that is any count, or part of a longer number.
_RATE_IN_HZ = re.compile(
    r"(?<![\d.,])((?:44[.,\s]?1|48[.,\s]?0|88[.,\s]?2|96[.,\s]?0|176[.,\s]?4|192[.,\s]?0)00)(?!\d)"
    r"(?:(?<!\s\d\d\d)|(?=\s?hz))",
    re.IGNORECASE,
)
# A pair of numbers that may name a rate: enough to doubt another, where a date or a track range is let through.
_LOOSE_PAIR = re.compile(rf"(?<!\d)(?:16|24|32)[-{_DASH}/_]{_RATE}", re.IGNORECASE)
_LOOSE_PAIR_REVERSED = re.compile(rf"(?<![\d.,])(?<!\d[/.-]){_RATE}[-{_DASH}/_](?:16|24|32)(?!\d)")
# "FLAC 2496"; not "2496 kbps", nor in a checksum.
_RUN_TOGETHER = re.compile(
    r"(?<![a-z\d.,])24(?P<rate>96|176|192)(?![a-z\d]|[.,]\d|\s?(?:kb|[mg]i?b\b|bytes))", re.IGNORECASE
)

# What a description says when the rate it names may be that of what the torrent was made from.
_SPEAKS_OF_A_SOURCE = re.compile(
    r"(?:down|up|re)-?\s?sampl|convert|conversion|\bsrc\b|\bsox\b|r8brain|dither"
    r"|\bsources?\b|\boriginal|\bfrom\b|\bmasters?\b|\b(?:re)?master(?:ed|ing)\b"
    r"|\b(?:captur|record|transferr?|digiti[sz])(?:e|ed|ing)?\b",
    re.IGNORECASE,
)

# The same of a name, where "from", "original" and "source" are also any album's words.
_NAMES_A_SOURCE = re.compile(
    r"(?:down|up|re)-?\s?sampl|convert|conversion|\bsrc\b|\bsox\b|r8brain|dither|\bsources?\s*:"
    r"|\bfrom\s+(?:(?:the|an?|original)\s+)*(?:24|32|176|192)(?!\d)",
    re.IGNORECASE,
)

_SAMPLE_RATE = r"sampl(?:e|ing)[\s-]?(?:rate|frequency)"
# "SRC" (also "SRCed", "SSRC"; it may stand for a source; not "ISRC"), a tool that does nothing else, and in one
# sentence a sample rate and a word for changing it: "Sample rate / bit depth conversion", "Lowered the sample rate";
# not "A/D converter" or "Noise reduction" beside it.
_CHANGES = r"\b(?:conver(?!t[eo]r)|chang|reduc(?!tion)|lower|halv)"
_NEAR = r"(?:[^.\n]|\.(?=\d)){0,40}?"
_RATE_CONVERTED = (
    r"\bs?src|r8brain|\brate[\s-]?(?:conver|reduc)"
    rf"|\b{_SAMPLE_RATE}{_NEAR}{_CHANGES}|{_CHANGES}{_NEAR}\b{_SAMPLE_RATE}"
)
# Said anywhere in a name, that the files were converted: its rate may be left from what they were made of.
_CONVERTED = re.compile(
    rf"(?:down|up|re)-?\s?sampl|(?:down|up)-?\s?conver|\bconverted\b|\bsox\b|dither|{_RATE_CONVERTED}", re.IGNORECASE
)
_UPSAMPLED = re.compile(r"\bup-?\s?(?:sampl|conver)", re.IGNORECASE)
_DOWNSAMPLED = re.compile(r"\bdown-?\s?(?:sampl|conver)", re.IGNORECASE)
# What leads to the rate of a source: "Remastered from the", "Source:", "Conversion of"; within the same words also
# "Resampled from WEB", not "Converted from DSD to". Before a bracket "from" alone may end an album's title.
_CONVERSION = r"\b(?:(?:re|up|down)-?\s?sampl(?:ed|ing)|(?:(?:up|down)-?\s?)?conver(?:ted|ting|sion)|src)"
_MADE = rf"(?:{_CONVERSION}|\b(?:made|taken|sourced|ripped|rips?|(?:re)?mastered|transfer(?:red|s)?))"
_FILLERS = r"\s*(?:(?:the|an?|original)\s+)*$"
_JUST_BEFORE_A_SOURCES_RATE = re.compile(rf"(?:\bfrom|{_CONVERSION}\s+of|\bsources?\s*:){_FILLERS}", re.IGNORECASE)
_JUST_BEFORE_A_SOURCES_BRACKET = re.compile(
    rf"(?:{_MADE}\s+from|{_CONVERSION}\s+of|\bsources?\s*:){_FILLERS}", re.IGNORECASE
)
# In an edition title, "Source: WEB" up to the rate: not past a new label ("Format:"), an arrow or "to" ("reel to reel"
# aside).
_SOURCE_LABEL = re.compile(r"\bsources?\s*:(?!.*(?:(?<!\breel[\s-])\bto\b|\w\s*:|[>\u2192]))", re.IGNORECASE)
_CONVERSION_FROM = re.compile(rf"{_CONVERSION}\s+(?:from|of)\b(?!.*\bto\b)[^\])}}]*$", re.IGNORECASE)
# Said in a description, that the files were taken down from a higher rate (_may_be_from_before); not right before the
# rate they were taken to ("Resampled to 24/192"), which is theirs, nor "Converted from 24-bit WAV". "Not downsampled"
# counts too: what a "no" is said of can't be told ("No EQ and downsampled", "Not downsampled with SoX but with RX").
_HIGHER_RATE = r"(?:(?:24|32)[^\d\n]{1,6})?(?:176(?:400)?|192(?:000)?)(?!\d)"
_TAKEN_DOWN = re.compile(
    rf"(?:\b(?:down|re)-?\s?sampl|\bdown-?\s?conver|{_RATE_CONVERTED})"
    rf"(?![a-z]*(?:\sfrom(?:\s(?:[\d.,/-]|k?hz|bits?|float|dxd|dsd)+){{1,4}})?\sto\s{_HIGHER_RATE})"
    # "Converted with SoX", "Conversion: RX"; not the MP3s' "bitrate conversion".
    r"|(?<!\bbitrate\s)\bconver(?:ted|sion)(?:\s?:|\s(?:with|using|in|by|via)\b)"
    # "Made from my 24/192 rip".
    rf"|\b(?:conver(?:ted|sion)|transcoded|made|created|derived)\s(?:from|of)\b{_NEAR}(?<!\d){_HIGHER_RATE}",
    re.IGNORECASE,
)
_WHOLE_BRACKET = re.compile(r"\([^()]*\)|\[[^][]*\]|\{[^{}]*\}")

# In a description, what says right beside a rate that it is the files': "Output: 192 kHz", "Upsampled to 192 kHz",
# "These files are at 192 kHz", "Sample rate: 192 kHz"; not "The source files are 192 kHz", nor "ADC output captured at
# 192 kHz".
_SAID_OF_THE_FILES = (
    r"\boutput(?:\s(?:format|(?:sample\s)?rate))?"
    r"|(?:^|[.;,(]|\b(?:these|this|the))\s*(?:files?|torrent|upload|version|release)\s(?:is|are)"
)
_UP_TO_THE_RATE = (
    rf"[\s:=|{_DASH}-]{{0,4}}(?:(?:is|are|at|in)\s)?"
    r"(?:(?:16|24|32)[\s-]?(?:bits?|b)?(?:\sfloat)?\s?[/,@-]?\s?(?:at\s)?)?$"
)
_LEADS_TO_THE_FILES_RATE = re.compile(
    rf"(?:{_SAID_OF_THE_FILES}|\bnow|(?<!\bup\s)\bto){_UP_TO_THE_RATE}", re.IGNORECASE
)
# A label of the files' too, unless its sentence speaks of the capture before it: "ADC: RME ADI-2, sample rate 192 kHz".
_LABELS_A_RATE = re.compile(
    rf"\b(?:{_SAMPLE_RATE}|format|resolution)(?:[\s:]{{1,3}}flac,?)?{_UP_TO_THE_RATE}", re.IGNORECASE
)
_SPEAKS_OF_THE_CAPTURE = re.compile(
    r"\b(?:adc|a/d|captur|record|transfer|digiti[sz]|lineage|sources?\b|original)", re.IGNORECASE
)
_LEADS_TO_A_BARE_RATE = re.compile(rf"(?:{_SAID_OF_THE_FILES}|\b{_SAMPLE_RATE}|@){_UP_TO_THE_RATE}", re.IGNORECASE)
_ENDS_THE_FILES_RATE = re.compile(r"^\s?(?:hz\s)?output\b", re.IGNORECASE)
# More than such words take: a description can be long, and is searched once for each rate in it.
_BESIDE = 80

# In a name, the part that gives the format: "[WEB FLAC 24-96]", "[24-96]", "WEB FLAC 24-96"; not "Nos. 24-48".
_FORMAT_WORD = r"(?:flac|web|vinyl|lp|cassette|tape|sacd|dvd|dvd-?a|blu-?ray|hi-?res|lossless)"
_NAMES_A_FORMAT = re.compile(rf"\b{_FORMAT_WORD}\b", re.IGNORECASE)
_FORMAT_BEFORE = re.compile(rf"\b{_FORMAT_WORD}[\s._-]*$", re.IGNORECASE)
_FORMAT_AFTER = re.compile(rf"^[\s._-]*{_FORMAT_WORD}\b", re.IGNORECASE)

# Up to the next image: one never closed would be looked through to the end of the text, for each there is.
_IMAGE = re.compile(r"\[img[^][]*\](?:(?!\[img).)*?\[/img\]", re.IGNORECASE | re.DOTALL)
_BBCODE = re.compile(r"\[/?[a-z*]+(?:=[^\]]*)?\]", re.IGNORECASE)
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_BLANKS = re.compile(r"\s+")
_NUMERIC_ENTITY = re.compile(r"&#(\d+);?")
# A folder name and an edition title are together shorter than this. Their patterns read the whole line for each rate.
_LONGEST_NAMES = 1000

# What salmon's torrent description template writes, once its BBCode is gone (an icon leaves the space after it).
_SALMON_FOOTER = "Uploaded with smoked-salmon"
_KHZ = r"\d{1,3}(?:\.\d{1,3})?"
_SALMON_LINE = re.compile(rf"^ ?(?:Encode Specifics: )?24 bit ({_KHZ}(?: / {_KHZ})*) kHz$", re.MULTILINE)
_SALMON_TRACK = re.compile(rf"\(\d+:\d\d\)(?: \[[\d.]+kbps\])? \[\d+ bit / ({_KHZ}) kHz\]$", re.MULTILINE)


def _short_entity(entity: re.Match[str]) -> str:
    """A numeric entity without its padding, or a space for one past any character's: html.unescape raises on one with
    more digits than Python makes a number of."""
    digits = entity[1].lstrip("0") or "0"
    return f"&#{digits};" if len(digits) < 9 else " "


def _plain(text: Any) -> str:
    """A text of the site's without its HTML entities, BBCode, images and links; "" for one that is no text.

    A run of blanks becomes one space or line break: the patterns take blanks in several places in a row, and would try
    every way of sharing a long run between them.
    """
    if not isinstance(text, str):
        return ""
    text = _IMAGE.sub("", html.unescape(_NUMERIC_ENTITY.sub(_short_entity, text)))
    # No tag ends after the last bracket, and each left open there would be read to the end of the text.
    tags_end = text.rfind("]") + 1
    text = _URL.sub(" ", _BBCODE.sub("", text[:tags_end]) + text[tags_end:])
    return _BLANKS.sub(lambda blanks: "\n" if "\n" in blanks[0] else " ", text)


def _hz(khz: str) -> int:
    return _SHORT.get(khz) or round(float(khz.replace(",", ".")) * 1000)


def _line_around(match: re.Match[str]) -> tuple[str, str]:
    """The text before and after a match in its line."""
    line_start = match.string.rfind("\n", 0, match.start()) + 1
    line_end = match.string.find("\n", match.end())
    return match.string[line_start : match.start()], match.string[match.end() : line_end if line_end >= 0 else None]


def _beside(match: re.Match[str]) -> tuple[str, str]:
    """The _BESIDE characters before and after a match, at most, in its line."""
    before = match.string[max(0, match.start() - _BESIDE) : match.start()].rpartition("\n")[2]
    return before, match.string[match.end() : match.end() + _BESIDE].partition("\n")[0]


def _around(match: re.Match[str]) -> tuple[str, str, bool]:
    """The text before and after a match in a name: in its bracket when it is in one (True), else in its line."""
    before, after = _line_around(match)
    opened = max(before.rfind(bracket) for bracket in "[({")
    if opened > max(before.rfind(bracket) for bracket in "])}"):
        return before[opened + 1 :], re.split(r"[])}]", after, maxsplit=1)[0], True
    return before, after, False


def _without_brackets(text: str) -> str:
    """A text with a space for each of its brackets, those inside another included, so the words around stay apart."""
    while (shorter := _WHOLE_BRACKET.sub(" ", text)) != text:
        text = shorter
    return text


def _in_the_format_part(match: re.Match[str]) -> bool:
    """Whether a bare pair of numbers in a name ("24-96") is where the name gives its format, not a range of numbers:
    all of the name, or of a bracket; in a bracket with a format's word; or beside one."""
    before, after, bracketed = _around(match)
    if not before.strip() and not after.strip():
        return True
    if bracketed:
        return bool(_NAMES_A_FORMAT.search(f"{before} {after}"))
    return bool(_FORMAT_BEFORE.search(before) or _FORMAT_AFTER.search(after))


def _is_a_sources(match: re.Match[str]) -> bool:
    """Whether the words that lead to a rate in a name say it is a source's: those before it, or, when it starts a
    bracket, right before that ("Resampled from (24bit/96kHz)", not "Converted from vinyl [24-96]")."""
    before, _after, bracketed = _around(match)
    starts_a_bracket = bracketed and not before.strip()
    if starts_a_bracket:
        before = _line_around(match)[0].rstrip()[:-1]
    if "\n" in match.string[: match.start()]:
        # In the edition title (read_place puts it under the folder name) a bracket is part of what is said, as in
        # "Resampled from WEB (2020) 24/96". In the folder name, the year's or the format's ends the album's title.
        before = _without_brackets(before)
        if _SOURCE_LABEL.search(before) or _CONVERSION_FROM.search(before):
            return True
    if starts_a_bracket:
        return bool(_JUST_BEFORE_A_SOURCES_BRACKET.search(before))
    return bool(_JUST_BEFORE_A_SOURCES_RATE.search(before) or _CONVERSION_FROM.search(before))


def _may_be_its_sources(mentions: list[re.Match[str]]) -> bool:
    """Whether the rate a name gives, once or more, may be that of what the torrent was made from, and not its own.

    A lower rate may when every mention is said to be the source's, as the files may have been upsampled, or when one
    says they were; not when they were downsampled, as the torrent's is then no higher. A higher one may by the words
    around a mention ("Transfer from 24bit/192kHz", not the album "Conversion [24-192]"), or when any part of the names
    says the files were converted.
    """
    phrases = [f"{before}{match[0]}{after}" for match in mentions for before, after, _ in [_around(match)]]
    if any(place_of_rate(_hz(match["rate"])) == "upper" for match in mentions):
        said = any(map(_NAMES_A_SOURCE.search, phrases)) or any(map(_is_a_sources, mentions))
        return said or any(_CONVERTED.search(match.string) for match in mentions)
    if any(map(_UPSAMPLED.search, phrases)):
        return True
    downsampled = any(_DOWNSAMPLED.search("".join(_line_around(match))) for match in mentions)
    return bool(mentions) and all(map(_is_a_sources, mentions)) and not downsampled


def _may_be_from_before(place: Place | None, description: str) -> bool:
    """Whether the rate a torrent gives may be from before its files were taken down, as its description says they were.

    A higher one may: the folder kept its name, or the description quotes salmon's of the source. A lower one is what
    they were taken to.
    """
    return place == "upper" and bool(_TAKEN_DOWN.search(description))


def _says_its_rate(match: re.Match[str], *, in_name: bool) -> bool:
    """Whether a bit depth and a number are written as a torrent's own format.

    A name (the folder's, the edition's) is short and about the files, but may hold a range of numbers. A description
    also has track numbers ("24 - 48 Hours", "24-bit, 48 tracks", "24/48"), so it takes a unit, or a slash and a rate
    that is hardly anything else.
    """
    if match["depth"] != "24":
        return False
    sep = match["sep"]
    tight = bool(sep) and not any(char.isspace() for char in sep)
    if match["unit"]:
        return bool(match["bit"]) or tight or match.re is _DEPTH_THEN_RATE
    if match["bit"]:
        return tight or in_name
    if not tight or match.re is not _DEPTH_THEN_RATE:
        return False
    return _in_the_format_part(match) if in_name else sep == "/" and match["rate"] not in (*_SHORT, "48")


def _own_rates(text: str, *, in_name: bool) -> Iterator[tuple[int, re.Match[str]]]:
    """The rates a text gives with their bit depth, which may be the torrent's own, and where."""
    for pattern in (_DEPTH_THEN_RATE, _RATE_THEN_DEPTH):
        for match in pattern.finditer(text):
            if _says_its_rate(match, in_name=in_name):
                yield _hz(match["rate"]), match


def _mentions(text: str) -> Iterator[tuple[int, re.Match[str]]]:
    """Every rate a text may name, its source's or the audio's reach included, and where."""
    for pattern in (_RATE_ALONE, _RATE_AFTER_AN_ARROW, _LOOSE_PAIR, _LOOSE_PAIR_REVERSED, _RUN_TOGETHER):
        yield from ((_hz(match["rate"]), match) for match in pattern.finditer(text))
    for pattern, lead in (
        (_RATE_AFTER_TO, _CONVERTED),
        (_RATE_AFTER_TO, _FROM_A_HIGHER_RATE),
        (_RATE_AT_THE_END, _LEADS_TO_A_BARE_RATE),
    ):
        yield from ((_hz(m["rate"]), m) for m in pattern.finditer(text) if lead.search(_beside(m)[0]))
    for pattern in (_DEPTH_THEN_RATE, _RATE_THEN_DEPTH):
        yield from ((_hz(m["rate"]), m) for m in pattern.finditer(text) if m["bit"] or m["unit"])
    yield from ((int(re.sub(r"\D", "", match[1])), match) for match in _RATE_IN_HZ.finditer(text))


def _named_rates(text: str) -> set[int]:
    return {rate for rate, _match in _mentions(text)}


def _is_the_files(match: re.Match[str]) -> bool:
    """Whether a description says, right beside a rate, that it is that of the torrent's files."""
    before, after = _beside(match)
    if _LEADS_TO_THE_FILES_RATE.search(before) or _ENDS_THE_FILES_RATE.search(after):
        return True
    return bool(_LABELS_A_RATE.search(before)) and not _SPEAKS_OF_THE_CAPTURE.search(before.rpartition(". ")[2])


def _salmons_rate(description: str) -> int | None:
    """The rate salmon wrote in a description of its own: its encode line's, or a hybrid's highest track; None for
    another's description, or one quoting a second line at another rate."""
    if _SALMON_FOOTER not in description:
        return None
    if lines := {max(map(_hz, line.split(" / "))) for line in _SALMON_LINE.findall(description)}:
        return lines.pop() if len(lines) == 1 else None
    return max(map(_hz, _SALMON_TRACK.findall(description)), default=None)


def _listed(rates: set[int]) -> str:
    names = [f"{rate / 1000:g}" for rate in sorted(rates)]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def read_place(torrent: Mapping[str, Any]) -> Reading:
    """The place of a listed 24-bit FLAC, from what it says of its own sample rate, with the reason.

    An answer already given comes first (settled), then the line salmon writes in its own descriptions, unless the
    torrent gives a rate in the other place too: the line may be quoted from its source. Otherwise its description,
    folder name and edition title must agree: a rate given with its bit depth ("24/96"), and none named anywhere in the
    other place. One naming its source's rate as well as its own is left unknown, as is a text that speaks of a source
    or a conversion when nothing else gives the rate, and a higher rate when it says the files were taken down.
    """
    if is_settled(torrent):
        return torrent[_SETTLED]
    description, folder, title = (_plain(torrent.get(key)) for key in ("description", "filePath", "remasterTitle"))
    names = f"{folder}\n{title}"
    if len(names) > _LONGEST_NAMES:
        return Reading(None, None, "its folder name or edition title is too long to read")
    by_name = {rate for rate, _match in _own_rates(names, in_name=True)}
    if (rate := _salmons_rate(description)) and (place := place_of_rate(rate)):
        rest = _SALMON_TRACK.sub("", _SALMON_LINE.sub("", description))
        others = {*_named_rates(names), *by_name, *(own for own, _match in _own_rates(rest, in_name=False))}
        # A lower rate named in any way may be what this torrent was made at, and the line its source's. The other way
        # round, a higher rate in the notes above a 24/96's own line is its capture's, unless they say it is the files'.
        others |= {other for other, match in _mentions(rest) if place == "upper" or _is_the_files(match)}
        if not _may_be_from_before(place, rest) and all(place_of_rate(other) in (None, place) for other in others):
            return Reading(place, rate, f"salmon's description of it says {_listed({rate})} kHz")
    named = {rate for rate in _named_rates(description) | _named_rates(names) if place_of_rate(rate)}
    own = by_name | {rate for rate, _match in _own_rates(description, in_name=False)}
    if len({place_of_rate(rate) for rate in named | own}) > 1:
        return Reading(None, None, f"it names several sample rates ({_listed(named | own)} kHz)")
    if not own:
        if "description" not in torrent and "filePath" not in torrent:
            return Reading(None, None, "the search result does not give its sample rate")
        return Reading(None, None, "neither its description nor its folder name gives its sample rate")
    mentions = [match for _rate, match in _own_rates(names, in_name=True)]
    place = place_of_rate(max(own))
    in_doubt = _may_be_its_sources(mentions) or _may_be_from_before(place, description)
    if in_doubt or (not mentions and _SPEAKS_OF_A_SOURCE.search(description)):
        return Reading(None, None, f"{_listed(own)} kHz may be the sample rate of what it was made from")
    if mentions and all(map(_is_a_sources, mentions)):
        return Reading(place, None, f"it says it was downsampled, and names {_listed(own)} kHz")
    return Reading(place, max(own) if len(own) == 1 else None, f"it says {_listed(own)} kHz")
