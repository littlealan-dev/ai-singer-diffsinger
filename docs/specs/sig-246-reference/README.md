# SIG-246 reference code from phase 0

Read-only reference for the build tasks. Not imported by the app.

- `validator/`: the phase 0 harness validator (P0/P1/P2), as used for the 2026-12-20 refit. Entry point
  `validate.py FACTS.json FILE.musicxml [--pdf SCORE.pdf]`. Alan's categories are in `VALIDATION_CHECKS.md`.
  Backend spec §9 describes the port (C6).
- `fermata/`: what the `fermata-reader` service (backend spec C1) builds on.
  - `PINNED`: the copyist commit and repository used in phase 0.
  - `fm-vector-lib.patch`: phase 0's local change to `crates/fm-vector/src/lib.rs` at that commit.
  - `sig246_facts.rs`: the example that prints a PDF's facts JSON (what the validator reads).
  - `sig246_draft.rs`: the example that writes Fermata's draft MusicXML.
