# Staging candidate tag unblock — 2026-12-17

This file exists only to create a fresh commit so a fresh staging candidate
tag can be built.

Workflow run 50056661034 published the `aa2c2923` image and then failed at
deploy on a stale `recovery_digest`. The immutable staging tag for
`aa2c2923` cannot be reused, so a new commit is required for a new candidate
tag.

This change adds no code, config, or control-file updates. Date: 2026-12-17.
