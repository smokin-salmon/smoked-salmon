[![Build and Publish Docker Image](https://github.com/smokin-salmon/smoked-salmon/actions/workflows/docker-image.yml/badge.svg)](https://github.com/smokin-salmon/smoked-salmon/actions/workflows/docker-image.yml) [![Linting](https://github.com/smokin-salmon/smoked-salmon/actions/workflows/lint.yml/badge.svg?branch=master)](https://github.com/smokin-salmon/smoked-salmon/actions/workflows/lint.yml)

# 🐟 smoked-salmon  

A simple tool to take the work out of uploading on Gazelle-based trackers. It generates spectrals, gathers metadata, allows re-tagging/renaming files, and automates the upload process.

## 🌟 Features  

- **Interactive Uploading** – Supports **multiple trackers** (RED / OPS / DIC).
- **Log Checking** – Calculates log scores, verifies log checksum integrity, and validates log-to-FLAC file matching.
- **Upconvert Detection** – Checks 24-bit flac files for potential upconverts.
- **MQA Detection** – Checks files for common MQA markers.
- **Duplicate Upload Detection** – Prevents redundant uploads.  
- **Do-Not-Upload Lists** – salmon ships a copy of RED's and OPS's Do-Not-Upload lists (fakes, unreleased albums, bootlegs, some whole discographies and labels; some entries only for one media, such as WEB), and never uploads a listed release to that tracker, with or without `-yyy`: it says which entry matched and why, and the run goes on to the other trackers. A legitimate copy needs that tracker's staff approval first. The maintainers update the lists with salmon's releases; `cross-upload` checks the target's list too.  
- **Spectral Analysis** – Generates, compresses, and verifies spectrals, shown on a web page during upload.  
- **Frequency Analysis** – Before the lossy-master question, measures the two marks a lossy encoder leaves in each track: a brick-wall lowpass where MP3 and AAC encoders cut, and highs that flip between content and digital silence. It prints what it measured, shows an averaged-spectrum plot next to each track's spectrals (kept local, never uploaded), and makes "yes" the question's default when a track carries the marks. It is a measurement, not a verdict: high-bitrate AAC can leave neither mark.  
- **Spectral Upload** – Can generate spectrals for an existing upload (based on local files), and update the release description.  
- **Lossy Master Report Generation** – Supports lossy master reports during upload.
- **Metadata Retrieval** – Fetches metadata from:
  - Apple Music, Bandcamp, Beatport, Deezer, Discogs, MusicBrainz, Qobuz, Tidal.
- **File Management** –  
  - Retags and renames files to standard formats (based on metadata).
  - Checks file integrity and sanitizes if needed.  
- **Request Filling** – Scans for matching requests on trackers.
- **Description generation** – Edition description generation (tracklist, sources, available streaming platforms, encoding details...). Its layout is yours to change with [description templates](docs/description-templates.md).
- **Down-convert and Transcode** – Can downconvert 24-bit flac files to 16-bit, and transcode to mp3.
- **Multi-Format Upload** – Automatically transcodes and uploads multiple formats (FLAC 16-bit, MP3, etc.) in a single workflow.
- **DSD** – Reads, tags, renames and checks DSD albums (`.dsf` and `.dff`), and makes their spectrals from their audio decoded to PCM. `salmon up` uploads them as they are, as DSD64 to DSD512, to RED only: OPS takes no DSD, and DIC is not known to, so salmon refuses DSD for them, `cross-upload` included. A DSD album gets no transcodes.
- **Torrent Client Injection** – Can inject generated torrent files into torrent clients (qBittorrent, Transmission, Deluge, ruTorrent).
- **Remote Seeding** – Can transfer files to multiple remote locations via rclone and inject torrents into remote torrent clients for automatic seeding.
- **Update Notifications** – Informs users when a new version is available.

## 📥 Installation  

Manual installation instructions can be found on the [Wiki](https://github.com/smokin-salmon/smoked-salmon/wiki/Installation).

### 🔹  Install smoked-salmon 
These steps use [`uv`](https://github.com/astral-sh/uv) for installing the *smoked-salmon* package. [`pipx`](https://github.com/pypa/pipx) also works.
Installing with pip is not recommended because uv (and pipx) manage python versions and isolate the *smoked-salmon* installation from the system python installation.

The install lines below follow the `stable` branch, which moves only when a version is released. Without `@stable`, uv installs the development version, `master`, like the `:alpha` Docker image. To see which one you have, run `uv tool list --show-version-specifiers`: an install that shows salmon without `@stable` follows `master`. To switch it, run once: `uv tool install --force git+https://github.com/smokin-salmon/smoked-salmon@stable`. This takes you back to the latest release. Fixes merged since then come with the next one.

If smoked-salmon runs on Python 3.14 or later (uv may pick it on a fresh install), spectral images are uploaded uncompressed because oxipng is not available for it yet; to have them compressed, install with `uv tool install --python 3.13 git+https://github.com/smokin-salmon/smoked-salmon@stable` instead, or install the oxipng program (winget, scoop, brew, apt, or its [GitHub releases](https://github.com/oxipng/oxipng/releases)), which salmon uses when it finds it.

#### Linux
1. Install system packages:
    ```bash
    sudo apt install sox libsox-fmt-mp3 flac mp3val curl lame
    ```
    Debian and Ubuntu's `sox` package reads MP3 files only when `libsox-fmt-mp3` is also installed.

2. Install uv:
    ```bash
    curl -LsSf https://astral.sh/uv/install.sh | sh
    ```

3. Install smoked-salmon package from github:
	```bash
	uv tool install git+https://github.com/smokin-salmon/smoked-salmon@stable
	```

#### Windows
Run these commands in **PowerShell** (Start menu, "Windows PowerShell"), not in Command Prompt (`cmd`). They fail in Command Prompt.

1. Install required system packages using winget:
    ```powershell
    winget install -e ChrisBagwell.SoX Xiph.FLAC LAME.LAME ring0.MP3val.WF
    ```
    Then close PowerShell and open a new window, so it finds the new programs.

2. Fix sox Unicode filename handling issue on Windows:
    ```powershell
    $soxDir = $((Get-Command sox).Source | Split-Path)
    $zipPath = Join-Path -Path $soxDir -ChildPath "sox_windows_fix.zip"
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/DevYukine/red_oxide/master/.github/dependency-fixes/sox_windows_fix.zip" -OutFile $zipPath
    Expand-Archive -Path $zipPath -DestinationPath $soxDir -Force
    regedit "$soxDir\PreferExternalManifest.reg"
    Remove-Item $zipPath
    ```

3. Install uv:
    ```powershell
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    ```
    Then close PowerShell and open a new window, so it finds `uv`.

4. Install smoked-salmon package from github:
	```powershell
	uv tool install git+https://github.com/smokin-salmon/smoked-salmon@stable
	```
    smoked-salmon has no window or Start menu entry: you type `salmon` in PowerShell (see Initial Setup below).
    If PowerShell says `salmon` is not recognized, run `uv tool update-shell`, then open a new PowerShell window.

#### macOS
1. Install Homebrew (if you haven't already):
    ```bash
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    ```

2. Install system packages using Homebrew:
    ```bash
    brew install sox flac mp3val curl lame
    ```

3. Install uv:
    ```bash
    curl -LsSf https://astral.sh/uv/install.sh | sh
    ```

4. Install smoked-salmon package from github:
	```bash
	uv tool install git+https://github.com/smokin-salmon/smoked-salmon@stable
	```

### 🔹  Initial Setup
smoked-salmon is a command-line program: run every `salmon` command in a terminal (PowerShell on Windows).

1. Run salmon for the first time. With no config, it asks for the two folders it needs (offering to create them),
   the trackers you use and each one's session cookie and API key, writes the config file, prints where it is, and
   offers to check the connection to those trackers. RED and OPS work with an API key alone
   ([what that leaves out](#red-and-ops-without-a-session-cookie)); DIC needs its session cookie:
	```
	salmon-user@salmon:~$ salmon
	No config found at /home/salmon-user/.config/smoked-salmon/config.toml.
	No config yet: a few questions to write one. Ctrl-C stops without writing anything.
	Folder salmon copies albums into, usually your torrent client's download folder (download_directory) [/home/salmon-user/.music]:
	```
	Without a terminal (a script, or Docker without `-it`), it copies the default config to that path instead and
	exits: fill it in, then run salmon again.

2. Edit the `config.toml` file with your preferred text editor to change other settings (every one is documented
   in `config.reference.toml`, next to the default config, and in the [Configuration Wiki](https://github.com/smokin-salmon/smoked-salmon/wiki/Configuration)).

3. Use the `checkconf` command to verify the connection to the trackers again at any time:

	```
	salmon checkconf
	```

4. Use the `health` command to verify that all necessary command line dependencies are installed:
	```
	salmon health
	```

#### RED and OPS without a session cookie
With an API key and no `session`, salmon uploads, searches and downloads `.torrent` files, and sends no request that
needs the cookie:
* The site log is not checked for recent uploads, so an upload the search has not indexed yet is not caught as a dupe.
* The lossy master/WEB report is printed, with the torrent's link, for you to file by hand.
* The spectrals are still uploaded to the image host, and their BBCode is printed for you to paste into the
  torrent's description.
* `salmon report` sends nothing: `--dry-run` prints the text to file by hand.
* `salmon cross-upload` from OPS cannot read whether a torrent is approved as lossy, and asks you.

### 🐳 Docker Installation

A Docker image is generated per release (`:latest`) and on every push to `master` (`:alpha`).  
Feedback on this guide is welcome.

1. Pull the image:

   ```bash
   # Stable release (equivalent to `uv tool install git+...@stable`)
   docker pull ghcr.io/smokin-salmon/smoked-salmon:latest

   # Alpha (built on every push to master, equivalent to `uv tool install git+...` with no `@stable`)
   docker pull ghcr.io/smokin-salmon/smoked-salmon:alpha
   ```

   > The examples below use the `latest` tag. Replace with `alpha` to use the latest development version.

2. Copy the content of the file [`config.toml`](https://github.com/smokin-salmon/smoked-salmon/blob/master/src/salmon/data/config.default.toml) to `config.toml` in a directory on your host server; this directory gets mounted at `/config` in the container.
   Edit the `config.toml` file with your preferred text editor to add each tracker's API key and session cookie ([RED and OPS work with the key alone](#red-and-ops-without-a-session-cookie)) and update your preferences (see the [Configuration Wiki](https://github.com/smokin-salmon/smoked-salmon/wiki/Configuration)).

3. Configure rclone if needed by copying your host's rclone config (`rclone config file` prints its path) into the same directory, as `/config/rclone.conf`.

> The image sets `SALMON_CONFIG_DIR=/config`, so a single mount holds `config.toml`
> (and `rclone.conf`). If you are upgrading an image that mounted
> `/root/.config/smoked-salmon/` directly, that old mount still works, but move
> `config.toml` into the new `/config` mount when you can.

---

### 🔁 Docker Usage

1. **Check Configuration**
   Run the container with the `checkconf` command to verify that the connection to the trackers is working:

   ```bash
   # The -e RCLONE_CONFIG line is optional: only needed if you use rclone features.
   docker run --rm -it --network=host \
   -v /path/to/your/music:/app/.music \
   -v /path/to/your/config:/config \
   -v /path/to/your/generated/dottorrents:/app/.torrents \
   -e RCLONE_CONFIG=/config/rclone.conf \
   ghcr.io/smokin-salmon/smoked-salmon:latest checkconf
   ```

2. **Upload**
   Run the upload command directly (replace `checkconf` with any salmon command):

   ```bash
   # The -e RCLONE_CONFIG line is optional: only needed if you use rclone features.
   docker run --rm -it --network=host \
   -v /path/to/your/music:/app/.music \
   -v /path/to/your/config:/config \
   -v /path/to/your/generated/dottorrents:/app/.torrents \
   -e RCLONE_CONFIG=/config/rclone.conf \
   ghcr.io/smokin-salmon/smoked-salmon:latest up "/app/.music/path/to/album" -s WEB
   ```

### 💡 Shell Alias (Optional)

To avoid repeating the long `docker run` command, add the following alias to your shell configuration file (`~/.bashrc`, `~/.zshrc`, etc.):

```bash
alias salmon='docker run --rm -it --network=host \
  -v /path/to/your/music:/app/.music \
  -v /path/to/your/config:/config \
  -v /path/to/your/generated/dottorrents:/app/.torrents \
  -e RCLONE_CONFIG=/config/rclone.conf \
  ghcr.io/smokin-salmon/smoked-salmon:latest'
```

Then use it just like a native install:

```bash
salmon checkconf
salmon health
salmon up "/app/.music/path/to/album" -s WEB
```

---

### ⚠️ Notes

- **Permission Issues**  
  The container does not manage file ownership for you.  
  If your torrent client is not run as root, or if new uploads are inaccessible, you may need to:
  - Manually adjust file/folder ownership (`chown`) or permissions (`chmod`)
  - Ensure the container and torrent client users are compatible
  - Optionally run containers with matching `--user` flags or add `umask` logic
     ```bash
    user: "1001:100"
    environment:
      - PUID=1001
      - PGID=100
     ```

- **Hardlinks**  
  With `hardlinks = true` (the default), salmon hardlinks the release into `download_directory` instead of copying it. A hardlink cannot cross mounts, even two bind mounts of the same disk, so point `download_directory` at a folder inside the music mount (e.g. `/app/.music/seeding`). Otherwise salmon falls back to a full copy. When any tracker has a `download_directory` of its own, `salmon up` and `salmon cross-upload` ask whether to copy instead (with `-yyy` they copy and say so); `salmon tag` still copies without asking.
  An album whose files already have another hardlink, or that is or holds a symlink (for example a folder your torrent client seeds, hardlinked into your music folder), is never retagged in place: `salmon up` and `salmon tag` work on a real copy, which takes the album's size in disk space, and `salmon compress` and the integrity check's sanitize refuse it.

- **A folder per tracker**  
  Give each tracker its own `download_directory` (see [A folder per tracker](#-a-folder-per-tracker)) inside **one** mount, or salmon can't hardlink between them:

  ```bash
  -v /srv/data:/data
  ```

  with `/data/red` and `/data/ops` in the config. `-v /srv/data/red:/data/red -v /srv/data/ops:/data/ops` does not work, even on the same disk. Check that each folder is inside a mount: salmon creates a missing one, and one that is not mounted is created inside the container and lost with it.
  If your torrent client sees the folders under other paths, set `path_map` on its seedbox: a folder as salmon sees it, and the same folder as the client sees it. One entry covers every tracker's folder inside it:

  ```toml
  [[seedbox]]
  name = "client"
  path_map = { "/data" = "/downloads" }  # /data/red is /downloads/red in the client
  torrent_client = "qbittorrent+http://username:password@qbittorrent:8080"
  ```

  Or use one seedbox per tracker, each with `trackers` and `directory` set:

  ```toml
  [[seedbox]]
  name = "client RED"
  trackers = ["RED"]
  directory = "/downloads/red"  # the path as the client sees it
  torrent_client = "qbittorrent+http://username:password@qbittorrent:8080"

  [[seedbox]]
  name = "client OPS"
  trackers = ["OPS"]
  directory = "/downloads/ops"
  torrent_client = "qbittorrent+http://username:password@qbittorrent:8080"
  ```

- **.torrent Directory Mapping**  
  Depending on how you've set `dottorrents_dir` in your `config.toml`, you may need to map an additional directory for `.torrent` file output. Add:

  ```bash
  -v /your/host/torrent/output:/app/.torrents
  ```

- **rclone Configuration**  
  If you're using rclone features, put your rclone config file (`rclone config file` prints its path on your host system) in the `/config` mount, alongside `config.toml`, and point rclone at it:

  ```bash
  -e RCLONE_CONFIG=/config/rclone.conf
  ```

---

### 📦 Docker Compose

If using Docker Compose, create a `docker-compose.yml` to define your volume mappings and network settings, then use `docker compose run` to execute any salmon command on demand:

```yaml
services:
  salmon:
    image: ghcr.io/smokin-salmon/smoked-salmon:latest
    network_mode: host
    environment:
      - RCLONE_CONFIG=/config/rclone.conf  # Optional: only if using rclone features
    volumes:
      - /path/to/your/music:/app/.music
      - /path/to/your/config:/config
      - /path/to/your/generated/dottorrents:/app/.torrents

```

```bash
# Check configuration
docker compose run --rm salmon checkconf

# Upload
docker compose run --rm salmon up "/app/.music/path/to/album" -s WEB
```

## 🚀 Usage

### 🎨 Terminal Colors
smoked-salmon uses distinct terminal colors for different types of messages:

* Default – General information
* Red – Errors or critical failures
* Green – Success messages
* Yellow – Information headers
* Cyan – Section headers
* Magenta – User prompts

### 🔧 CLI Mode
smoked-salmon runs in CLI mode, or in your browser with `salmon web` (see below). The spectral review in `up` also launches a small web server. Quick start usage instructions can be found on the [Wiki Usage page](https://github.com/smokin-salmon/smoked-salmon/wiki#usage).

The examples below show how to run smoked-salmon directly. If you're using Docker, you'll need to adjust them accordingly, but the underlying principles remain the same.

To see the available commands, just type:
```bash
salmon
```

To test the connection to the trackers, run:
```bash
salmon checkconf
```

To check the status of salmon's command line and config dependencies, run:
```bash
salmon health
```

To start an upload (with the WEB source):
```bash
salmon up /data/path/to/album -s WEB
```

If you know the store page of the release, give it with `--source-url` and add `--skip-search` to take the
metadata from that page without searching the stores (the review that follows is unchanged). If the page is
not one salmon scrapes, or the scrape fails, salmon searches as usual:
```bash
salmon up /data/path/to/album -s WEB --source-url https://www.qobuz.com/us-en/album/... --skip-search
```

When a CD FLAC with a rip log goes into an existing group on RED or OPS (with `salmon up` or `salmon cross-upload`),
salmon fetches the logs of the group's CD FLACs that have your number of FLAC files, in every edition, and compares
their TOC and peaks with yours against that tracker's reporting thresholds. Under the torrent list it names each
torrent within them: a likely dupe when its log scores 100 or yours no higher, or a likely trump if the tracker scores
your log higher than its (salmon scores yours with cambia). For any torrent within them it asks "Upload anyway?"
(default yes; not asked with `-yyy`, nor when the torrent is already named a dupe risk), and a no makes abort the group
question's default. A CD FLAC of the group with your number of files and no log is named too, without a question: if
it is the same mastering, your logged rip would likely trump it. It only warns: moderators still decide. It sends at
most 4 of these requests to a tracker per upload, and one more for the group when the search result lists no files.
`salmon up --skip-log-check` skips it, and `compare_rip_logs = false` under `[upload]` turns it off for both commands.

On RED and OPS, salmon treats a 24-bit FLAC at up to 96 kHz and one at 176.4 or 192 kHz as two formats: having one
does not stop the other going up, and a 24/192 gets its 24/96 conversion only when the edition has none at up to
96 kHz. The trackers do not give a torrent's sample rate, so salmon reads it from the torrent's description, folder
name and edition title. When those don't settle it and you upload only the missing formats (`m`), or cross-upload
conversions, salmon shows the torrent and asks which it is, once. With `-yyy`, or if you don't know, it counts as
already there, and salmon says so. So it does for the conversions offered after a FLAC upload or with
`--skip-flac-upload`, without a question: the picker leaves the 24/96 out, and you can still pick it by number. This
sends no request of its own.

If the FLAC torrent is already in an existing group, skip re-uploading it and
select the lower formats to transcode and upload:
```bash
salmon up /data/path/to/album -s WEB -g GROUP_ID --skip-flac-upload
```
This only works from a lossless FLAC. The album folder is never modified, since it is most likely the
one seeding that FLAC: salmon copies it into `download_directory/.salmon-staging`, works on the copy,
and removes the copy when the run ends. The transcodes land in `download_directory` as usual, or in the tracker's
own one when it has one.

The transcode descriptions link to the group's FLAC in this release's edition (same media, encoding,
year and edition title, as reviewed; the catalogue number is not compared, since sites and uploaders
write it in different conventions); if there are several, salmon asks which one (with `-yyy` it
stops). When the only 24-bit FLAC there is known to be at the other sample rate (see above), the transcodes still go
into its edition, but say they were made from your own FLAC. Formats the edition already has are flagged as a dupe risk and left out unless you pick them
by number.

When the edition has no such FLAC at all, for example when you have a 24/192 rip and want to upload only the 24/96
made from it, salmon names the group and the edition it looked for, and asks whether to upload transcodes of your own
FLAC there. Check the edition first: a wrong year, edition title or group looks the same. The default is no, and
`-yyy` stops. After a yes, the FLAC itself is still not uploaded, and the descriptions say the transcodes were made
from your own FLAC.

The link is only made when your audio files are that FLAC's: the same names and exact sizes as its file list,
compared before salmon changes anything (other files, such as the cover or the log, do not count). When they
differ, salmon shows the torrent and the first differences, and asks whether your files are the same rip anyway
(a retagged or renamed copy differs too). The default, and the answer with `-yyy`, is no: the transcodes still go
into that edition, but their descriptions say they were made from your own FLAC, with no link. The same check runs
when you answer `m` at the group question to upload only the formats a tracker's edition is missing.

On RED and OPS, when the one torrent of the edition that holds a format is flagged trumpable, salmon shows it with the
reason, and asks whether to upload yours to replace it (default no). Say yes only if yours does not have that fault:
salmon can't check it. **You then have to report the old torrent yourself, or yours is deleted as a dupe.** salmon sends
no report: once yours is up, and again at the end of the run, it prints the report page, both links and a line to paste.
It asks for each conversion the run makes by default, with `m` and after a FLAC upload too, and also with
`--conversions`, which otherwise asks nothing. One it doesn't make by default can still be picked by number. `-yyy`
never replaces a torrent. On RED, salmon sends one request before a question to read the reason, at most 4 in a run:
after that it still asks, and says that the reason is not known.

For a Vinyl or Cassette source, whatever you upload, salmon asks for the rip's lineage (turntable or deck, cartridge,
preamp, converter, software) instead of notes. The editor opens on the text of the album's lineage file: the one
`.txt` file with "lineage" in its name, or else the only `.txt` file, of at most 20,000 bytes. The file is only read.
What you save goes on top of every torrent description of the run. When FLAC transcodes are described as made from
your own FLAC and you gave no lineage, OPS gets only the MP3s, and RED gets everything, with a warning. `-yyy` asks
nothing and never uses the file, so OPS then gets only the MP3s.

After a FLAC upload, salmon offers its conversions: a 24-bit or 16-bit downconversion, MP3 320 and MP3 V0. To
choose which are selected by default, and made with `-yyy`, name them in the config (`conversions` under
`[upload]`; `[]` makes none and asks nothing). To make some for one run, without being asked:
```bash
salmon up /data/path/to/album -s WEB --conversions 16bit
```
Give `24bit`, `16bit`, `320` or `V0`, comma-separated, or `none` or `all`. Formats the edition already has are
left out, except that salmon asks about one whose torrent is flagged trumpable (see above). Without `--conversions`,
the picker lists every offered conversion, to be picked by number, only when
`upload.conversions` names one on offer; the config only changes the default answer.

To see what an upload would send, without sending anything, add `--dry-run`:
```bash
salmon up /data/path/to/album -s WEB --dry-run
```
salmon goes through the whole upload (checks, prompts, review, torrents, transcodes) on a copy of the album
in `download_directory/.salmon-staging`, and prints each upload's form (secrets masked), the torrent's files
and piece size instead of sending it. It only reads from the tracker (the login check and searches), uploads
no image (the form shows a placeholder for each image URL), copies nothing to a seedbox and adds nothing to a
torrent client. The copy, with its torrent files and transcodes, is removed when the run ends.

To upload a torrent that is on RED, OPS or DIC to another of them, from the files you already have:
```bash
salmon cross-upload 123456 RED OPS
```
Give the source torrent's ID, URL or `.torrent` file, up to 5 per run, then the source and target trackers.
The torrent's files must be there unchanged, in `download_directory/<the torrent's folder>` (or give the folder
with `--path`). A file the torrent doesn't list (an `origin.yaml` you keep, say) is left out of the new torrent, its
conversions and any copy salmon makes of the folder, and the plan names it; it is never moved or changed. An audio
file or a `.log` it doesn't list is refused instead, as salmon reads every one in the folder. When the source
tracker has a `download_directory` of its own, salmon looks there first, then in the global one; a folder found there whose files are not the torrent's is refused, not skipped. salmon first reads each torrent and checks its files, its log and its images, and shows the
plan. The files are checked against the source torrent's pieces, so an album still downloading (its files
already at full size) is not uploaded: for an ID or URL, salmon downloads the source `.torrent` once (through
the tracker's API with its API key, otherwise with its session cookie; never with a freeleech token). When pieces differ, salmon says how many and asks whether to go on (default no;
`-yyy` stops). From DIC, only a `.torrent` file INPUT gets this check; by ID or URL its files are checked
by size only, and the plan says so. Then, for each release, it checks the target for duplicates as `up` does and uploads it with the
source's group and torrent data. The album folder is never changed. The new torrent seeds from the same files, or,
when any tracker has a `download_directory` of its own, from the album hardlinked or copied into the target's folder
(the plan shows where). A release whose folder there is declined is skipped, and the command then exits with 1. A
conversion that you keep from being overwritten at "Delete it and re-transcode?" (or that `-yyy` keeps) is left out
without changing the exit status, as is one that can't be made. One whose upload fails stops the run, with 1.
An rclone seedbox only gets the new torrent, not another copy. `--dry-run` reads from both trackers and sends
nothing. A cross-upload to DIC is never marked Self-purchased, Self-rip or Exclusive (it is a re-post, so it is
not asked), and a 24-bit one gets its sample rate as `up` sends it. DIC's support follows chodeus's fork: its
rules and answers have not been checked against DIC itself.

An upload into an existing group sends no cover: the group has its own. A new group gets the source group's cover,
unless the target cannot show it: it is on ptpimg.me, which has shut down, or on a tracker's image host that the
target's pages cannot show (one on the source tracker's own site is rehosted instead). salmon then asks for another:
the folder's cover (or the one embedded in the files), an image URL, none, or stop. A description image on a
tracker's image host that the target cannot show, outside the source tracker's own site, still stops the release. An
image on one of salmon's image hosts that the target shows is sent as that URL; any other is downloaded and uploaded
to your cover host for the target. No local file can be typed there: put it on an image host and give its URL.
`-yyy` takes the folder's or the embedded cover, and stops without one.

To upload a FLAC torrent's missing conversions to its own tracker, name that tracker twice:
```bash
salmon cross-upload 123456 OPS OPS --conversions V0,320
```
salmon reads the torrent and checks its files as above, then reads its group once and leaves out each conversion its
edition already has (the plan says which, with its torrent). The others are made from the files, into
`download_directory` (the tracker's own, when it has one), and uploaded into the torrent's group under its edition
as the tracker words it, each citing the source torrent. A RED torrent filed as an original release has no edition
fields: its conversions go up as `salmon up` sends them, as the group's year, label and catalogue number, and the
plan says so. The torrent's own format is never uploaded again, and the album folder is only read. Say which
conversions with `--conversions`, `--transcode`, `--downconvert` or `--all`: without one, or with `--group-id`, the
command refuses. When every one asked for is already up, salmon says so, sends nothing more and exits with 0. One
that can't be made is left out, and the command then exits with 1 once the others are up. Two torrents of one
edition given together upload a conversion they both miss once: the first one given makes it, the second only if
the first's could not be made.

To run every check on an album folder before uploading it, without starting an upload:
```bash
salmon check all /data/path/to/album
salmon check all /data/path/to/album -t RED,OPS --report
```
It prints one row per check (integrity, MQA, upconvert, rip logs, tags, sample rate, path length, provenance,
frequency analysis, the Do-Not-Upload lists, and with `-t` a dupe search): `OK`, `WARN`, `BLOCK`, or `INFO` when
the check does not apply. It exits with 1 when a row is `BLOCK`, so it can be scripted. It only reads: nothing in
the folder is changed, even in `library_dirs`. Without `-t` it contacts no tracker and applies RED's and OPS's
rules; with `-t`, each named tracker gets the dupe search `up` sends (a search gives a sample rate only when the
edition title names it, so any other 24-bit FLAC found on RED or OPS is a `WARN` that it may be the same one).
`--report` adds a plain-text summary to paste into a tracker help thread; it names the album folder and no other
path. It is advisory: `up` runs its own checks.

`salmon up` exits with 0 when everything it set out to upload went up, 1 when no tracker can have taken an upload (a
retry is safe, keep the album), 2 on a usage error, and 3 when a tracker may have taken one, or refused one (a torrent
is up, an upload was refused or an outcome is unknown: don't retry the whole run, and don't delete the album). A failed
seedbox copy or client add is a 3.

You can get help directly from the CLI by appending --help to any command. This is especially useful for the up command which has a lot of possible options.

### Request lossy approval after uploading

Run `salmon report 12345 --tracker RED` or pass a RED or OPS torrent permalink to report your own FLAC upload. RED selects Lossy WEB or Lossy Master from the torrent’s media. OPS uses one approval category.

Submitting needs the tracker's session cookie.

Add `--folder PATH` to upload spectral evidence before final confirmation. Use `--dry-run` to preview the report without contacting the tracker. The same workflow is available under **Tools → Lossy approval report**.

### 🌐 Spectral Viewer for `up`
When `up` reaches spectral review, it starts a small web server and prints the link to the spectrals page (by default `http://localhost:55110/spectrals`); the server stops when you continue. If salmon runs on another machine or in Docker, set `display_host` under `[upload.spectrals_viewer]` to that machine's address so the printed link works. Set `native_spectrals_viewer = true` to open the images locally instead: in a terminal that speaks the Kitty graphics protocol (kitty, Ghostty, WezTerm...), salmon shows them in the terminal itself, a track at a time (← and → move between tracks, Enter goes on, q stops early), and this works over SSH too; elsewhere it opens feh (or, without feh, your desktop's default image viewer), Quick Look or the default Windows viewer. Set `terminal_spectrals_viewer = false` to always use those. This viewer is separate from `salmon web` below.

### 📂 A folder per tracker
By default every tracker seeds from `download_directory`. To give a tracker a folder of its own:
```toml
[directory]
download_directory = "/data"
hardlinks = true

[tracker.red]
download_directory = "/data/red"

[tracker.ops]
download_directory = "/data/ops"
```
A tracker without the key uses the global folder, and with no key set nothing changes. With one set:
* `salmon up /data/in/Album -t RED,OPS` renames the album into `/data/red`, the first tracker's, then makes the same
  folder in `/data/ops` just before the OPS upload. `salmon cross-upload` makes it in the target's folder.
* Those folders are hardlinks, or copies with `hardlinks = false`. An album in `library_dirs` is always copied. Where
  a link can't be made, salmon asks whether to copy, once for each folder it makes (default yes).
* Where `salmon up` or `salmon cross-upload` puts an album or a finished conversion, a folder already there is never
  replaced or merged: salmon names it and doesn't ask. For the first tracker the run stops, a later tracker is
  skipped, and `salmon cross-upload` skips that release and exits with 1. So a retry after a failed upload finds the
  folder the last run made: move it away, or run `salmon up` on that folder with `-t` naming its tracker.
* Each folder is built under a hidden `.salmon-placing-*` name beside it and renamed into place once whole. A killed
  salmon can leave that folder behind, or a placed conversion without the note of how it was made.
* Ctrl-C (Cancel in salmon web) before the new folder is moved in leaves nothing behind. During a copy it takes
  effect when the copy ends: press Ctrl-C again to stop at once.
* When the first tracker refuses the release before anything is sent to it (its files, its Do-Not-Upload list, or a
  failed dupe search), the album salmon renamed into its folder follows the upload: just before the next tracker's
  turn, it is moved into that tracker's folder, where its torrent seeds from. Only a rename on one filesystem moves
  it: across mounts it stays where it is, salmon prints its path, and the next tracker's folder is made from it as
  usual. If no tracker takes the release, it stays in the first tracker's folder, and salmon says so. A folder you
  gave salmon is never moved.
* A tracker whose folder would be the album the run started from is skipped: to upload to it, put it first with
  `-t`, or use `salmon cross-upload`. Nothing is put in a folder that is or holds one of these directories.
* Two questions still delete as soon as you say yes: `salmon tag`'s "replace it?" and a conversion's "Delete it and
  re-transcode?". The second is never asked of the album the run started from, another release of the same
  cross-upload, or a folder the run made: salmon refuses that conversion instead. Any other folder with the
  conversion's name may be seeding: read the path before you say yes.
* Conversions are made once, in the folder of the first tracker that uploads them, and are known by the album they
  were made from. Started on another tracker's copy of that album, salmon doesn't take them for that album's and
  says to remove them: don't, if they seed. Start from the first tracker's folder.
* A local seedbox without a `directory` gets the tracker's folder as save path, translated by its `path_map` if the
  client sees it under another path. One with a `directory` can't serve trackers with different folders: salmon
  refuses that config at start.
* `remove_source_dir` keeps the album when a tracker was skipped over a folder that is the album, holds it, or is or
  holds a symlink into it. It only looks at the folders trackers were skipped over, and not for symlinks in a whole
  download directory: any other symlink to the album leads nowhere once it is removed. Neither it nor
  `[d]elete music folder` ever deletes one of these directories or a folder that holds one.
* `salmon tag`, and `salmon transcode` and `salmon downconv` run on their own, still use the global folder where
  they used it before.
* The folder is created on first write. It must not be inside a `library_dirs` entry or hold one, nor be inside
  `tmp_dir` with `clean_tmp_dir` on.

### 🖥️ salmon web
`salmon web` is salmon in your browser. Each page starts the same code as the matching CLI command, so it does the
same checks, asks the same questions (as questions in the page) and sends the same requests. It offers nothing the
CLI cannot do.

The pages:
* **Dashboard** – the salmon version, which command line tools (`flac`, `sox`, `lame`, ...) are installed, free space
  in your folders, and a button for the tracker connection check. The check runs only when you press it.
* **Folder browser** – pick an album folder inside `download_directory` (the global one, or a tracker's that exists)
  or `library_dirs`: one with audio files in it or in its disc folders. A job uses only the folder you select or type, shown with a count of its audio files
  before you start; a folder a job would refuse says why, and Start stays off. Browse opens at the folder in the
  box, else at the last folder you browsed.
* **Upload** – `salmon up`, with its options and dry run.
* **Spectrals** – make and view an album's spectrals, and upload them to the spectrals host.
* **Checks** – `salmon check all`. Pick trackers to add the dupe search.
* **Convert** – transcode, downconvert and compress.
* **Tag** – `salmon tag`.
* **Search** – look up an album in the stores and read its metadata.
* **Tools** – the description generator (`salmon descgen`), image uploads (`salmon images up`), and approval reports for eligible self-uploaded RED/OPS FLAC torrents (`salmon report`). An optional album folder supplies full and zoomed spectral images for the report. The images go to the configured spectral host before final confirmation. Without a folder, only the comment and optional source URL are included. Print-only skips spectral generation and stays offline.
* **Settings** – each tracker's session cookie and API key: paste a new one, and salmon saves it in your config
  file, keeping its comments, then runs the connection check. Jobs started after a save use it, with no restart. The
  page shows whether each is set, never the value. Opened over plain HTTP from another machine, it warns that a
  save sends the cookie unencrypted and asks again before saving. The number of files a job processes at once
  (`simultaneous_threads`) is there too. Any other change to the config still needs a restart.
* **Cross-upload** – `salmon cross-upload`, from torrent IDs or URLs. While one runs you can start another, and the
  page lists the others that are still going.
* **Jobs** – every job with its live log, the questions it waits on, and a cancel button.

While a job works on an album's files, its card shows a progress bar on every page. For a conversion it also shows
how many seconds of audio are made per second ("26x real time") and about how long is left, and each format's speed
stays on the card once it is done: compare them after changing **Files processed at once** in Settings.

<p align="center">
  <img src="docs/images/web/02-upload-question.webp" alt="The Upload page during a dry run: the job waits on the metadata review question, the same one salmon up asks in the terminal, with the job's log below it" width="100%">
  <br>
  <em>An upload dry run waiting on the metadata review, with its log below the question.</em>
</p>

<details>
<summary>More screenshots</summary>

<table>
  <tr>
    <td width="50%">
      <img src="docs/images/web/01-dashboard.webp" alt="The Dashboard: the salmon version, the tracker connection check with both trackers passing, free space in the configured folders and the command line tools found" width="100%">
      <br><em>Dashboard</em>
    </td>
    <td width="50%">
      <img src="docs/images/web/03-search.webp" alt="The Search page: results from several metadata sources for one album, and the metadata of one release opened above them" width="100%">
      <br><em>Search</em>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="docs/images/web/04-spectrals.webp" alt="The Spectrals page: the full, spectrum and zoom images of the first track, made by sox, with the job asking you to look at them" width="100%">
      <br><em>Spectrals</em>
    </td>
    <td width="50%">
      <img src="docs/images/web/05-convert.webp" alt="The Convert page: a finished downconversion to 16-bit with its log open" width="100%">
      <br><em>Convert</em>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="docs/images/web/06-checks.webp" alt="The Checks page: the verdict of each check on an album folder, including the dupe search on one tracker" width="100%">
      <br><em>Checks</em>
    </td>
    <td width="50%">
      <img src="docs/images/web/07-tools.webp" alt="The Tools page: the description generator's BBCode for an album's tracklist" width="100%">
      <br><em>Tools</em>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="docs/images/web/08-cross-upload.webp" alt="The Cross-upload page: the plan for one torrent from one tracker to another, waiting for the go-ahead" width="100%">
      <br><em>Cross-upload</em>
    </td>
    <td width="50%">
      <img src="docs/images/web/09-jobs.webp" alt="The Jobs page: finished jobs, a running job with its live log open and a job waiting on a question" width="100%">
      <br><em>Jobs</em>
    </td>
  </tr>
</table>

All screenshots show made-up data: a synthetic album, and local fake trackers and stores.

</details>

Start it with:
```bash
salmon web
```
It listens on `127.0.0.1:55155`. Use `--host` and `--port` to change that, or set `host` and `port` under `[web]`.

**Login.** A token is always required. On `127.0.0.1`, if you set none, salmon makes a new one at each start and
prints a login link; open it and you are in. On any other address salmon refuses to start without a token. Set it in
the environment (`SALMON_WEB_TOKEN`, which wins) or as `token` under `[web]`. It must have at least 32 characters.
To make one:
```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Also under `[web]`:
* `allowed_hosts` – the names or addresses your browser uses to reach salmon web, besides `localhost` and the bind
  address. A request with any other `Host` is refused. Example: `allowed_hosts = ["seedbox.lan", "192.168.1.20"]`.
* `max_jobs` – how many jobs run at once (default 2). The others wait in line. Only one job at a time works on a
  given album folder.

**Safety.**
* salmon web speaks plain HTTP. On any address but `127.0.0.1`, your token and login cookie cross the network in
  clear. Reach it through a reverse proxy that does TLS and passes the `Host` header on, through an SSH tunnel, or
  over a VPN, unless you trust the whole network. Do not put it on the open internet.
* The browser can list, and start jobs on, folders inside `download_directory`, each tracker's own
  `download_directory` that exists, and `library_dirs` only. Everything in those folders is visible to anyone with
  the web token, so don't set a tracker's to a broad folder such as `/srv`. A tracker's folder, or one that holds it,
  is never itself an album. One inside a `.torrent` or seedbox folder can't be used from the web.
* A job is refused on a folder that holds a symlink anywhere in it (or a Windows junction), since the copy salmon
  uploads from and the torrent would take what the link leads to, and on a folder of `.torrent` files or a local
  seedbox's, or one that holds one. Hardlinks are fine. `salmon up` follows links, as before.
* A library album is never changed in place, nor is an album that shares files with another folder through a hardlink.
  Jobs that retag, rename or delete work on a copy in `download_directory`, which an upload then renames into the
  first tracker's folder.
* The web sends the same tracker requests as the CLI, under the same per-account rate limit, shared by all running
  jobs. The web adds no retries of its own.
* When a request that changes something may have reached the tracker but salmon did not get the answer, the job ends
  as "unknown outcome". Check the site before you try again.
* Jobs fetch public addresses only (release URLs you paste, covers). If you use a `[proxy]`, a name that the proxy
  resolves to a different address than this machine does is not covered by that check.
* Image uploads take image files only.
* Secrets from your config, and the authkeys, passkeys and image host keys your trackers send, are hidden in the logs, questions and results the browser gets.
* Jobs and their history live in memory. A restart loses them.

**Docker.** The image already exposes port 55155. Add a service to your compose file next to the CLI one:

```yaml
services:
  salmon-web:
    image: ghcr.io/smokin-salmon/smoked-salmon:latest
    command: web --host 0.0.0.0
    ports:
      - "55155:55155"
    environment:
      - SALMON_WEB_TOKEN=${SALMON_WEB_TOKEN:?set SALMON_WEB_TOKEN}
    volumes:
      - /path/to/your/music:/app/.music
      - /path/to/your/config:/config
      - /path/to/your/generated/dottorrents:/app/.torrents
```

Put the token in an environment variable or an `.env` file next to the compose file, not in the compose file itself.
Add the name or address you type in the browser to `allowed_hosts` in `config.toml`, for example
`allowed_hosts = ["192.168.1.20"]`, or the page answers "This host name is not allowed". With `network_mode: host`
instead of `ports`, leave `--host` at its default: salmon then listens on the host's `127.0.0.1` only, so use an SSH
tunnel or a reverse proxy on that machine. Keep the service on a trusted network or behind a TLS proxy, as above.

## 🔄 Updating

For **normal installs**:
```bash
uv tool upgrade salmon
```
It keeps what you installed: an install made with `@stable` gets the latest release, one made without it gets the latest `master` (see Install smoked-salmon to switch).

If it says the current Python version does not satisfy `Python>=3.13` (an install made on Python 3.11 or 3.12),
run this once; uv downloads Python 3.13 if it's missing:
```bash
uv tool upgrade salmon --python 3.13
```

For **manual installs**:
```bash
cd smoked-salmon
git pull
uv sync
```

For **Docker users**:
```bash
docker pull ghcr.io/smokin-salmon/smoked-salmon:latest
```

## 📞 Support
For bug reports and feature requests, use GitHub Issues. Or use the forums.


## 🎭 Testimonials
```
"Salmon filled the void in my heart. I no longer chase after girls." ~boot
"With the help of salmon, I overcame my addiction to kpop thots." ~b
"I warn 5 people every day on the forums using salmon!" ~jon
```

## 🎩 Credits
* Originally created by [ligh7s](https://github.com/ligh7s/smoked-salmon). Huge thanks!
* Further development & maintenance by elghoto, xmoforf, miandru, redusys, kyokomiki and others. Keeping the dream alive.
* Docker image build workflow and update notification mechanisms heavily inspired from the awesome work of Audionut on his [Upload Assistant tool](https://github.com/Audionut/Upload-Assistant) !
