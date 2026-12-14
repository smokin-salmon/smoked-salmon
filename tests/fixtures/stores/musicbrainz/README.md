# MusicBrainz recordings

What MusicBrainz's JSON API and the Cover Art Archive sent, kept so the tests
parse real answers without a network (#1065). `tests/helpers/musicbrainz.py`
serves them from a local server.

| Path | What it is |
| --- | --- |
| `release/<mbid>.json` | `/ws/2/release/<mbid>?fmt=json`, includes below |
| `search/<slug>.json` | `/ws/2/release/?query=<query>&limit=10&fmt=json` |
| `search/artist-*.json` | the same, for the fielded query salmon sends from the files' tags (#1178) |
| `caa/<mbid>.json` | the Cover Art Archive's `/release/<mbid>` image list |

The artist-credit casebook (`tests/fixtures/artist_credits/`) names its
release here by MBID, in `stores.musicbrainz` and, for the Picard-tagged
files, `picard_release`. A search's slug is its query in lower case, each run of
other characters than letters and digits turned into one `-`.

## How they were fetched

By hand, once, never from a test or CI. One request at a time, at most one a
second, with the User-Agent
`smoked-salmon-fixtures/<version> ( https://github.com/smokin-salmon/smoked-salmon/ )`,
as MusicBrainz asks.

Includes for a release:
`artists labels recordings release-groups media artist-credits artist-rels
recording-level-rels genres work-rels work-level-rels` (the last three since #1136), and for the casebook's releases
(both keys) also `aliases release-group-level-rels` (#1133).

These answers were first recorded in both of MusicBrainz's formats, XML and
JSON, fetched one straight after the other. The casebook's `today`, the search
results and the covers came out the same from the JSON as from the XML before
salmon moved to the JSON; the XML was then dropped.

## Trimmed

The answers of the casebook's releases were fetched again on 2026-11-29 for the recording relations of #1136, and
trimmed with them. Three of them had changed on MusicBrainz since they were first recorded (Pulp Fiction's release
credit, and the track lists of *Settle* and *Funk Wav Bounces*), so they were left as first recorded and keep their
remixer relations only.

On 2026-12-07 the releases where a performer relation can change a credit were fetched again for their performer
relations: those whose artist credit names a conductor, and the two #1222 added after the first fetch (Barenboim's
Mozart concertos and *I giorni*). Barenboim conducts and plays on his, so his performer relation keeps his main
credit beside the conductor one. *West Side Story*'s recordings have been renamed on MusicBrainz since, so it was left
as recorded on 2026-11-29; Bernstein has no performer relation there.

The genres of the release and its release group, which say whether a release is classical (#1136), were added to
every answer from fetches between 2026-11-29 and 2026-12-07; the rest of each answer is as above.

Each answer keeps only the fields salmon's parsers read:

| Part | Kept |
| --- | --- |
| release | id, title, date, barcode, release event dates, the cover's `front` flag, genres (name, count) |
| release group | id, title, first release date, primary and secondary types, genres (name, count) |
| label info | label name, catalogue number |
| medium | position, format |
| track | id, position, number, title, artist credit |
| recording | id, title, first release date, artist credit, and its artist relations of type remixer, conductor and chorus master, and on the releases refreshed on 2026-12-07 the performer ones too (instrument, vocal, performing orchestra, performer): type, direction, attributes, credited name (`target-credit`), the artist (#1136); and its `performance` relations to works that have composer or arranger relations to an artist: the work's id and title, and each of those relations as above |
| artist credit | join phrase, credited name, artist id and name |
| search result | id, title, artist credit, label info, track count, format |

The casebook's releases keep two more parts. The casebook's Picard-tagged files
(`[[picard_track]]`) are built from them. salmon's parser reads the aliases, to
name the composers of a classical release (#1136), and not the release and
release group relations:

| Part | Kept |
| --- | --- |
| artist | aliases (name, sort name, type and its id, ended, locale, primary), on the artist's first appearance in the file only: each later appearance leaves them out |
| release and release group relations | composer, conductor and remixer relations to an artist: type and its id, direction, credited name, attributes, the artist |

An artist's aliases sit on one of its credits only, so look them up by the artist's id across the whole file: read from
each credit's own artist, the later credits seem to have none. None of the casebook's releases has a composer,
conductor or remixer relation of its own yet; a recording's composers come from its works' relations (above).

To add or refresh a release, fetch it and trim it the same way. If the
casebook's `today` changes, say why in the commit.
