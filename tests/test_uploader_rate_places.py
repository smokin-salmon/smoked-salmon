"""Which of an edition's two places a 24-bit FLAC takes, by sample rate (#1300): what a listed torrent says of its rate.

A wrong place lets a duplicate up, so the reader only decides what the torrent's own text settles. The cases are
wordings a torrent may use; the properties say what no wording may get past.
"""

import random
import time
from typing import Any

import pytest

from salmon import cfg
from salmon.trackers.base import TagRules
from salmon.trackers.dic import DICApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.description import generate_t_description
from salmon.uploader.description_context import downconversion
from salmon.uploader.rate_places import (
    at_rate,
    could_replace,
    our_place,
    place_of_rate,
    read_place,
    settled,
)

SPLIT = TagRules(splits_24bit_by_rate=True)
OURS = {"source": "Vinyl", "format": "FLAC", "encoding": "24bit Lossless"}


def _torrent(description: Any = "", folder: Any = "Artist - Album (2020)", title: Any = "") -> dict[str, Any]:
    return {"id": 1, "description": description, "filePath": folder, "remasterTitle": title}


def _tracks(*rates: int, bits: int = 24) -> dict[str, dict[str, Any]]:
    return {
        f"{number:02d}.flac": {"sample rate": rate, "precision": bits, "bit rate": 3_000_000, "duration": 200}
        for number, rate in enumerate(rates, 1)
    }


