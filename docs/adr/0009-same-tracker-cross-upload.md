# 0009. cross-upload with the same tracker twice uploads only the missing conversions

- **Status:** Accepted
- **Date:** 2026-12-01
- **Links:** #1221

## Context

A user with a FLAC torrent on a tracker, its files seeding, wants its V0 and 320 uploaded into the same group and
edition (#1221). `salmon cross-upload` already reads a torrent from its tracker, checks the files on disk against
it, and uploads conversions made from them. But it refused the same tracker as SOURCE and TARGET, because every run
first uploads the source torrent's own format to TARGET: on the same tracker, that upload is a dupe of the torrent
it started from.

The closest way to do it was `salmon up PATH --group-id ID --skip-flac-upload --conversions V0,320`. That run
looks the release up in the stores and asks the edition questions again, although the source torrent already says
which group and edition it is.

Three ways to offer it were weighed:

- **A. The same tracker twice in cross-upload** (`salmon cross-upload 123 OPS OPS --conversions V0,320`) means
  "only the conversions". The command already has the conversion options (`--conversions`, `--transcode`,
  `--downconvert`, `--all`), `--path`, several INPUTs, `--dry-run` and `-yyy`. salmon web's cross-upload form
  already lets a user pick the same tracker twice: only the server refused it.
- **B. A command of its own** (`salmon transcode-upload 123 OPS`). Its help is clearer, and no option it takes is
  meaningless. It needs a new web job and form, which is a front-end change, and a second copy of the option
  handling.
- **C. A flag on cross-upload** (`--conversions-only`). It would be required exactly when SOURCE == TARGET, so it
  adds nothing to A.

## Decision

1. `salmon cross-upload INPUT... TRACKER TRACKER` with the same tracker twice uploads, for each INPUT, only the
   requested conversions that the source torrent's edition does not hold yet. They go into the source torrent's
   group, under its edition as the tracker words it. The source's own format is never uploaded. A torrent filed as
   an original release (RED's `remastered: false`) has no edition fields of its own. Its conversions go up as
   `salmon up --skip-flac-upload` sends them, with the group's year, label and catalogue number, and the plan says
   so: refusing would leave out older RED groups.
2. A conversion option is required: without one, the command refuses before any request. `--group-id` is refused
   too, because the group is always the source torrent's.
3. A requested conversion that the edition already holds is skipped, as `--all` skips one, and the run does not
   stop for it. A run where nothing is missing sends nothing more, transcodes nothing, and exits 0. A conversion
   that could not be made or placed fails the run with 1 once the others are up: here the conversions are the whole
   run, unlike a cross-upload, where they follow the torrent and are only left out.
4. What is held is decided from one read of the group, before the plan is shown.
5. The logic lives in a module of its own, `salmon.same_tracker_conversions`, which `run_cross_upload` hands the
   case to. salmon web runs it through the same cross-upload job.

## Consequences

- `cross-upload` has two modes, chosen by whether the trackers are the same. Its help and the usage errors say so.
  The name now covers a run that crosses no tracker.
- The checks that only matter for a new torrent of the source's format are not run in this mode: the dupe search,
  the log check, the 16-bit/48 kHz rule, the album description, the image rehost and the edition lookup. The
  Do-Not-Upload check stays, because it sends nothing.
- A conversions-only run between two different trackers (a FLAC on RED, its V0 into OPS's group) is not covered.
  It would need TARGET's dupe search and edition matching again, so it would be a decision of its own.
- A separate command (B) stays possible later, if the two modes grow apart. It would supersede this record.
