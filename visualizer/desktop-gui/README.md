# MultiVerse Desktop

The optional desktop provides movable windows and service-specific apps,
including mail, calendar, reminders, and messaging. It supports both public
API releases, `v1.0.0` and `v1.1.0`. The state/tool browser is the default
until the desktop is built.

## Build and run

`multiverse visualize` includes the desktop: its Docker image builds it. For a
run from the checkout, complete the
[steps of that run](../README.md#run-from-the-checkout) first, including the
Python dependencies and main frontend build. Then, with Node 24, run these
commands from the repository root:

```sh
bash visualizer/desktop-gui/build.sh
bash visualizer/scripts/run.sh
```

The build runs the calendar regressions and writes an ignored
`visualizer/.desktop-bundle/`. Open a task's Playground tab in the visualizer.
The Playground view selector offers **Desktop GUI** and **Tools and state**;
the desktop is selected by default when built. Initial/final state switching
preserves the selected view. `VIZ_DESKTOP_GUI=1` selects the desktop for API
clients that omit the `view_mode` field.

For an editable desktop, run the visualizer on loopback or behind authenticated
access control. The visualizer's `VIZ_READ_ONLY=1` deployment can also serve
the desktop using precomputed, manifest-verified task snapshots. Its apps use
explicit local read projections loaded through the existing GET state API;
service-tool POSTs remain denied at the server. Snapshot responses are detached,
calendar display keeps the recorded timezone, and per-instance browser storage
prevents another task or state from inheriting local edits. Unsupported lookup
operations report that they are unavailable in snapshot mode. Upload and admin
controls are hidden and the shell is labeled read-only.
Only load trusted tasks: initialization code executes in the simulator,
and imported service apps are not a sandbox for untrusted HTML. Do not expose
the development server or playground child ports publicly.

## Source and behavior

The full source of the desktop is in this directory. `frontend/src/` contains
the desktop shell and shared helpers; `apps/*/frontend/` contains the service
apps discovered by Vite. The desktop is served by the same backend as the
state/tool browser, `visualizer/bundles/default/gui/backend/`.

The desktop:

- Uses relative API, icon, and asset URLs, so it works behind the
  `/pg/<instance>/` proxy.
- Parses, displays, and edits calendar events, including recurrence and
  request bounds, in the task timezone, independent of the browser timezone.
- Keeps day/week columns at full height, so dividers stay visible after
  scrolling.
- Preserves calendar times when switching states, resetting, or rolling back
  an unsuccessful upload (handled by the backend).

The build type-checks the shell and bundles all service apps. Calendar behavior
is tested across browser timezones with `npm test` in `frontend/`. See the
[visualizer README](../README.md#gui-bundles) for backend snapshot regression
commands.

## Limitations

Some service apps render task-provided HTML directly; the desktop does not
sanitize all imported content. All-day calendar rows can also misalign the
shared hour gutter. Keep the trusted-task and private-hosting restrictions
above when using the desktop.