@pytest.mark.parametrize(
    ("description", "folder", "title", "place", "rate"),
    [
        # As a store or a rip says it: with its bit depth, in any order and with any separator.
        ("24bit 192kHz\r\n\r\nhttps://store.test/album/1", "Example Album [192kHz-24bit]", "", "upper", 192000),
        ("", "Artist - Album (2020) [WEB 24-96 FLAC]", "", "lower", 96000),
        ("", "Artist - Album (2020) [Vinyl FLAC 24_192]", "", "upper", 192000),
        ("", "Artist - Album [24B-88.2kHz]", "", "lower", 88200),
        ("", "Artist - Album [24bit 96]", "", "lower", 96000),
        ("", "Artist - Album", "24-bit/176.4kHz Remaster", "upper", 176400),
        ("Vinyl rip, 24/192.", "Artist - Album", "", "upper", 192000),
        ("Format: 24 bit / 44.1 kHz", "Artist - Album", "", "lower", 44100),
        ("96 kHz / 24 bit", "Artist - Album", "", "lower", 96000),
        ("24&#8209;bit 96&nbsp;kHz", "Artist &amp; Album", "", "lower", 96000),
        ("[b]24[/b] bit [color=#f00]192[/color] kHz", "Artist - Album", "", "upper", 192000),
        # Two rates in one place settle the place, not the rate.
        ("Some tracks 24/88.2, some 24/96", "Artist - Album", "", "lower", None),
        # No rate of its own, or none that is said to be.
        ("", "Artist - Album (2020) [Vinyl FLAC]", "", None, None),
        ("The spectrum reaches 48 kHz", "Artist - Album", "", None, None),
        ("Bitrate 192 kbps, 24bit 192kbps", "Artist - Album", "", None, None),
        ("", "Artist - Album [24bit 192kbps]", "", None, None),
        ("Captured at 32/192", "Artist - Album [16bit-96kHz]", "", None, None),
        ("Captured at 32bit 192kHz", "Artist - Album", "", None, None),
        ("Ripped on 12/24/96", "Artist - Album", "", None, None),
        ("24 - 48 Hours (3:10)\n24-bit, 48 tracks", "Artist - Album", "", None, None),
        ("https://store.test/24-96/24bit-96kHz", "Artist - Album", "", None, None),
        ("24/352.8", "Artist - Album", "", None, None),
        # The source's rate as well as its own, or the source's alone.
        ("24/192 downsampled to 24/96", "Artist - Album", "", None, None),
        ("24/192 downsampled to 24/96", "Artist - Album [24-96]", "", None, None),
        ("Technics SL-1200 > 32/192 capture > 24/96", "Artist - Album", "", None, None),
        ("Recorded at 24/192, then downsampled", "Artist - Album", "", None, None),
        ("24/192 resampled in RX", "Artist - Album", "", None, None),
        # Resampled, but the folder says to what.
        ("Downsampled with SoX", "Artist - Album [24-96]", "", "lower", 96000),
        # Not where the folder gives the higher rate: it may be left from what the files were taken down from.
        ("Downsampled with SoX", "Artist - Album [24-192]", "", None, None),
        ("Resampled in RX 8", "Artist - Album [24-192]", "", None, None),
        ("Down-converted with foobar2000", "Artist - Album", "24bit/192kHz", None, None),
        ("Converted from the 24bit/192kHz release", "Artist - Album [24-192]", "", None, None),
        ("This is a downsampled version", "Artist - Album [24-192]", "", None, None),
        ("Downsampled with SoX, identical to 24/192", "Artist - Album [24-192]", "", None, None),
        ("Downsampled with SoX (the ADC goes up to 192 kHz)", "Artist - Album [24-192]", "", None, None),
        ("Not only resampled but dithered", "Artist - Album [24-192]", "", None, None),
        # A "no" before it may be of something else, or of how it was done: not weighed.
        ("No EQ and downsampled with SoX", "Artist - Album [24-192]", "", None, None),
        ("No EQ, downsampled with SoX", "Artist - Album [24-192]", "", None, None),
        ("No declicking and resampled in RX", "Artist - Album [24-192]", "", None, None),
        ("Not normalised and downsampled in RX", "Artist - Album [24-192]", "", None, None),
        ("Not downsampled with SoX but with RX", "Artist - Album [24-192]", "", None, None),
        ("Not downsampled or resampled.", "Artist - Album [24-192]", "", None, None),
        ("No resampling", "Artist - Album [24-192]", "", None, None),
        # Converted with a tool, or made from something at a higher rate, however that is named.
        ("Converted with SoX", "Artist - Album [24-192]", "", None, None),
        ("Converted in RX", "Artist - Album [24-192]", "", None, None),
        ("Converted using XLD", "Artist - Album [24-192]", "", None, None),
        ("Converted by foobar2000", "Artist - Album [24-192]", "", None, None),
        ("Conversion via dBpoweramp", "Artist - Album [24-192]", "", None, None),
        ("Conversion: SoX", "Artist - Album [24-192]", "", None, None),
        ("Converted from my 24/192 rip", "Artist - Album [24-192]", "", None, None),
        ("Conversion of my own 176.4 kHz rip", "Artist - Album [24-176]", "", None, None),
        ("Transcoded from 24/192 with SoX", "Artist - Album [24-192]", "", None, None),
        ("Made from my 24/192 rip", "Artist - Album [24-192]", "", None, None),
        ("Created from the store's 24bit 192kHz files", "Artist - Album [24-192]", "", None, None),
        ("Derived from another 192 kHz torrent", "Artist - Album [24-192]", "", None, None),
        # A sample rate conversion, by its other names. "SRC: WEB" is a source, and as much of a doubt.
        ("SRC: iZotope RX", "Artist - Album [24-192]", "", None, None),
        ("24/192 > RX (SRC, MBIT+ dither)", "Artist - Album", "", None, None),
        ("24/192 > RX (SRC, MBIT+ dither)", "Artist - Album [24-192]", "", None, None),
        ("Sample rate converted in RX", "Artist - Album [24-192]", "", None, None),
        ("Sample rate conversion: r8brain", "Artist - Album [24-192]", "", None, None),
        ("Sample-rate-converted in RX", "Artist - Album [24-192]", "", None, None),
        ("Samplerate conversion in RX", "Artist - Album [24-192]", "", None, None),
        ("Sampling frequency conversion in RX", "Artist - Album [24-192]", "", None, None),
        ("Converted the sample rate in RX", "Artist - Album [24-192]", "", None, None),
        ("Conversion of sample rate in RX", "Artist - Album [24-192]", "", None, None),
        ("RX 10 > r8brain > FLAC", "Artist - Album [24-192]", "", None, None),
        ("SRCed in RX", "Artist - Album [24-192]", "", None, None),
        ("Lineage: RX > SSRC 1.30 > FLAC", "Artist - Album [24-192]", "", None, None),
        ("The sample rate was converted in RX", "Artist - Album [24-192]", "", None, None),
        ("Sample rate / bit depth conversion in RX", "Artist - Album [24-192]", "", None, None),
        ("Sample rate reduced with SoX", "Artist - Album [24-192]", "", None, None),
        ("Lowered the sample rate", "Artist - Album [24-192]", "", None, None),
        ("Sample rate reduction in RX", "Artist - Album [24-192]", "", None, None),
        ("Sample rate converter: Saracon", "Artist - Album [24-192]", "", None, None),
        ("Sample rate 176.4 kHz, converted in RX", "Artist - Album [24-176]", "", None, None),
        ("SRC: WEB", "Artist - Album [24-192]", "", None, None),
        ("", "Artist - Album [24-192] (SRC)", "", None, None),
        ("", "Artist - Album [24-192]", "Sample rate conversion by the label", None, None),
        # A higher rate after other words may be what they are compared to.
        ("Downsampled from the master and compared to 24/192", "Artist - Album [24-192]", "", None, None),
        ("Downsampled in RX and compared to 24/192", "Artist - Album [24-192]", "", None, None),
        ("Downsampled with SoX 14.4 to 24bit 192kHz", "Artist - Album [24-192]", "", None, None),
        # What they were taken to is their own.
        ("SRC to 24/192 in RX", "Artist - Album [24-192]", "", "upper", 192000),
        ("Sample rate converted to 192 kHz", "Artist - Album [24-192]", "", "upper", 192000),
        ("Downsampled from 352.8 kHz to 176.4 kHz", "Artist - Album [24-176]", "", "upper", 176400),
        ("Resampled to 24/192 with SoX", "Artist - Album [24-192]", "", "upper", 192000),
        ("Resampled to 192 kHz", "Artist - Album [24-192]", "", "upper", 192000),
        ("Resampled to 192000 Hz", "Artist - Album [24-192]", "", "upper", 192000),
        ("Downsampled to 176.400 Hz", "Artist - Album [24-176]", "", "upper", 176400),
        ("Resampled from 32bit/384kHz to 24/192", "Artist - Album [24-192]", "", "upper", 192000),
        ("Resampled from 32-bit float 384 kHz to 24/192", "Artist - Album [24-192]", "", "upper", 192000),
        ("Downsampled from 24bit 352.8kHz to 24bit 176.4kHz", "Artist - Album [24-176]", "", "upper", 176400),
        ("Downsampled from DXD to 176.4 kHz", "Artist - Album [24-176]", "", "upper", 176400),
        # Other words of a source or a tool, or a bit depth alone, leave the folder's.
        ("Converted from 24-bit WAV to FLAC", "Artist - Album [24-192]", "", "upper", 192000),
        ("Converted from 32bit float", "Artist - Album [24-192]", "", "upper", 192000),
        ("Made from the master tapes. A 24/192 rip", "Artist - Album [24-192]", "", "upper", 192000),
        ("Made from two sources\n24/192", "Artist - Album [24-192]", "", "upper", 192000),
        ("24/192, limited to 96 copies", "Artist - Album [24-192]", "", "upper", 192000),
        ("MP3 bitrate conversion with LAME", "Artist - Album [24-192]", "", "upper", 192000),
        ("ISRC: USRC17607839, ISRCs in the cue", "Artist - Album [24-192]", "", "upper", 192000),
        ("A/D converter: RME ADI-2, sample rate 192 kHz", "Artist - Album [24-192]", "", "upper", 192000),
        ("Sample rate: 192 kHz, noise reduction: none", "Artist - Album [24-192]", "", "upper", 192000),
        ("Sample rate: 192 kHz\nConverted from WAV", "Artist - Album [24-192]", "", "upper", 192000),
        ("Sample rate: 192 kHz. Volume lowered", "Artist - Album [24-192]", "", "upper", 192000),
        ("Upsampled with SoX", "Artist - Album [24-192]", "", "upper", 192000),
        ("ALAC converted to FLAC, spectrals by SoX", "Artist - Album [24-192]", "", "upper", 192000),
        ("From the original 24bit/192kHz masters", "Artist - Album [24-192]", "", "upper", 192000),
        ("The drums were sampled live", "Artist - Album [24-192]", "", "upper", 192000),
        # A description that speaks of a source, however it says so: the one rate it names may be that one's.
        ("Downconverted from 24/192 with SoX", "Artist - Album [WEB FLAC]", "", None, None),
        ("Converted from the 24bit/192kHz release", "Artist - Album", "", None, None),
        ("Source: 24/192 files", "Artist - Album", "", None, None),
        ("Made from the 24bit 192kHz version", "Artist - Album", "", None, None),
        ("Mastered at 24/192", "Artist - Album", "", None, None),
        ("Original: 24bit/192kHz", "Artist - Album", "", None, None),
        ("Converted from the 24bit/192kHz release", "Artist - Album [24-96]", "", None, None),
        # So may a name's, when it speaks of a conversion. "From" or "Original" alone is any album's title.
        ("", "Artist - Album", "Downconverted from 24bit/192kHz", None, None),
        ("", "Artist - Album", "Remastered from the 24bit/192kHz transfer", None, None),
        ("", "Artist - Album", "Remastered from the 192kHz/24bit transfer", None, None),
        ("", "Artist - Album", "24bit/192kHz downconversion", None, None),
        ("", "Artist - Album", "SRC of 24bit/192kHz", None, None),
        ("", "Artist - Album (resampled, 24bit 192kHz) [FLAC]", "", None, None),
        ("", "Artist - Album", "Source: 24bit/192kHz", None, None),
        ("", "Artist - Album", "Upsampled from 24bit/96kHz", None, None),
        ("24bit 192kHz", "Artist - Album", "Downconverted from 24bit/192kHz", None, None),
        ("", "Artist - Album [24-192]", "Downconverted from 24bit/192kHz", None, None),
        # The part that gives the format says what the files are, whatever the rest of the name speaks of.
        ("", "Artist - Album (Downsampled) [24-96]", "", "lower", 96000),
        ("", "Artist - Conversion [24-192]", "", "upper", 192000),
        # Not when it says the files were converted: a [24-192] may be left from what they were made of.
        ("", "Artist - Album [24-192] (downsampled)", "", None, None),
        ("", "Artist - Album [24-192]", "Downconverted", None, None),
        # A lower rate is in doubt when it is said to be the source's: the files may have been upsampled.
        ("", "Artist - Album", "Resampled from 24bit/96kHz", None, None),
        ("", "Artist - Album", "Converted from the 96kHz/24bit transfer", None, None),
        ("", "Artist - Album", "Conversion of 24bit/96kHz", None, None),
        ("", "Artist - Album", "Resampled from WEB 24bit/96kHz", None, None),
        ("", "Artist - Album", "Remastered from the 24bit/96kHz transfer", None, None),
        ("", "Artist - Album", "Source: 24bit/96kHz", None, None),
        ("", "Artist - Album", "Conversion of the WEB release, 24bit/96kHz", None, None),
        # Downsampled, it is no higher than its source, whose rate this is.
        ("", "Artist - Album", "Downsampled from 24bit/96kHz", "lower", None),
        # Said just before the bracket that gives the rate.
        ("", "Artist - Album - Resampled from (24bit/96kHz)", "", None, None),
        ("", "Artist - Album - Conversion of the [24-96]", "", None, None),
        ("", "Artist - Album - Source: [24/192]", "", None, None),
        ("", "Artist - Album - Made from the original [24/192]", "", None, None),
        ("", "Artist - Album - Downsampled from (24bit/96kHz)", "", "lower", None),
        ("", "Artist - Album - Downsampled (24bit/96kHz)", "", "lower", 96000),
        ("", "Artist - Converted from vinyl [24-96]", "", "lower", 96000),
        ("", "Artist - Where I'm Coming From [24-96]", "", "lower", 96000),
        ("", "Artist - Where I'm Coming From [24-192]", "", "upper", 192000),
        # In an edition title, a bracket belongs to what is said of the source, its rate still to come.
        ("", "Artist - Album", "Resampled from WEB (2020) 24bit/96kHz", None, None),
        ("", "Artist - Album", "Remaster (resampled from WEB [2020] 24bit/96kHz)", None, None),
        ("", "Artist - Album", "Remaster(2020)Resampled from WEB 24bit/96kHz", None, None),
        ("", "Artist - Album", "Resampled(2020)from WEB 24bit/96kHz", None, None),
        ("", "Artist - Album", "Resampled from WEB (2020 (JP)) 24bit/96kHz", None, None),
        # Anything between "Source:" and the rate is still said of the source.
        ("", "Artist - Album", "Source: WEB 24bit/96kHz", None, None),
        ("", "Artist - Album", "Source: Qobuz, 24bit/96kHz", None, None),
        ("", "Artist - Album", "Source: vinyl rip (24bit/96kHz)", None, None),
        ("", "Artist - Album", "Source: Reel to reel tape 24bit/96kHz", None, None),
        ("", "Artist - Album", "Source: reel-to-reel 24bit/96kHz", None, None),
        ("", "Artist - Album", "Source: vinyl rip (2020) [24bit/96kHz]", None, None),
        ("", "Artist - Album", "Resampled from WEB (2020) (24bit/96kHz)", None, None),
        # Not past the bracket it is in, nor when the folder gives the torrent's own.
        ("", "Artist - Album", "[Source: WEB] 24bit/96kHz", "lower", 96000),
        ("", "Artist - Album", "[Source: WEB] Remaster (24bit/96kHz)", "lower", 96000),
        # Nor past a new label, or what it was converted to.
        ("", "Artist - Album", "Source: WEB, Format: 24bit/96kHz", "lower", 96000),
        ("", "Artist - Album", "Source: DSD, converted to 24bit/96kHz", "lower", 96000),
        ("", "Artist - Album", "Source: DSD > 24bit/96kHz", "lower", 96000),
        # A folder name gives the torrent's own format, and there it may be the album's title.
        ("", "Artist - Album [Source: Vinyl, FLAC 24-96]", "", "lower", 96000),
        ("", "Artist - The Source: Remixes [24-96]", "", "lower", 96000),
        ("", "Artist - Open Source: Live 2020 WEB FLAC 24-96", "", "lower", 96000),
        ("", "Artist - Album [24-96]", "Source: WEB 24bit/96kHz", "lower", 96000),
        # In a folder name, it ends the album's title.
        ("", "Artist - Conversion of Saint Paul (2020) [WEB] 24bit 96kHz", "", "lower", 96000),
        ("", "Artist - Album - Downsampled from DSD (2020) 24bit 48kHz", "", "lower", 48000),
        # Its own rate, after a bracket that says what it was made from.
        ("", "Artist - Album [Resampled from WEB (2020)] 24bit 96kHz", "", "lower", 96000),
        ("", "Artist - Album", "[Resampled from WEB (2020)] 24bit 96kHz", "lower", 96000),
        ("", "Artist - Album (Downsampled from DSD) 24bit 48kHz", "", "lower", 48000),
        ("", "Artist - Album (Resampled from DSD) 24bit 96kHz", "", "lower", 96000),
        # Words of an album's title that only look like it.
        ("", "Artist - The Conversation of Birds WEB FLAC 24-96", "", "lower", 96000),
        ("", "Artist - A Sampler of Jazz 2020 WEB 24bit 96kHz", "", "lower", 96000),
        # It gives its own beside its source's, the same one; not where it was upsampled from it.
        ("", "Artist - Album (Remastered from the 24bit/96kHz transfer) [24bit 96kHz]", "", "lower", 96000),
        ("", "Artist - Album [24-96]", "Upsampled from 24bit/96kHz", None, None),
        ("", "Artist - Album [24bit 192kHz]", "Remastered from the 24bit/192kHz transfer", None, None),
        ("", "Artist - Album", "Converted from DSD to 24bit/96kHz", "lower", 96000),
        ("", "Artist - Songs From The Source 24bit 96kHz", "", "lower", 96000),
        ("", "Artist - Album (Downsampled to 24bit 96kHz)", "", "lower", 96000),
        ("", "Artist - Album [24bit 96kHz, SoX]", "", "lower", 96000),
        ("", "Artist - Album (Upsampled) [24-96]", "", "lower", 96000),
        ("", "Artist - Songs From The Source (Original Recording) [24-192]", "", "upper", 192000),
        # Written short: 44, 88 and 176 are 44.1, 88.2 and 176.4.
        ("", "Artist - Album [24-44]", "", "lower", 44100),
        ("", "Artist - Album [WEB FLAC 24-88]", "", "lower", 88200),
        ("24bit 176kHz", "Artist - Album", "", "upper", 176400),
        ("Captured at 24/192", "Artist - Album [24-88]", "", None, None),
        ("Mastered at 24/96", "Artist - Album [24-176]", "", None, None),
        # A rate without its "Hz", or with no unit after an arrow or "converted to", is one named as well: a doubt.
        ("Lineage: Rega P3 > RME ADI-2 @ 24/192 > Audition > 96k FLAC", "Artist - Album", "", None, None),
        ("24/192 > 96k", "Artist - Album", "", None, None),
        ("24/192 &gt; 96 K", "Artist - Album", "", None, None),
        ("24/192 > 96-kHz FLAC", "Artist - Album", "", None, None),
        ("24/192, and the files at 96 000 Hz", "Artist - Album", "", None, None),
        ("24/192 > 96", "Artist - Album", "", None, None),
        ("24/192 \u2192 48", "Artist - Album", "", None, None),
        ("Downsampled to 96k", "Artist - Album [24-192]", "", None, None),
        ("Downsampled to 96", "Artist - Album [24-192]", "", None, None),
        ("Converted with r8brain Pro 2.8 to 96, then tagged", "Artist - Album [24-192]", "", None, None),
        # Nor does it take such a word where a higher rate stands before the "to".
        ("Vinyl rip, 24/192 to 96", "Artist - Album", "", None, None),
        ("Vinyl rip, 24/192 kHz to 96", "Artist - Album", "", None, None),
        ("Vinyl rip, 24/176.4 to 88.2", "Artist - Album", "", None, None),
        ("Files: 192k", "Artist - Album [24-96]", "", None, None),
        ("", "Artist - Album [24-192] 96k_FLAC", "", None, None),
        ("", "Artist - Album [24-192]", "96k", None, None),
        # So is one before its depth, or run into it, and a bare one that ends what is said of the output or the files.
        ("96/24", "Artist - Album [24-192]", "", None, None),
        ("Files: 88.2/24", "Artist - Album [24-192]", "", None, None),
        ("", "Artist - Album [24-192] WEB-FLAC-96-24", "", None, None),
        ("FLAC 2496", "Artist - Album [24-192]", "", None, None),
        ("", "Artist - Album [24-96]", "FLAC 24192", None, None),
        ("Output: 192", "Artist - Album [24-96]", "", None, None),
        ("Output 192, dithered", "Artist - Album [24-96]", "", None, None),
        ("Output:192", "Artist - Album [24-96]", "", None, None),
        ("Sample rate:96", "Artist - Album [24-192]", "", None, None),
        ("These files are at 192.", "Artist - Album [24-96]", "", None, None),
        ("Sample rate: 96", "Artist - Album [24-192]", "", None, None),
        ("Bit depth: 24\nSampling frequency: 96", "Artist - Album [24-192]", "", None, None),
        ("24/192 > Audition @ 96 > FLAC", "Artist - Album", "", None, None),
        ("24/192 -> Audition @96 -> FLAC", "Artist - Album", "", None, None),
        ("24/192 \u2192 Audition @ 96 \u2192 FLAC", "Artist - Album", "", None, None),
        ("24/192 in, RX @ 96", "Artist - Album", "", None, None),
        ("Upsampled at 192, then tagged", "Artist - Album [24-96]", "", None, None),
        ("24/&#000000049;92", "Artist - Album [24-96]", "", None, None),
        # An MP3's bitrate written so does too, the safe side; not one in kbps, nor any number before a k.
        ("MP3s made at 192k", "Artist - Album [24-96]", "", None, None),
        ("MP3s made at 192 kbps, to 192kb/s", "Artist - Album [24-96]", "", "lower", 96000),
        ("Played by 48 kids", "Artist - Album [24-192]", "", "upper", 192000),
        # Nor any number after "to" or ">", in a size, a date or a longer number, or that says how many.
        ("Recorded 12/96/24, 1996/24", "Artist - Album [24-192]", "", "upper", 192000),
        ("Catalogue 24480, 12496, 24961", "Artist - Album [24-192]", "", "upper", 192000),
        ("2496 kbps, 2496kb/s, 2496 MB, 2496 bytes", "Artist - Album [24-192]", "", "upper", 192000),
        ("CRC 3F2496AB, C2496, 2496E, peak 0.2496, 2496.5", "Artist - Album [24-192]", "", "upper", 192000),
        ("", "Artist - Live @ 48 Main Street [24-192]", "", "upper", 192000),
        ("Started 12:48, ended 13:44.", "Artist - Album [24-192]", "", "upper", 192000),
        ("The files are 48 minutes long, the release is 96 pages", "Artist - Album [24-192]", "", "upper", 192000),
        ("Preamp output 48 V", "Artist - Album [24-192]", "", "upper", 192000),
        ("Scans: JPEG. Quality: 96", "Artist - Album [24-192]", "", "upper", 192000),
        ("Scans\nFormat: 48. Resolution: 96", "Artist - Album [24-192]", "", "upper", 192000),
        ("Live at 48 Main Street, room 44, seat 96.", "Artist - Album [24-192]", "", "upper", 192000),
        ("", "Various - Now 96 [24-192]", "", "upper", 192000),
        ("", "Artist - Road to 48th Street [24-192]", "", "upper", 192000),
        ("", "Artist - Recordings 1936 to 44 [24-192]", "", "upper", 192000),
        ("24bit/192kHz, noise floor down to 96 dB", "Artist - Album", "", "upper", 192000),
        ("24bit/192kHz, SNR > 96 dB, > 96 %, > 48th, > 96 MB", "Artist - Album", "", "upper", 192000),
        ("Files 24/96, 1 192 000 000 bytes, 192 000 plays", "Artist - Album", "", "lower", 96000),
        # It never decides.
        ("Vinyl rip, 96k", "Artist - Album", "", None, None),
        ("Vinyl rip > 192", "Artist - Album [192k]", "", None, None),
        # A range of numbers is no format: a bare pair counts in the part of a name that gives the format.
        ("", "Etudes Nos. 24-48 [FLAC 24bit]", "", None, None),
        ("", "Etudes (Nos. 24-96) [FLAC 24bit]", "", None, None),
        ("24bit 192kHz", "Etudes Nos. 24-48 [FLAC]", "", None, None),
        ("Tracks 24/48", "Artist - Album", "", None, None),
        ("", "Artist - Album (24-96)", "", "lower", 96000),
        ("", "Artist - Album - WEB FLAC 24-192", "", "upper", 192000),
        ("", "Artist - Album", "24-96", "lower", 96000),
        # The parts disagree, however each says it.
        ("24/96", "Artist - Album [24-192]", "", None, None),
        ("Captured at 96000 Hz", "Artist - Album [24-192]", "", None, None),
        ("16/44.1 made from it too", "Artist - Album [24-192]", "", None, None),
        ("", "Artist - Album [24-192]", "24bit/96kHz", None, None),
        # Anything the tracker may leave out or null.
        (None, None, None, None, None),
        (["24/96"], 24, {}, None, None),
    ],
)
def test_a_torrents_place_is_the_one_its_text_settles(description, folder, title, place, rate) -> None:
    reading = read_place(_torrent(description, folder, title))

    assert (reading.place, reading.rate) == (place, rate), reading.reason
    assert reading.reason


