# Repository layout

- The project root is the modern GMA repository. Application and emulator code
  live under `src/`; tests, benchmark scripts, packaging, and CI are versioned here.
- `legacy/` preserves the original programs, historical data tooling, lab manual,
  and independent original `.git` repository. It is ignored by the modern repo.
  Preserve the original programs and Git history when working on modern code.
- Put agent-authored plans, specifications, and proposals in `agent/specs/`.
  Put agent-authored reviews, implementation reports, and review artifacts in
  `agent/reviews/`. The entire `agent/` directory is intentionally Git-ignored.
- Keep user-facing project documentation with the modern code. Generated
  benchmark outputs belong under `benchmarks/results/` and are ignored.
- Legacy comparison tests may use `legacy/` when available; modern functionality
  and its ordinary tests must remain usable without the local legacy archive.
