# Playground GUI (frontend source)

Source for the playground GUI served by
`visualizer/bundles/default/gui/backend/` and embedded in the visualizer as an
iframe. Run `bash visualizer/scripts/build_gui_bundle.sh` from the repository
root to copy it into `visualizer/bundles/default/gui/frontend/dist/`.

This is a minimal, dependency-free GUI (single `index.html`, vanilla JS) that talks
to the bundle backend's REST API (`/api/services`, `/api/services/<svc>/state`,
`/api/services/<svc>/tools/<tool>`, `/api/time`, …). It lets you browse each
service's preloaded DB state, call any tool, and see the frozen sim-time. All
fetches are relative so it works behind the visualizer's same-origin `/pg/<id>/`
proxy.

When `api/config` returns `read_only: true`, the GUI displays cached state and
tool parameter schemas, hides reset and tool-call controls, and makes no
state-changing requests. The visualizer server enforces the corresponding
read-only policy; hiding controls alone is not an access boundary.

Run `bash visualizer/scripts/build_gui_bundle.sh --check` from the repository
root to verify that the checked-in bundle matches this source. No npm install
or JavaScript compilation is needed for this page.