def test_a_torrent_without_any_of_the_fields_says_the_search_does_not_give_its_rate() -> None:
    # A search row: neither its description nor its folder name.
    assert read_place({"torrentId": 1, "remasterTitle": ""}).reason == "the search result does not give its sample rate"
    assert read_place({"torrentId": 1, "remasterTitle": "24bit/96kHz"}).place == "lower"


def test_the_reason_names_the_rates_that_disagree() -> None:
    assert "96 and 192 kHz" in read_place(_torrent("24/192 downsampled to 24/96")).reason


@pytest.mark.parametrize("icons", [True, False])
@pytest.mark.parametrize("rate", [44100, 96000])
def test_salmons_own_line_is_read_under_notes_that_name_its_source(monkeypatch, icons: bool, rate: int) -> None:
    monkeypatch.setattr(cfg.upload.description, "icons_in_descriptions", icons)
    written = generate_t_description({}, _tracks(rate, rate), False, [], None, None, None, None)
    notes = "Lineage: Technics SL-1200 > 32/192 > 24/96, downsampled"

    assert read_place(_torrent(f"{notes}\n\n{written}", folder="Artist - Album"))[:2] == (place_of_rate(rate), rate)


@pytest.mark.parametrize("icons", [True, False])
@pytest.mark.parametrize("rate", [44100, 96000, 176400, 192000])
def test_salmons_own_line_alone_gives_the_rate(monkeypatch, icons: bool, rate: int) -> None:
    monkeypatch.setattr(cfg.upload.description, "icons_in_descriptions", icons)
    written = generate_t_description({}, _tracks(rate, rate), False, [], None, None, None, None)

    assert read_place(_torrent(written))[:2] == (place_of_rate(rate), rate)


