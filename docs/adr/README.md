# Architecture Decision Records

Each file records one decision: what was decided, when, and why. They are not documentation of
the current code, so they do not go stale: a record is never rewritten, only marked
**Superseded by NNNN** when a later decision replaces it.

Read the relevant records before proposing a change they rule out. If you still think a decision
is wrong, open an issue that addresses its reasoning.

Write one only for a decision someone would otherwise re-open: most changes need nothing more
than a good PR description.

| # | Decision | Status |
|---|---|---|
| [0001](0001-tracker-connection-pool.md) | Tracker requests share a pool of two kept-alive connections, timed per socket | Accepted |
| [0002](0002-per-tracker-cover-host.md) | Cover hosts are chosen per tracker; a tracker's own image host is opt-in and confined to it | Accepted |
| [0003](0003-per-tracker-spectrals-host.md) | Spectrals and description image hosts are chosen per tracker too; spectrals are uploaded once per host | Accepted |
| [0004](0004-web-interface.md) | The web interface runs jobs in threads, sends every tracker request from one loop with one budget, lock and pool per account, asks through one interface, and always needs a token | Accepted |
| [0005](0005-config-compatibility.md) | Config keys change with one release of warnings, never silently; a changed default is a listed breaking change; salmon never rewrites the config | Accepted |
| [0006](0006-typed-questions.md) | Typed questions: the call site keeps its text and parser, the web draws a description of the options and sends back the line the CLI would read | Accepted |
| [0007](0007-artist-credit-claims.md) | Artist credits are claims from each source, decided once per release by one function that gives its reason | Accepted |
| [0008](0008-web-tracker-credentials.md) | salmon web edits tracker credentials in config.toml, through one route; each job reads them when it starts | Accepted |
| [0009](0009-same-tracker-cross-upload.md) | cross-upload with the same tracker twice uploads only the missing conversions, into the source's group and edition | Accepted |
| [0010](0010-user-scripts.md) | An upload runs the user's scripts at two points: one before any check, which may change anything, and one before the first torrent, which may not touch the audio | Accepted |
| [0011](0011-every-file-tag-before-the-torrent.md) | An optional last look at every file tag before the torrent, after the retag, as one text form in the editor and as cards in salmon web; refused saves go back to the editor, edits to the upload form's tags are warned | Accepted |
| [0011](0011-user-description-templates.md) | Users replace the description templates from a folder of their own, rendered in a sandbox; salmon keeps the footer; a template that doesn't compile stops the run before any request, and `up` renders them once before anything is uploaded | Accepted |

## Template

```markdown
# NNNN. Title

- **Status:** Accepted
- **Date:** YYYY-MM-DD
- **Links:** #issue, #pr

## Context
What forced a decision, with the evidence.

## Decision
What we do.

## Consequences
What follows, including what we gave up and what this rules out.
```
