# MultiVerse branding

These are the official service-orbit assets used by the MultiVerse project
page. The SVG geometry, the colors of the mark and lockup, and the outlined
wordmark are copied unchanged from its `src/assets/` directory.

The favicon is the same mark on a tile whose color belongs to the task
visualizer. Each web page of this repository has its own color, so that
browser tabs can be told apart, and each tab title starts with the name of
the page:

| Page | Tile | Favicon files |
| --- | --- | --- |
| Result explorer (`multiverse view`) | violet `#6a4fb8` | `results-viewer/frontend/public/` |
| Task visualizer, with its playground GUI and desktop | teal `#0f8377` | this directory |
| API playground (`multiverse playground`) | orange `#c96a12` | `multiverse/tool_server/static/` |
| Task browser (`multiverse samples`) | blue `#2468c8` | `cli/sample_viewer_static/` |

The task viewer and desktop import the shared logo assets. Their favicon
copies live in `public/assets/` so development and production use the same
URLs. All branding is served under `assets/`, including through the read-only
playground proxy. `scripts/build_gui_bundle.sh` updates the public favicon
copies and the checked-in tools/state bundle; `--check` verifies them.