@pytest.mark.parametrize(
    ("above", "folder", "title"),
    [
        ("Downsampled to 24/96 from this one:", "Artist - Album [24-96]", ""),
        ("Downsampled to 24/96 from this one:", "Artist - Album", ""),
        ("Downsampled to 96 kHz from this one:", "Artist - Album", ""),
        ("Downsampled to 96000 Hz from this one:", "Artist - Album", ""),
        ("Downsampled to 96k from this one:", "Artist - Album", ""),
        ("Downsampled to 96 from this one:", "Artist - Album", ""),
        ("Downsampled from this one:", "Artist - Album", ""),
        ("Downsampled from this one:", "Artist - Album [24-192]", ""),
        ("", "Artist - Album [24-96]", ""),
        ("", "Artist - Album", "24bit/96kHz"),
    ],
)
def test_salmons_description_of_the_source_quoted_on_another_torrent_decides_nothing(above, folder, title) -> None:
    source = generate_t_description({}, _tracks(192000), False, [], None, None, None, None)

    assert read_place(_torrent(f"{above}\n\n{source}", folder, title)).place is None


@pytest.mark.parametrize(
    "note",
    [
        "Captured at 192 kHz",
        "Captured at 192000 Hz",
        "Lineage: 32bit/192kHz > SoX",
        "Lineage: Technics SL-1200 > RME ADI-2 > 192 kHz > SoX",
        "Recorded at 32-bit, 192 kHz",
        "Downsampled from 192 kHz",
        "These files are made from a 192 kHz capture.",
        "32/192kHz transfer, then SoX",
        "192 kHz 32-bit float recording",
        "Lineage:\nTechnics SL-1200\nRME ADI-2 192 kHz\nSoX",
        "Recorded with Audacity 3.2 at 192 kHz",
        "ADC: RME ADI-2, 192 kHz",
        "Vinyl rip, 192 kHz > 96 kHz",
        "Phono preamp output captured at 192 kHz",
        "Converted to digital at 192 kHz",
        "ADC: RME ADI-2, up to 192 kHz",
        "This release is a vinyl rip captured at 192 kHz",
        "Downsampled to 96 kHz (192 kHz source)",
        "Downsampled to 24/96 from 192 kHz",
        "The source files are 192 kHz",
        "Original files are at 192 kHz",
        "The other upload is at 192 kHz",
        "ADC: RME ADI-2, up  to 192 kHz",
        "ADC: RME ADI-2, up&nbsp;to 192k",
        "Captured at 192k",
        "Lineage: Technics SL-1200 > RME ADI-2 > 192 > SoX",
        "ADC fed from the preamp output\n192 kHz capture",
        "ADC sample rate: 192 kHz",
        "ADC: RME ADI-2, sample rate 192 kHz",
        "ADC: RME ADI-2 (sample rate 192 kHz)",
        "ADC: RME ADI-2; sample rate 192 kHz",
        "Quality: 192k MP3 preview",
        "Original sample rate - 192 kHz",
        "Digitised by me | sample rate = 192 kHz",
        "Transferred in 2020, format: 192 kHz",
        "Capture format: 192 kHz",
        "Lineage: Technics SL-1200 > RME ADI-2, quality 192 kHz > SoX",
        "Limited to 192 copies",
        "Dithered.\nLimited to 192 copies",
    ],
)
def test_salmons_line_on_a_24_96_stands_under_a_note_of_its_capture(note: str) -> None:
    written = generate_t_description({}, _tracks(96000), False, [], None, None, None, None)

    assert read_place(_torrent(f"{note}\n\n{written}"))[:2] == ("lower", 96000)


