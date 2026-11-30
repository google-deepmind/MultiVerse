# Build probe fixtures

These fixed policies are inputs for offline request/replay/compaction checks
inside the pinned harness builds. They are not generated from the registry and
are not runtime defaults. Keep the request assertions stable when adding
models; normal launches inject policy derived from the selected registration.

Adding a model does **not** require updating these three synthetic fixtures.
Change a fixture only when deliberately changing the request behavior that its
regression test covers.

`opencode-catalog.json` is a synthetic two-provider OpenCode catalog. The
`opencode-runtime` CI job starts the
pinned server on it and fails unless every catalog row is listed, which
catches OpenCode silently ignoring an unreadable `OPENCODE_MODELS_PATH`. Its contents
only need to be a valid catalog; they are not a source of model settings.
