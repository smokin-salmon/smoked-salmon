# Description templates

salmon writes a release's group description and each torrent's description from [Jinja2](https://jinja.palletsprojects.com/en/stable/templates/)
templates, in BBCode. You can replace any of them with your own. Why it works this way is in
[ADR 0011](adr/0011-user-description-templates.md).

## Setting it up

1. Make a folder for your templates, and set it in `config.toml` as a full path (or `~/...`):

   ```toml
   [upload.description]
   templates_dir = "~/.config/smoked-salmon/templates"   # /config/templates in the Docker image
   ```

2. Copy the template you want to change from salmon's own, in
   [`src/salmon/data/templates`](../src/salmon/data/templates), into that folder, keeping its name, and edit it. A
   file named like one of salmon's replaces it. Templates you don't copy stay salmon's.

| File | What it writes |
|---|---|
| `group_description.bbcode.j2` | The group (release) description: the tracklist, its total length, the comment and the links |
| `torrent_description.bbcode.j2` | A torrent's description: spectrals, encode, tracks, lossy notes, source, links, conversion |
| `links.bbcode.j2` | The links: macros `link(to, options)` and `source_links(links, options)` |
| `spectrals.bbcode.j2` | The spectrals: macro `spectral_images(spectrals)` |

`links.bbcode.j2` and `spectrals.bbcode.j2` hold only macros, which salmon's other templates import. salmon also
calls `spectral_images` on its own, when it adds spectrals to a torrent's description after the upload and in a
lossy master report. A replacement must keep these macros with these names, taking at least the arguments in the
table: a run stops as it starts when a copy lacks one, or takes fewer.

Other `.j2` files in the folder and its subfolders are yours to `include` or `import` by their path in the folder
(`"heading.j2"`, `"partials/heading.j2"`), from your templates or from a copy of salmon's. A name that salmon's
templates use means your file when your folder has one, salmon's otherwise.

## What salmon adds

- Every torrent description ends with `[hr]Uploaded with smoked-salmon vX` and its link. salmon adds it after your
  template's last character, so your template cannot remove it, and should not write it.
- The notes you write during an upload (the "add notes to the torrent description?" question, which asks for the
  rip's lineage when the source is Vinyl or Cassette) go above your template's output, followed by a blank line.

## When a template fails

- `salmon up`, `salmon cross-upload` and `salmon descgen` compile every template in the folder and its subfolders
  (a linked one too, once) when they start. A template that doesn't compile, can't be read, or drops or changes a
  macro salmon uses stops the run before anything is read or sent, naming the file and line. A retry after a failed
  trial (below) checks them all again.
- A misspelt variable shows only when a template renders. `salmon up` renders the descriptions with the release you
  reviewed, before any image or torrent is uploaded. It tries the torrent description with spectrals, lossy notes,
  and a transcode's and a downconversion's notes, each with its source torrent and without, so that each part of
  salmon's own template is written. If one fails, salmon names the file and line, and asks whether to try again:
  fix the file (or one it imports) and answer yes. With `-yyy`, or when you answer no, the upload stops with the
  error.
- A part your template writes only in a case the trial doesn't make (a hybrid release, say, or a test of your own)
  is first rendered for real, and a mistake there stops the upload then, maybe after its images are uploaded.
  `salmon cross-upload` makes no trial: it has no review.
- Every variable is defined, even when it holds nothing (`none`, `false` or an empty list). A name that is not one
  stops the template rather than writing nothing. Test for a value with `{% if release.label %}`, not for the name.

## Previewing

- While you write a template, `salmon descgen --sample NAME` writes salmon's sample release with your templates.
  Between the samples, every variable below holds something. They read no file and send no request. `options` is
  your own `[upload.description]`, so a part it turns off stays off.

  | Sample | What it writes |
  |---|---|
  | `group` | The group description of a two-disc release: every credit role, guests, a remixer of every track, the total length, an edition and links |
  | `torrent` | A lossless torrent's description: 16-bit 44.1 kHz FLAC downconverted from 24-bit, with spectrals, lossy notes and links |
  | `encode` | A lossy torrent's description: an MP3 V0 transcode |
  | `hybrid` | A hybrid's description: a WEB release straight from the store, its tracks at 16-bit 44.1 kHz and 24-bit 48 and 96 kHz, with spectrals |
  | `dsd` | A DSD64 torrent's description, with spectrals |

  The `torrent` and `encode` samples are conversions uploaded on their own (`conversion.with_source` is false). No
  sample is a conversion uploaded with the torrent it was made from, so the part a template writes for one (in
  salmon's, the encode line of a conversion by sample-rate tier and the conversion's note alone) shows in no sample:
  `salmon up --dry-run` shows it for an album you convert.
- To check a template against a real album, `salmon up --dry-run` writes both descriptions with your templates,
  prints every upload's form instead of sending it, and changes nothing.
- `salmon descgen URL...` prints the group description of a release from its store links. It reads no files: the
  track lengths, and so `total_seconds`, are the stores', and stay empty when a store gives none.

salmon web's Tools page does the same: its description generator takes store URLs or a sample. Paste the result into
your tracker's BBCode preview to see it.

## Writing a template

Templates are written with these Jinja settings:

- `trim_blocks` and `lstrip_blocks` are on, so a line that holds only a `{% ... %}` tag writes nothing, not even
  its newline. The last newline of a file is dropped.
- Nothing is escaped: BBCode is not HTML, and a `&` or `<` in a title is written as it is.
- Templates run in Jinja's [sandbox](https://jinja.palletsprojects.com/en/stable/sandbox/). They can read the
  variables below and call Jinja's own filters and tests, but cannot reach salmon's internals, the config (apart
  from `options`), or the network.
- `include` and `import` read files by name from your folder and salmon's templates. salmon does not check where
  a symlink in your folder points, so it reads whatever file a link there leads to: keep in the folder only what
  you trust, as you would the config itself.

Filters salmon adds:

| Filter | Gives | Example |
|---|---|---|
| `clock` | Seconds as minutes and seconds | `{{ 3723\|clock }}` is `62:03` |
| `khz` | A sample rate in Hz as kHz, to one decimal | `{{ 44100\|khz }}` is `44.1`, `{{ 96000\|khz }}` is `96.0` |
| `artist_names` | Names joined with commas, each in `[artist]` tags when `options.artist_tags_in_tracklist` is on | `{{ ["A", "B"]\|artist_names }}` is `A, B` |

## Variables

`group_description.bbcode.j2` gets the fields of **GroupDescription** as its variables, and
`torrent_description.bbcode.j2` those of **TorrentDescription**. A field may hold one of the objects below, or a list
of them. Text that may be missing is `none` when it is.

### GroupDescription

| Variable | Type | What it holds |
|---|---|---|
| `release` | Release | The release, as reviewed. Empty in a cross-upload's group description |
| `tracks` | list of TracklistLine | The tracklist, in order |
| `remixed_by` | list of text | Who remixed every track, which the tracklist says once. Empty unless every track is |
| `total_seconds` | number or none | The total length. Only for more than one track, and when every one has a length |
| `comment` | text or none | The release's comment |
| `urls` | list of text | The release's links, as given |
| `links` | list of Link | What the description shows of `urls` |
| `options` | UploadDescription | Your `[upload.description]` settings |

### TorrentDescription

| Variable | Type | What it holds |
|---|---|---|
| `release` | Release | The release, as reviewed |
| `tracks` | list of TorrentTrack | The torrent's audio files, in order |
| `hybrid` | true/false | Whether the tracks differ in bit depth or sample rate |
| `highest` | (bit depth, sample rate) or none | A hybrid's highest bit depth and highest sample rate in Hz, what it is labelled by. None when it isn't hybrid, or for lossy tracks |
| `encode` | Audio or none | The first track's audio, when the release isn't hybrid |
| `encode_icon` | text or none | The CD-quality or hi-res icon's URL for a lossless encode. None for a lossy one |
| `spectrals` | list of Spectral | The spectrals uploaded for this torrent. Empty when there are none |
| `lossy_comment` | text or none | The lossy master or lossy WEB notes |
| `source` | Link or none | Where the files came from, such as a WEB release's store |
| `links` | list of Link | The release's other links |
| `conversion` | Conversion or none | How the files were made from another torrent's FLAC |
| `salmon` | Salmon | salmon's version and link |
| `options` | UploadDescription | Your `[upload.description]` settings |

### Release

| Field | Type | What it holds |
|---|---|---|
| `title` | text or none | The release's title |
| `artists` | list of Credit | The release's artists, with their roles |
| `group_year` | number or none | The year of the original release |
| `year` | number or none | The year of this edition |
| `date` | text or none | The release date, as `YYYY-MM-DD` or as given |
| `edition_title` | text or none | The edition's title |
| `label` | text or none | The record label |
| `catno` | text or none | The catalogue number |
| `upc` | text or none | The barcode |
| `release_type` | text or none | `Album`, `EP`, `Single`, `Compilation` and so on |
| `genres` | list of text | The genres |
| `format` | text or none | `FLAC`, `MP3` and so on |
| `encoding` | text or none | `Lossless`, `24bit Lossless`, `V0 (VBR)`, `320` and so on |
| `vbr` | true/false or none | Whether the encoding is variable bitrate |
| `media` | text or none | `WEB`, `CD`, `Vinyl` and so on |
| `scene` | true/false | Whether it is a scene release |
| `comment` | text or none | The release's comment |
| `urls` | list of text | The release's links |

### Credit

| Field | Type | What it holds |
|---|---|---|
| `name` | text | The name |
| `role` | text | `main`, `guest`, `remixer`, `composer`, `conductor`, `djcompiler`, `producer` or `arranger` |

### TracklistLine

| Field | Type | What it holds |
|---|---|---|
| `number` | text | `01`, or `01-03` when the release has several discs |
| `title` | text | The title as the line shows it, with a guest added after it where salmon does that |
| `artist` | text or none | The artists as the line shows them. None when the line leaves them out, as it does when they are the album's |
| `seconds` | number or none | The length. None when the source gave none |
| `credits` | list of Credit | Everyone the track credits, whatever the line shows of them |

### TorrentTrack

| Field | Type | What it holds |
|---|---|---|
| `filename` | text | The file's name, with its extension |
| `name` | text | The file's name without its extension |
| `seconds` | number | The length |
| `audio` | Audio | The file's audio |

### Audio

| Field | Type | What it holds |
|---|---|---|
| `bit_depth` | number or none | 16, 24 and so on. None for a lossy file, 1 for DSD |
| `sample_rate` | number | In Hz |
| `bitrate` | number | In bits per second |
| `channels` | number or none | The number of channels |
| `dsd` | text or none | `DSD64` and the like. None for PCM or lossy audio |

### Link

| Field | Type | What it holds |
|---|---|---|
| `url` | text | The link |
| `name` | text | The store's name, or another site's host |
| `icon` | text or none | The store's icon URL. None for another site |

### Spectral

| Field | Type | What it holds |
|---|---|---|
| `name` | text | The audio file's name, with `[` and `]` made `_` so they can't break the BBCode |
| `full` | text | The full spectral's image URL |
| `zoomed` | text or none | The zoomed spectral's image URL. A spectral given by URL may have only the full one |

### Conversion

| Field | Type | What it holds |
|---|---|---|
| `kind` | text | `downconversion` or `transcode` |
| `with_source` | true/false | Uploaded in the same run as the torrent it was made from, whose description says the rest. False for a folder converted earlier and uploaded on its own |
| `source` | text | The source torrent's URL, or what salmon calls your own FLAC |
| `commands` | list of text | The `sox` or `lame` command lines: one per sample rate a downconversion kept; a transcode's second one is for the tracks `lame` resampled to 44.1 kHz |
| `bit_depth` | number or none | A downconversion's bit depth |
| `sample_rates` | list of numbers | A downconversion's sample rates, in Hz |
| `bitrate` | text or none | A transcode's: `V0` or `320` |

### Salmon

| Field | Type | What it holds |
|---|---|---|
| `version` | text or none | salmon's version |
| `url` | text | salmon's repository |

### UploadDescription

The `options` variable: your `[upload.description]` settings, as `config.reference.toml` describes them.

| Field | Type | What it holds |
|---|---|---|
| `bitrates_in_t_desc` | true/false | Show each track's bitrate in the torrent description's tracklist |
| `include_tracklist_in_t_desc` | true/false | Show the tracklist in the torrent description |
| `copy_uploaded_url_to_clipboard` | true/false | Copy the uploaded torrent's URL to the clipboard |
| `icons_in_descriptions` | true/false | Show the stores' and the encode's icons |
| `artist_tags_in_tracklist` | true/false | Wrap the tracklist's artists in `[artist]` tags |
| `lma_comment_in_t_desc` | true/false | Show the lossy notes in the torrent description |
| `templates_dir` | text | Your templates folder |

## Example

A torrent description that shows the label and the encode, then salmon's spectrals and links:

```jinja
{% from "links.bbcode.j2" import source_links %}
{% from "spectrals.bbcode.j2" import spectral_images %}
[b]{{ release.title }}[/b]{% if release.label %} on {{ release.label }}{% endif %}

{% if encode is not none and encode.bit_depth %}
{{ encode.bit_depth }} bit / {{ encode.sample_rate|khz }} kHz
{% endif %}
{{ spectral_images(spectrals) }}
{% if links %}
[b]More info:[/b] {{ source_links(links, options) }}
{% endif %}
```

## Compatibility

The variables and fields above, the filters and the two macros are what your templates rely on. salmon may add to
them in any release. Renaming or removing one is a breaking change, listed in the release notes.