@pytest.mark.parametrize(
    "note",
    [
        "Output: 192 kHz",
        "Resampled to 192 kHz",
        "These files are at 192000 Hz",
        "This torrent is at 192 kHz, resampled from the one below",
        "Captured at 96 kHz, output at 192 kHz",
        "Upsampled from 44.1 kHz to 192 kHz",
        "Upsampled with iZotope RX 8.1 to 192 kHz",
        "Output format: 32bit / 192 kHz",
        "Output: 24-bit at 192 kHz",
        "Files are at 192 kHz",
        "Taken from the CD. Now at 192 kHz",
        "192 kHz output",
        "192000 Hz output",
        "Output: 192k",
        "Output:  192-kHz",
        "Output: 192",
        "Output:192",
        "Sample rate: 192",
        "Bit depth: 24\nSampling frequency: 192 kHz",
        "- Sample Rate : 192000 Hz",
        "[b]Sample rate[/b] 192 kHz",
        "Vinyl rip. The sample rate is 192 kHz",
        "Format: FLAC, 192 kHz",
        "Resolution: 192 kHz",
        "Bit depth: 24, Sample rate: 192 kHz",
        "Encode | Sample rate: 192 kHz",
        "Bit depth: 24; Resolution: 192 kHz",
        "Format: FLAC, Sample rate: 192",
        "Sample rate - 192 kHz",
        "Sample rate = 192 kHz",
        "Output \u2013 192 kHz",
        "24 bit (sample rate 192 kHz)",
        # What an earlier sentence, or line, says of a capture is not said of this one.
        "Recorded live in 1970. Sample rate: 192 kHz",
        "Transfer by me\nBit depth: 24, sample rate: 192 kHz",
        "These files are 192",
        "Upsampled  to 192",
    ],
)
def test_salmons_line_quoted_under_a_higher_rate_of_the_files_decides_nothing(note: str) -> None:
    source = generate_t_description({}, _tracks(96000), False, [], None, None, None, None)

    assert read_place(_torrent(f"{note}\n\n{source}")).place is None


