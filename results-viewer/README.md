# Result viewer

The result viewer displays saved evaluation runs: model trajectories, scores,
gold trajectories, analytics, database differences, and assertion code.
Its Flask backend is `multiverse/results/viewer.py`. It can refresh derived
CSV summaries while loading results; it does not execute benchmark tasks.

The separate [task visualizer](../visualizer/README.md) loads task JSON and
prepares simulated environments to explore initial and reference final states.

## View a run

After completing the [repository setup](../README.md#setup-and-installation-of-dependencies),
run from the repository root:

```bash
uv run multiverse view debug-run
```

Open `http://localhost:5000`. While an evaluation runs, `multiverse eval`
starts this viewer for it and shows the address, so the command above is for
the time after a run and for comparing runs. Evaluation names resolve under
`output/results/`, or under `results/` of the folder given with `--output`.
The name of an evaluation of the released dataset stands for the runs of its
task settings, `debug-run/ST`, `debug-run/IF`, `debug-run/MT` and
`debug-run/MTIF`; one of them is named with its setting, as in
`uv run multiverse view debug-run/ST`. You can also pass an existing results
directory, or several names and paths separated by spaces to compare several
runs:

```bash
uv run multiverse view first-run second-run --port 5000
```

A run is the results of one model, so each run is one column, under the name
of its model and of the run.

A run that has not started may be named next to runs that have, for example
the later runs of a series: it is shown as an empty dotted card, "Not
started", and loaded when its folder has results. So is a task setting that
its evaluation has not started. Each sample card counts
results only over the runs that include its task. Runs on different task sets
shown together are not missing each other's tasks, and hiding a run removes
the tasks that only that run includes from the list.

The viewer listens on `127.0.0.1`, so it is reachable from the same machine
only. Pass `--host 0.0.0.0` to serve other machines; anyone who can reach the
port can then read the results.

A run with cases that are not scored has no certified CSV summary. The viewer
opens it from the result files that exist and writes nothing into the run's
folder, so a run can be watched while it is going: the refresh button beside
the name of the page loads the results again and shows the new cases. The
filters, the search and the open case stay as they are, and the button says
when the results on the page were loaded. A case that has no result file is shown with what the run's outcome
report says about it. A case the run has not finished, because the run is
still going or was stopped, is marked "Not finished" and is counted neither as
a result nor as an error. Any other case without a result file is shown as an
error. The query of such a case is read from the task files of the run.

The line beside the filters counts the samples listed and, over the visible
runs, their results by outcome: pass, fail, error, and not finished. The
tasks of a run that has not started are not known, so they are not counted;
the line says how many runs have not started. While an evaluation is going, the
line ends with "Progress": its start, the share of its cases done, about how
long it needs to finish all its settings, and when it would end: each setting
at the time per case of its latest run so far, and a setting that has not
started at that of ST for IF and of MT for MTIF, with as many cases. It is
estimated again at each load of the page.

The page shows "Verifier model: <name>" only when a run was scored
by a model other than the default of `multiverse eval`, or when the runs shown
were scored by different models. Clicking "Result viewer" at the top returns
to the sample list.

A gold trajectory was produced by running an agent under an annotator's
guidance. The annotator's hints in it are marked "Annotator hint", apart from
the user's messages.

The committed frontend assets are ready to serve; Node.js is only needed when
editing the frontend. `--regenerate` forces each run's CSV summary to rebuild.

## Frontend source and assets

- `frontend/`: React source, Vite configuration, and the npm dependency lockfile.
- `static/`: the built index, JavaScript and CSS served by Flask, plus the
  server-rendered `assertion_code.html` and `db_diff_3way.html` detail pages.

To rebuild using Node.js 20, as in CI:

```bash
cd results-viewer/frontend
npm ci
npm run build
```

The build replaces `static/assets/` and `static/index.html`, and writes
`static/THIRD_PARTY_LICENSES.txt` with the license of every package in the
bundle. It preserves the two server-rendered detail pages. Commit the updated assets with frontend
changes; CI rebuilds them and checks for differences.

## Develop the frontend

Start `uv run multiverse view debug-run --port 5000` from the repository root
in one terminal. In another terminal:

```bash
cd results-viewer/frontend
npm ci
FLASK_PORT=5000 npm run dev
```

Open `http://localhost:5173/static/`. Vite forwards data requests and the
assertion/database detail pages to Flask. Set `VITE_PORT` to change the frontend
port, or `FLASK_PORT` to match a different results backend port. The normal
Flask URL continues to serve the last production build.
