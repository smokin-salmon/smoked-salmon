# 0011. Users replace the description templates from a folder of their own, in a sandbox, and salmon keeps the footer

- **Status:** Accepted
- **Date:** 2026-12-15
- **Links:** #1263

## Context

Users want their descriptions laid out their own way: other headings, fields salmon doesn't show (the label, the
catalogue number, each track's credits), or less of what it does show. Each of those would otherwise be a setting.
#1263 moved every description into Jinja2 templates rendered from frozen dataclasses (`description_context`), so
replacing a template is enough to change the layout, without changing what salmon decides.

A user's template is code salmon runs during an upload, and what it writes goes to a tracker on the user's account.
salmon holds tracker cookies, API keys and passkeys, and `salmon web` can be reached by whoever has its token.

Two ways to point salmon at the templates were weighed:

- **A. One key per template** (`group_template`, `torrent_template`). Simple to explain, but the links and spectrals
  macros, which salmon also calls on their own, could not be replaced. A template that includes a partial of the
  user's would need its own rule for where that is found.
- **B. One folder** (`templates_dir`), searched before salmon's own templates. A file named like a built-in replaces
  it, wherever it is used, and the folder's other files are the user's partials.

## Decision

1. `[upload.description] templates_dir` names the folder (B), as a full path or `~/...`. Empty, the default, keeps
   salmon's templates. Any of `group_description.bbcode.j2`, `torrent_description.bbcode.j2`, `links.bbcode.j2` and
   `spectrals.bbcode.j2` found there replaces salmon's. That includes salmon's own templates importing it, and
   salmon calling `spectral_images` on its own. To change a template, the user copies salmon's and edits it.
2. Templates run in Jinja's `SandboxedEnvironment` with `StrictUndefined`, with no autoescape. They get only the
   description's dataclass fields, and `options`, which holds the `[upload.description]` settings and nothing else of
   the config. They can't read attributes that start with an underscore or call salmon's functions. `include` and
   `import` read files by name from the two folders. Symlinks in the user's folder are followed without checking
   where they lead: the folder is trusted as the config file is, since only the user who writes the config chooses
   it (5).
3. The "Uploaded with smoked-salmon" footer is not the template's: salmon appends it to every torrent description,
   whatever wrote the rest. The notes the user writes during an upload (#1076) go above the template's output. Neither
   is a variable.
4. A template that fails is caught as early as salmon can render it, and never replaced without a word:
   - When `up`, `cross-upload` or `descgen` starts, before any request, every `.j2` file in the folder and its
     subfolders is compiled, and a copy of `links.bbcode.j2` or `spectrals.bbcode.j2` must keep its macros, taking
     at least the arguments salmon gives. A failure stops the run. A retry after a failed trial checks them again.
   - After the review, before any image is uploaded, `up` renders both descriptions with the reviewed release. It
     uses placeholder spectrals, a lossy note, and a transcode's and a downconversion's notes, with their source and
     without, so that each branch of salmon's own torrent template is written. A failure there stops `up` before
     anything is sent.
   - When that render fails, salmon names the file and line, and lets the user fix it and try again. With `-yyy`, or
     when the user doesn't, the upload stops with the error, as a user's script's failure does (ADR 0010), and a
     `salmon web` job fails with it.
   - A branch the trial doesn't reach, and a cross-upload, which has no review, render for the first time when the
     description is written: a mistake there stops that upload then.
   - salmon never falls back to its own template without saying so.
5. Only the config file sets the folder. `salmon web` edits tracker credentials only (ADR 0008), so its token never
   chooses which files salmon renders.
6. The variables, their fields, the filters and the macros' names and arguments are documented in
   `docs/description-templates.md`, and a test fails when a field is missing there. They are the users' interface:
   adding one is free, and renaming or removing one is a breaking change, listed in the release notes.

## Consequences

- A user's `spectrals.bbcode.j2` also changes the spectrals salmon adds to a description after the upload, and the
  spectrals in a lossy master report.
- A field added to the dataclasses is documented in the same PR. A field renamed or moved keeps its old name, or
  breaks users' templates.
- salmon's own templates are not rendered as a trial: the tests and the tracker traces cover them, and a run without
  `templates_dir` renders nothing more than before.
- A template per tracker, a `tracker` variable, and templates for the reports' own text are left out until someone
  needs them.
