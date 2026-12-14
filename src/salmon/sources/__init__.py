from salmon import cfg
from salmon.sources.apple_music import AppleMusicBase
from salmon.sources.bandcamp import BandcampBase
from salmon.sources.beatport import BeatportBase
from salmon.sources.deezer import DeezerBase
from salmon.sources.discogs import DiscogsBase
from salmon.sources.musicbrainz import MusicBrainzBase, is_placeholder_catno
from salmon.sources.qobuz import QobuzBase
from salmon.sources.tidal import TidalBase

__all__ = [
    "cfg",
    "BandcampBase",
    "BeatportBase",
    "DeezerBase",
    "DiscogsBase",
    "AppleMusicBase",
    "MusicBrainzBase",
    "is_placeholder_catno",
    "QobuzBase",
    "TidalBase",
    "SOURCE_ICONS",
]

# The icon each store's links have in a description: the stores salmon reads metadata from (METASOURCES), then those
# it only links to (sources.link_only), 16 px in 18.
SOURCE_ICONS = {
    "Bandcamp": "https://i.ibb.co/jd8Ysrm/bandcamp.png",
    "Beatport": "https://i.ibb.co/KcwgVMM9/beatport.png",
    "Deezer": "https://i.ibb.co/JwLVZFSp/deezer.png",
    "Discogs": "https://i.ibb.co/TMPGqrKj/discogs.png",
    "Apple Music": "https://i.ibb.co/p6TrMKYZ/apple-music.png",
    "MusicBrainz": "https://i.ibb.co/Y42MftV1/musicbrainz.png",
    "Qobuz": "https://i.ibb.co/39M2cBx9/qobuz.png",
    "Tidal": "https://i.ibb.co/bjnnJcFm/tidal.png",
    "Amazon Music": "https://i.ibb.co/6R1vFLBk/amazon-music.png",
    "EVEN": "https://i.ibb.co/DHsQDjkK/even.png",
    "HDtracks": "https://i.ibb.co/hxCZWpCk/hdtracks.png",
    "HDTT": "https://i.ibb.co/ymPBFVTC/hdtt.png",
    "SoundCloud": "https://i.ibb.co/SDBnZrKP/soundcloud.png",
    "Spotify": "https://i.ibb.co/35D6c750/spotify.png",
    "YouTube Music": "https://i.ibb.co/3yXHymyn/youtube-music.png",
}
