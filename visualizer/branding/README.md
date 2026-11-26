# MultiVerse branding

These are the official purple service-orbit assets used by the MultiVerse
project page. The SVG geometry, colors, outlined wordmark, and favicon files
are copied unchanged from its `src/assets/` and `public/` directories.

The task viewer and desktop import the shared logo assets. Their favicon
copies live in `public/assets/` so development and production use the same
URLs. All branding is served under `assets/`, including through the read-only
playground proxy. `scripts/build_gui_bundle.sh` updates the public favicon
copies and the checked-in tools/state bundle; `--check` verifies them.