@pytest.mark.parametrize("rate", ["96.0.0", "96.", "1.2.3 / 96", "9" * 400])
@pytest.mark.parametrize("line", ["Encode Specifics: 24 bit {} kHz", "01. One (3:00) [24 bit / {} kHz]"])
def test_a_line_like_salmons_with_no_number_for_a_rate_decides_nothing(line: str, rate: str) -> None:
    assert read_place(_torrent(f"{line.format(rate)}\nUploaded with smoked-salmon")).place is None


@pytest.mark.parametrize("rate", [96000, 192000])
def test_salmons_conversion_is_read_at_the_rate_it_was_made_at(rate: int) -> None:
    conversion = downconversion("https://tracker.test/torrents.php?torrentid=9", rate, 24, with_source=True)
    written = generate_t_description({}, _tracks(rate), False, [], None, None, None, None, conversion)

    assert read_place(_torrent(written))[:2] == (place_of_rate(rate), rate)


def test_salmons_hybrid_goes_by_its_highest_rate() -> None:
    written = generate_t_description({}, _tracks(96000, 192000, 44100), True, [], None, None, None, None)

    assert read_place(_torrent(written))[:2] == ("upper", 192000)


def test_salmons_line_quoted_twice_with_two_rates_decides_nothing() -> None:
    ours = generate_t_description({}, _tracks(96000), False, [], None, None, None, None)
    source = generate_t_description({}, _tracks(192000), False, [], None, None, None, None)

    assert read_place(_torrent(f"{source}\n\n{ours}")).place is None


