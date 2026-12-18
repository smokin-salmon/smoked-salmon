# 0011. A last look at every file tag before the torrent, in the editor and in salmon web

- **Status:** Accepted
- **Date:** 2026-12-18
- **Links:** #1259, #1281, amends [0006](0006-typed-questions.md) section 2

## Context

salmon shows and edits only the tags it manages, through the metadata review. Lyrics, custom fields and the comments
stores put in files are never shown. A user running salmon over SSH on a headless server wants one last look at
every tag of every file before the torrent is made, with the option to edit or remove any (#1259). The one way today,
`prompt_puddletag`, opens a desktop tag editor, which such a server does not have.

The edit has to read the same in the CLI and in salmon web (ADR 0004: the web offers nothing the CLI cannot), and it
writes into the user's files, which may be in `library_dirs` (#531).

Weighed and ruled out:

- **Refusing edits to the tags the upload form is built from** (album, album artist, date, label, catalogue number,
  genre, the review as a comment). They belong to the metadata review, but a user may have reasons to edit them in
  the files, and refusing would send them back to puddletag.
- **Carrying those edits back into the metadata.** It works for a title or a label, not for artists with roles.
- **Every tag in every file's block.** About 300 lines for 20 tracks, and removing a tag from all of them takes 20
  deletes.
- **A web-only answer applied by its own routine.** Two sets of rules for what an edit means.

## Decision

1. **Where.** One step, right after the retag and the tag check (`check_tags`, and puddletag when it is on), before
   the tag rules, the recompress, the renames, the folder check, the integrity check and "upload the torrent?", in
   `salmon up` (`edit_metadata`) and `salmon tag` (`run_tag`), so in salmon web's upload and Tag pages too. The renames
   read the files' tags, so a file follows an edited title; the conversions are made later from the album's files, so
   they carry the edits; `pre_torrent` (ADR 0010) comes after, unchanged. Answering No at the upload question re-runs
   the metadata step and the retag, which writes salmon's fields back (offering to keep the files' values, #1240), and
   the step opens again. Never for a scene release.
2. **When.** `[upload] edit_file_tags`: `"never"` (the default: nothing changes for any config), `"ask"` (one question
   first, default No, naming the tags salmon does not write) or `"always"`. Skipped under `-yyy` and `yes_all`. Three
   values from the start, so adding the question never changes an existing key's type (ADR 0005).
3. **Formats.** FLAC (Vorbis comments) and ID3 (MP3, DSF, DSDIFF). An album holding any other file (M4A) or mixing
   the two is skipped, with one line.
4. **The text form.** An `[all files]` block for each tag every file has with the same values in the same order, then
   a block per file with its own; a file's tags are its `[all files]` lines, then its own. `KEY=value`, a key on two
   lines holding two values; in a value `\n`, `\r` and `\\` are the only escapes, so the text holds no carriage return
   of a value and survives editors and browsers that rewrite line endings. FLAC keys are the comment names as stored,
   compared ignoring case; ID3 keys are mutagen's (`TIT2`, `TXXX:<name>`, `COMM:<name>:<language>`), with a legend.
   salmon's tags come first, in the order it prints them, then the others under a "not written by salmon" label, long
   values last in each group. Whether a tag is salmon's is decided by its key alone.
5. **Shown, never written.** Pictures, binary and paired ID3 frames, and any tag a text line would not give back as it
   is (a control character, a description holding `=`) are shown as `#!` lines and kept, whatever the text says. A
   key with one such value is shown whole that way.
6. **Refused, back in the editor at once with the error on its line:** a line the form can't read, a block naming no
   file, a file with no block, a key the format can't hold (or one the file shows as `#!`), a value the frame can't
   hold, and taking TITLE, ARTIST, ALBUM or TRACKNUMBER (COMPOSER on a classical release) away from a file that had
   it. Leaving without saving keeps the files and goes on; it never aborts the run.
7. **Written.** A save that changes nothing writes nothing. Otherwise the step says what it will write and asks
   first. Only the files whose tags changed are written, and in them only the changed keys; a write that fails part
   way stops the run, naming what was written. Never into a folder `cfg.directory.protects` is true for: the step
   writes into the folder the run works on, which is a copy for a library album (`staged_source`).
8. **Warned, after the write, in `salmon up` only:** an edit that parts a file from the upload form, which is built
   from the reviewed metadata and does not change. A difference the files had before the edit is not warned again.
9. **In salmon web**, the same question: the edit carries the sheet it is the text of, the web draws it as cards (All
   files, then one per file) beside the text, and turns the cards back into the text the step reads (the amendment to
   ADR 0006).

## Consequences

- The upload's group fields do not follow the files: the warning is what keeps the two from parting silently. The
  description's tracklist does follow, as it is read from the files.
- M4A albums are not covered, nor a CLI flag for one run; both can come later without changing the key.
- The rules (which keys, which blocks, what is refused) live in the step's modules, `salmon/tagger/tag_codecs.py`,
  `tag_sheet.py` and `tag_review.py`; the sheet's syntax in `salmon/sheet.py`, the one parser both sides use.
