# 0010. An upload runs the user's scripts at two points, and a late one may not touch the audio

- **Status:** Accepted
- **Date:** 2026-12-04
- **Links:** #1225

## Context

Users have habits of their own (renaming a `.cue` after an EAC run, adding checksums), and asked for a way to run a
program on the album folder while `salmon up` works on it, instead of a setting for each habit (#1225).

Such a program can change files after salmon has checked them, and what goes up is on the user's account. It also runs
with whatever salmon gives it, and salmon holds tracker cookies, API keys and passkeys.

Three places for the late script were weighed:

- **A. Right after the "upload the torrent?" question, before anything is uploaded.** A script that fails costs
  nothing: no image is on a host and no torrent is up. It runs once, however many trackers follow.
- **B. In the first tracker's turn, just before its torrent.** The cover and the spectrals are then where they are
  today. A failure leaves unused images on the hosts, and salmon has to remember across trackers that it ran.
- **C. Each time a torrent is made.** The later trackers' folders are hardlinks to the first, which seeds by then: a
  script would change files under a torrent.

## Decision

1. `[upload.scripts]` has two keys, each a list (a program, then its arguments). `pre_upload` runs on the folder
   `staged_source` gives, before salmon reads anything in it, so it may change anything: every check comes after it.
   It may not leave the album sharing files with another folder (a backup made with hardlinks, say), as salmon's tags
   would go into both. `pre_torrent` runs at A on the album, and on each conversion before its first torrent.
2. `pre_torrent` may change any file but the audio. An audio file added, removed, renamed or changed by a single byte
   stops that folder's upload, compared by content, as a program can put a date back. By then the tags are reviewed,
   the integrity check has passed and the tracklist is built. The other files are checked again: the folder structure
   always, the logs of a CD if one changed.
3. It runs only on a conversion this run made: a torrent may seed from one that was there already. A new conversion
   is removed when anything fails between its first file and the end of the script, or the run is cancelled there: the
   next run would find it finished, and upload it without the script. A salmon that is killed can't remove it.
4. A script gets the folder's path as its last argument, a few `SALMON_*` variables (the stage, the media, the format,
   the conversion, whether it is a dry run), and salmon's environment without salmon web's token. It gets no tracker,
   no secret and no input. It is started from the list, never through a shell, and in an empty folder: some programs
   load code from their working directory, and salmon may have been started in the album, which is often downloaded.
5. A script that fails stops the upload, or leaves its conversion out. The user may fix it and run it again, so that a
   failure does not cost the review. There is no timeout: cancelling the run stops the script and what it started. What
   it left running when it ended is stopped too, after a second, as it could change files salmon has checked. That
   goes by process group, so a program that detached itself is not seen. On Windows only the script itself is stopped,
   and what it left running is not known: there the script has to wait for what it starts.
6. A dry run runs the scripts, on its copy of the album, and tells them so. It is where a user tries a new one. salmon
   says that it can't tell what they send.
7. A scene release runs neither. `cross-upload` runs `pre_torrent` on the conversions it makes, and nothing on its
   album, which must stay what the source torrent holds. An album that gets no torrent is left alone too, as it may be
   seeding, and only its conversions get the script: with `--skip-flac-upload`, and when the run's only tracker holds
   the album's format and gets the missing ones (#1169). When another tracker can follow, it runs on the album: what
   that one holds is only asked in its turn, after the first tracker's uploads, and A is before them.
8. The scripts are set in the config file only. salmon web runs them and has no way to set them, so its token never
   lets anyone choose a program that runs on the machine.

## Consequences

- With `pre_torrent` set, salmon downloads a cover that is to stay and moves its spectrals out of the album before the
  script runs, earlier than without it. With nothing set, nothing moves.
- A late script that retags or re-encodes is refused: that belongs in `pre_upload`. Allowing more later would break no
  one's script, and allowing less would.
- The audio files of each folder are read in full twice when `pre_torrent` is set. The album's other files are
  copied first where the review's rename hardlinked them to the album given, so that a script that writes into a rip
  log does not change the only other copy of it. With `remove_source_dir` on, an album given whose file the script
  edited is then kept, as it holds the only original. The audio stays linked: a script that writes into it all the same
  changes the album given too, and the error says so.
- What `salmon web` prepares for a queued upload is made before `pre_upload` runs. It is dropped for a file whose size
  or date changed since, as for any change made while the upload waits.
- A conversion starts from the album as `pre_torrent` left it, so a checksum file of the FLACs is copied into the MP3
  folder, and the script has to replace it there.
- A script after the upload (with the torrent's link), metadata passed as JSON, and scripts per tracker are left out
  until someone needs them.