# Every way a rate is written, whichever of them may decide.
_MENTIONS = (
    *("{0} kHz", "{0}kHz", "24/{0}", "24-{0}", "24bit {0}kHz", "24 bit {0} kHz"),
    *("32/{0}", "16/{0}", "{0}khz/24bit", "{0}k", "{0} k", "{0}-kHz", "{0}/24", "{0}-24"),
)
_LOWER, _UPPER = ("44.1", "48", "88.2", "96"), ("176.4", "192")
_WORDS = ("Vinyl", "rip", "Technics", "FLAC", "side A", "->", "ADC", "at", "(2020)", "\n", "[b]", "[/b]")


@pytest.mark.parametrize("seed", range(200))
def test_a_rate_named_in_each_place_never_decides(seed: int) -> None:
    rng = random.Random(seed)
    named = [rng.choice(_MENTIONS).format(rng.choice(rates)) for rates in (_LOWER, _UPPER)]
    words = [*named, *rng.choices(_WORDS, k=rng.randrange(8))]
    rng.shuffle(words)
    cut = rng.randrange(len(words) + 1)
    torrent = _torrent(" ".join(words[:cut]), " ".join(words[cut:]))

    assert read_place(torrent).place is None, torrent


@pytest.mark.parametrize("seed", range(200))
def test_a_place_is_only_read_when_a_rate_of_it_is_named(seed: int) -> None:
    rng = random.Random(seed)
    rates = rng.choice((_LOWER, _UPPER, ()))
    named = [rng.choice(_MENTIONS).format(rng.choice(rates)) for _ in range(3)] if rates else []
    words = [*named, *rng.choices(_WORDS, k=6)]
    rng.shuffle(words)

    expected = {None, "lower"} if rates is _LOWER else {None, "upper"} if rates is _UPPER else {None}
    assert read_place(_torrent(" ".join(words))).place in expected


