# MultiVerse Task Visualizer

Web app for inspecting MultiVerse task samples: reference trajectory with rich
tool-call rendering, initial/final DB state browsing and diffing, and an
interactive playground GUI fed with the sample's DB state.

The visualizer uses the debranded API releases and GUI bundle shipped in this
repository. It runs environment workers itself, so it needs the Python API
dependencies. `multiverse visualize` runs it in a Docker image that holds
them; a run [from the checkout](#run-from-the-checkout) needs them installed
even if you already installed MultiVerse for Docker evaluations.

> [!NOTE]
> **The GUIs are supplementary and are not used in the evaluation.** Agents use
> the simulated services only through tool calls, so a bug in a GUI does not
> affect benchmark results. Therefore, the GUIs have not undergone thorough
> quality control; expect bugs and room for improvement. Pull requests that
> fix or improve them are welcome; see the
> [contribution guide](../CONTRIBUTING.md).

The animation shows one task carried out in the desktop GUI, with the
corresponding tool call under each step.

<p align="center">
  <img src="../docs/assets/multiverse-gui-task.gif" alt="One MultiVerse task carried out in the desktop GUI of the simulated services. A strip under the desktop names the tool call that corresponds to each step, and a caption states that the agent acts through tool calls and does not use the GUI in the evaluation." width="100%">
</p>

## Quick start

From the repository root, with the
[setup](../README.md#setup-and-installation-of-dependencies) done and Docker
running:

```bash
uv run multiverse visualize
```

Open <http://localhost:7500> when the command reports that the visualizer is
ready. It shows the validation tasks of data release `v1.1.0` in all four task
settings. Ctrl+C stops it.

The command builds one Docker image that holds the Python API dependencies,
the visualizer page, and the desktop GUI, so this machine needs neither Node
nor the `apis` extra. It imports the tasks once into a Docker volume and
serves them from a container that is reachable from this machine only. The
first call takes longer, because it builds the image.

```bash
# Some task settings, separated by spaces.
uv run multiverse visualize --settings ST MT

# Data release v1.0.0, with the API release that matches it shown first.
uv run multiverse visualize --data_version v1.0.0 --api_version v1.0.0

# Another port of this machine.
uv run multiverse visualize --port 7600

# Another dataset: one or more references, separated by spaces.
uv run multiverse visualize --input hf://datasets/<repository>@<revision>/data/ST
```

- `--settings` and `--data_version` select from the released dataset. The data
  release and the API release are selected independently; both API releases
  remain available in the app, and `--api_version` names the one shown first.
- `--input` takes references of the form
  `hf://datasets/<repository>[@<revision>]/data/<SETTING>` to the validation
  tasks of one repository and revision. A private or gated dataset needs an
  access token in `HF_TOKEN`; the token is used for the import only.
- The imported tasks are kept in a Docker volume whose name starts with
  `multiverse-visualizer-` and names the dataset, and the next call for the
  same tasks reuses them. The command prints the commit they were imported
  from. `--refresh` imports them again.
- To see a task file of your own, start the visualizer and drop the file onto
  the loader on its page; see [task files](#task-files).

### Run from the checkout

To develop the visualizer, run it without Docker. Start from the repository
root with [uv](../README.md#prerequisites), Python 3.12 or newer, and Node 24
with npm available.

```bash
# Install Python dependencies, including the simulated APIs.
uv sync --group dev --extra apis

# Build the visualizer frontend.
npm --prefix visualizer/frontend ci
npm --prefix visualizer/frontend run build

# Refresh the frontend embedded in the playground bundle.
bash visualizer/scripts/build_gui_bundle.sh

# Start with both public API releases; v1.1.0 is selected first.
bash visualizer/scripts/run.sh
```

Open <http://127.0.0.1:7500> and load a debranded task sample. For frontend
development, keep the backend running and use
`npm --prefix visualizer/frontend run dev` in a second terminal; the Vite
server on port 5173 proxies API and playground requests to port 7500.

`scripts/run.sh` configures `v1.0.0` and `v1.1.0` environments with the shared
`bundles/default` GUI. Select the environment matching the task's data release.
The first launch copies each release into its own verified cache under
`api_runtime/.cache/`; see the [API release guide](../api_runtime/README.md).
Both versions use debranded service names such as `gridwell_mail`, `hubscape`,
and `cliptok`. A task's initialization must match its selected API release.

To select `v1.0.0` first, launch with
`MULTIVERSE_API_VERSION=v1.0.0 bash visualizer/scripts/run.sh`. Both environments
remain available in the app.

To use a custom API directory and GUI bundle, run the backend directly with
the same virtual environment:

```bash
cd visualizer
VIZ_APIS_DIR=/absolute/path/to/apis \
  VIZ_GUI_BUNDLE=/absolute/path/to/gui-bundle \
  ../.venv/bin/python -m backend.run
```

### Task files

Drop a sample JSON onto the loader: a native single-task dict, a
`{"tasks": [...]}` set dump (each task imported separately), or
LangChain-export trajectories (converted to the task format at import).
Task JSON uses the field names of the
[task data format guide](../docs/task-data-format.md), which also covers canary
metadata.

### Import a validation release from Hugging Face

`multiverse visualize` imports the released dataset by itself. For a run from
the checkout, populate the visualizer from the released Parquet dataset with
the repository importer:

```bash
VIZ_DATA_DIR=/absolute/path/to/validation-viewer \
  uv run python visualizer/scripts/import_dataset.py \
  --input hf://datasets/google/MultiVerse@v1.1.0/data/{ST,IF,MT,MTIF}
VIZ_DATA_DIR=/absolute/path/to/validation-viewer \
  bash visualizer/scripts/run.sh
```

The Bash brace expansion supplies four references to the required `--input`
option, importing the validation split of ST, IF, MT, and MTIF in that order.
To import one setting, use a single reference such as
`hf://datasets/google/MultiVerse@v1.1.0/data/ST`. Individual validation Parquet
shards under a setting are also accepted. All references must name the same
repository and revision; repository roots and non-validation splits are not
accepted. Repository, revision, and setting selection come from these references.

Importing retains task IDs and every task field, including canaries. Use a fresh
data directory, set through `VIZ_DATA_DIR` or `--data_dir`; existing samples are
never overwritten. A private dataset needs `HF_TOKEN` or an alternative
environment variable named with `--token_env`. The token value is never saved.

The importer resolves the requested revision to a commit before downloading,
verifies Parquet SHA256 hashes against the Hub, and writes
`dataset-manifest.json` plus provenance in each sample's `.meta.json`.
Downloads use the Hugging Face cache automatically; normal usage does not need
`--snapshot_dir`. That optional flag selects an existing snapshot root containing
`data/<SETTING>/` directories, after the same live revision and hash checks.
Importing does not execute task initialization or replay. The generated
samples and manifest are local runtime data, not bundled GitHub examples.

For a public, read-only validation viewer, prepare the trusted tasks locally
before serving them. Use the same API release and data directory for both:

```bash
# Build the service GUIs as well as the generic tool/state browser.
bash visualizer/desktop-gui/build.sh
uv run python visualizer/scripts/prepare_dataset.py \
  --data_dir /absolute/path/to/validation-viewer --environment v1.1.0 \
  --workers 4 --snapshots_only
VIZ_DATA_DIR=/absolute/path/to/validation-viewer VIZ_READ_ONLY=1 \
  VIZ_HOST=0.0.0.0 \
  VIZ_ENVIRONMENTS='{"v1.1.0":{"api_version":"v1.1.0","gui_bundle":"/absolute/path/to/repo/visualizer/bundles/default"}}' \
  bash visualizer/scripts/run.sh
```

With `--snapshots_only`, preparation initializes each task and applies its
annotated `gold_db_diff` to derive the final state. A missing or invalid diff
is an error. Gold replay is skipped explicitly; these are not benchmark scores.
Omit the flag for the visualizer's diagnostic function-call replay (recorded
code steps are displayed but not executed). Preparation never changes task
files. `--retry_failed` retries failed preparation caches while retaining
successful ones. Preparation uses the release harness's existing
dependency-install policy and resolves `/content/APIs`, `/content/DBs`, and
related runtime path literals against the selected API release rather than an
unrelated host directory.
The viewer checks every sample against the pinned import manifest at startup.
Visitors can browse the corpus, trajectories, databases, and playground
snapshots, but cannot upload tasks, initialize environments, execute service
tools, replace state, or delete viewers. Initial/final selection uses separate
cached viewer instances. The release label, search, and setting filter appear
automatically when the data directory contains an imported dataset manifest.
Hugging Face credentials are needed only for import while the dataset is private;
the serving process does not need a token. Binding to `0.0.0.0` makes the imported
tasks accessible to anyone who can reach the server. The Playground view selector
offers **Desktop GUI** and **Tools and state** when both bundles are built, and
defaults to the desktop. Read-only desktop apps answer supported lookup operations
from detached copies of the saved state in the browser; service-tool POST requests
remain blocked at the server. Editing the task or service state is disabled.

Only load trusted samples. Preparing an environment intentionally runs the
sample's initialization Python and shell code. Credentials are removed from
the worker environment, but this is not a sandbox for hostile code.

The app then:

1. Renders the reference trajectory (thoughts, texts, paired tool
   call/response capsules).
2. Spawns an **env worker** subprocess: seeds each service's in-memory DB from
   `environment_config.initialization.setup_code` and snapshots the initial
   state. Results are cached by saved sample content and the resolved API
   environment path.
3. **Final state** = the sample's `verification.gold_db_diff` (annotated ground
   truth) applied onto the initial snapshot. Samples without a reference diff
   fall back to a final state derived by replaying the gold `function_call`
   steps. Replay always runs as a background verification; its per-step
   match/diverged badges and the replay-vs-reference diff cross-check are
   hidden by default. Open the app with `?debug` to see them.
4. Database tab: browse any service/collection, Initial vs Final, with
   added-record highlights. Diff tab: the ground-truth DB changes (reference
   diff; replay-derived only as fallback).
5. Playground tab: spawns a GUI server subprocess preloaded with the initial or
   final state (`--preload-db`, frozen `CURRENT_TIME`), embedded as an iframe.
   Switching variant live-pushes the other snapshot into the same instance
   ("Reload DB state" re-pushes explicitly). Instances idle out after
   `VIZ_IDLE_TIMEOUT_S` (default 900s).

## Configuration (env vars)

| Var | Default | Meaning |
|---|---|---|
| `MULTIVERSE_API_VERSION` | `v1.1.0` | public API release selected first; both releases remain available |
| `VIZ_APIS_DIR` | – | optional custom directory containing `APIs/`, `DBs/`, `Schemas/`; selects a single environment |
| `VIZ_GUI_BUNDLE` | `bundles/default` if present | prebuilt GUI bundle (see below) |
| `VIZ_ENVIRONMENTS` | both public releases | JSON `{name: {apis_dir, gui_bundle}}` for named pairs; use `api_version` instead of `apis_dir` to resolve a shipped release (also read from `$VIZ_DATA_DIR/environments.json`) |
| `VIZ_WORKER_PYTHON` / `VIZ_GUI_PYTHON` | `sys.executable` / `VIZ_WORKER_PYTHON` | interpreters for env workers / GUI servers |
| `VIZ_PORT` / `VIZ_HOST` | `7500` / `127.0.0.1` | visualizer bind |
| `VIZ_READ_ONLY` | `0` | `1` serves only manifest-verified tasks and precomputed snapshots; disables visitor uploads, execution, and writes |
| `VIZ_GUI_HOST` | `127.0.0.1` | private GUI server bind; other values are rejected |
| `VIZ_PLAYGROUND_PORT_RANGE` | `10000-20000` | playground port allocation range |
| `VIZ_DATA_DIR` | `visualizer/data` | samples + env cache |
| `VIZ_RUNTIME_DIR` | private random directory under `$TMPDIR` | mode-0700 playground runtime roots, kept outside the repo |
| `VIZ_IDLE_TIMEOUT_S` | `900` | seconds before an idle playground instance is stopped |
| `VIZ_PLAYGROUND_MAX_AGE_S` | `3600` | longest lifetime of a playground instance |
| `VIZ_DESKTOP_GUI` | `0` | `1` makes `scripts/run.sh` use the desktop bundle for requests without `view_mode` |

**The sample, APIs dir, and GUI bundle must use the same debranded services.**
The runtime version comes from the extracted `.multiverse-runtime.json`, or
`manifest.json` for a custom directory. Naming or version
mismatches with `bundle_manifest.json` block playground startup.

## GUI bundles

A bundle is a prebuilt artifact `{gui/backend, gui/frontend/dist,
bundle_manifest.json}`: the playground GUI server plus its built SPA, using
the same service naming as the APIs dir it pairs with. `bundle_manifest.json`
records the naming label, the services with a GUI app, and the supported API
versions. The playground manager checks it before every
spawn. The bundle loads tools and schemas from the selected APIs dir.
The debranded bundle is checked in under `bundles/default/`. Its GUI source
lives in `gui-frontend/`; run `scripts/build_gui_bundle.sh` after changing it.
CI checks that the built copy is current.

An optional desktop with service-specific apps is also available. Run
`bash visualizer/desktop-gui/build.sh` from the repository root, then launch
with `bash visualizer/scripts/run.sh`. The Playground view selector automatically
offers both built bundles and selects Desktop GUI by default. Initial/final state
selection is independent of the view mode. An API request without
`view_mode` uses the environment's configured `gui_bundle`;
`VIZ_DESKTOP_GUI=1` sets that default to the desktop.
See [desktop-gui/README.md](desktop-gui/README.md) for prerequisites and scope.

At spawn time the playground manager composes a throwaway runtime root of
symlinks (`root/APIs → apis_dir/APIs`, `root/gui → bundle/gui`) and starts
`python -m gui.backend.run` with `PYTHONPATH=root`. The GUI server then
resolves its hardcoded `PROJECT_ROOT` through the symlinks without being
patched.

When switching initial/final states, the manager marks the upload with
`X-MultiVerse-State-Format: runtime-snapshot`. Calendar stores UTC timestamps
in memory but local timestamps in database files, so the bundled servers
convert a copy of a runtime snapshot before invoking the ordinary load hook.
Reset and failed-upload rollback use the same conversion. Uploads without the
header still use the persisted database-file format.

From the repository root, run the snapshot tests and API roundtrip checks
with the environment of a [run from the checkout](#run-from-the-checkout),
which has the `apis` extra:

```bash
uv run python -m pytest tests/unittests/visualizer/test_calendar_snapshot_loading.py
uv run python -m unittest discover -s visualizer/tests -p test_calendar_state_roundtrip.py
```

## Docker image

`multiverse visualize` builds and runs the image of `visualizer/Dockerfile`.
The image builds the visualizer page and the desktop GUI itself, so nothing
is built on this machine first. To build and run it by hand, without a
dataset, run these commands from the repository root:

```bash
docker build -f visualizer/Dockerfile -t multiverse-visualizer .
docker run --rm --init -p 127.0.0.1:7500:7500 multiverse-visualizer
```

This serves the visualizer on localhost. Playground ports stay inside the
container, require a private per-process credential, and are reached through
the visualizer proxy. Uploaded samples and caches are stored in `/data`
inside the container; mount a directory there if you need them to persist.

## Layout

```
backend/
  multiverse/          vendored tool_serving.py + harness.py (env-init subset)
  samples.py          upload/validate/summarize
  trajectory.py       step normalization + call/response pairing
  env_worker.py       subprocess: init → snapshot → replay → snapshot
  env_manager.py      worker lifecycle + cache
  diffs.py            record-level diff + reference-diff parser
  playgrounds.py      GUI instance manager (ports, symlink roots, reaper)
  dataset.py          imported dataset manifest
  readonly.py         read-only serving
  view_modes.py       desktop or tools bundle
  settings.py         configuration
  app.py              FastAPI routes + serves frontend/dist
frontend/             Vite + React + TS, no framework CSS (design tokens)
gui-frontend/         service, state, and tool UI copied into the bundle
bundles/default/      debranded GUI bundle and its manifest
desktop-gui/          desktop shell and service apps (optional bundle)
branding/             logo and favicon assets
scripts/run.sh        start with the pinned runtime and default bundle
scripts/              build_gui_bundle.sh, import_dataset.py, prepare_dataset.py
Dockerfile            image of multiverse visualize
```
