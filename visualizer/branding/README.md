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
| Result viewer (`multiverse view`) | violet `#6a4fb8` | `results-viewer/frontend/public/` |
| Task visualizer (`multiverse visualize`), with its playground GUI and desktop | teal `#0f8377` | this directory |
| API playground (`multiverse playground`) | orange `#c96a12` | `multiverse/tool_server/static/` |

The task visualizer and the desktop import the shared logo assets. Their
favicon copies live in `public/assets/` so development and production use the
same URLs. Each app also serves its opaque, 180-pixel Apple touch icon at
`apple-touch-icon.png` for system tiles. The read-only playground proxy serves
both the touch icon and the tab icons. `scripts/build_gui_bundle.sh` updates the public
favicon copies and the checked-in tools/state bundle; `--check` verifies them.