# What one pattern or another would try again from each of its places, were it let.
_REPEATED = {
    "blanks": f"24{' ' * 30_000}x",
    "blank lines": "96" + "\t\n" * 15_000,
    "blanks after each number": f"24{' ' * 300}" * 100,
    "tags left open": "[a=" * 10_000,
    "images left open": "[img]" * 6_000,
    "images with no end": "[img=x" * 25_000,
    "rates": "24/96 " * 5_000,
    "rates of the files": "Output: 96 kHz " * 2_000,
    "sources": "source: 24/96 " * 2_100,
    "conversions": "24/192 " + "resampled " * 15_000,
    "sample rate conversions": "24/192 " + "converted the sample rate src " * 4_000,
    "sample rates": "24/192 " + "sample rate " * 10_000,
    "made from": "24/192 " + "converted from " * 8_000,
    "rates to rates": "192 to 96 " * 10_000,
    "brackets": "(" * 15_000 + ")" * 15_000,
}


@pytest.mark.parametrize("key", ["description", "filePath", "remasterTitle"])
@pytest.mark.parametrize("text", _REPEATED.values(), ids=_REPEATED)
def test_no_text_takes_long_to_read(text: str, key: str) -> None:
    line = f"24 bit 96 kHz\nUploaded with smoked-salmon\n{text}"
    torrents = [{**_torrent(), key: text}, {**_torrent(line), key: line if key == "description" else text}]

    started = time.process_time()
    for torrent in torrents:
        read_place(torrent)
    assert time.process_time() - started < 1


def test_an_entity_with_more_digits_than_python_reads_is_no_character() -> None:
    assert read_place(_torrent(f"24/96 &#{'9' * 5_000}; vinyl rip")).place == "lower"


@pytest.mark.parametrize("key", ["filePath", "remasterTitle"])
def test_a_name_too_long_to_be_one_decides_nothing(key: str) -> None:
    named = {"filePath": "Artist - Album [24-96]", "remasterTitle": "24bit/96kHz"}[key]

    assert read_place({**_torrent(), key: f"{'x' * 200} {named}"}).place == "lower"
    assert read_place({**_torrent(), key: f"{'x' * 5_000} {named}"}).place is None


def test_an_answer_settles_the_place_over_what_the_text_says() -> None:
    torrent = _torrent("24/192 downsampled to 24/96")
    answered = settled(torrent, "lower", "as you said")

    assert (read_place(answered).place, read_place(answered).reason) == ("lower", "as you said")
    assert read_place(torrent).place is None  # The group as fetched is left as it was
    assert read_place(settled(answered, None, "you can't tell")).place is None


@pytest.mark.parametrize(
    ("rate", "place"),
    [
        *((rate, "lower") for rate in (44100, 48000, 88200, 96000)),
        *((rate, "upper") for rate in (176400, 192000)),
        *((rate, None) for rate in (None, 0, 32000, 64000, 352800, 384000)),
    ],
)
def test_the_places_and_the_rates_outside_them(rate: int | None, place: str | None) -> None:
    assert place_of_rate(rate) == place


def test_our_release_goes_by_its_highest_rate_and_only_a_24bit_flac_has_a_place() -> None:
    ours = at_rate(OURS, _tracks(96000, 192000))

    assert "sample_rate" not in OURS
    assert our_place(ours, SPLIT) == "upper"
    assert our_place(at_rate(OURS, _tracks(96000)), SPLIT) == "lower"
    assert our_place({**ours, "encoding": "Lossless"}, SPLIT) is None
    assert our_place({**ours, "format": "MP3", "encoding": "320"}, SPLIT) is None
    assert our_place(OURS, SPLIT) is None
    assert our_place(at_rate(OURS, {}), SPLIT) is None


def test_only_red_and_ops_have_two_places() -> None:
    ours = at_rate(OURS, _tracks(192000))

    assert [our_place(ours, site.TAG_RULES) for site in (RedApi, OpsApi, DICApi)] == ["upper", "upper", None]
    assert our_place(ours, None) is None


@pytest.mark.parametrize(
    ("ours", "held", "media", "replaces"),
    [
        (96000, 48000, "WEB", True),
        (88200, 44100, "Vinyl", True),
        (96000, 88200, "Vinyl", True),
        (96000, 88200, "Cassette", True),
        (96000, 88200, "WEB", False),
        (96000, 88200, "Soundboard", False),
        (192000, 176400, "Vinyl", True),
        (192000, 176400, "Cassette", False),
        (48000, 44100, "Vinyl", False),
        (88200, 96000, "Vinyl", False),
        (96000, 96000, "Vinyl", False),
        (96000, None, "Vinyl", False),
    ],
)
def test_a_better_rate_in_the_same_place_could_replace_the_held_one(ours, held, media, replaces) -> None:
    assert could_replace(ours, held, media) is replaces
