# Contributing

This guide is for people who report a problem or change MultiVerse code. If you only need to run evaluations, see [README.md](README.md).

## Contributor License Agreement

Contributions to this project must be accompanied by a Contributor License
Agreement. You (or your employer) retain the copyright to your contribution,
this simply gives us permission to use and redistribute your contributions as
part of the project. Head over to <https://cla.developers.google.com/> to see
your current agreements on file or to sign a new one.

You generally only need to submit a CLA once, so if you've already submitted one
(even if it was for a different project), you probably don't need to do it
again.

## Code reviews

All submissions, including submissions by project members, require review. We
use GitHub pull requests for this purpose. Consult
[GitHub Help](https://help.github.com/articles/about-pull-requests/) for more
information on using pull requests.

## Community Guidelines

This project follows [Google's Open Source Community
Guidelines](https://opensource.google/conduct/).

## What to contribute, and where

| You want to | Do this |
|---|---|
| Fix a bug, or improve the code, a harness integration, or a GUI | Open a pull request here. |
| Add a model configuration | Open a pull request with the file; see [Model configurations](#model-configurations). |
| Report a bug | Open an issue with the command, the commit, the API and data versions, and the run's `run_metadata.json`. Remove API keys from anything you paste. |
| Report a problem with a task | Open an issue with the `task_id` and the data version. The tasks are in the [Hugging Face dataset](https://huggingface.co/datasets/google/MultiVerse), so a pull request here cannot change them. |
| Add results to the leaderboard | Do not open a pull request here. `multiverse submit` opens one on the leaderboard repository; see the [submission guide](docs/leaderboard-submission.md). |

## Benchmark integrity

MultiVerse is used to compare models, so three rules apply to every contribution.

- **Keep the canaries.** Do not paste task data, trajectories, or results into an issue, a pull request, a test, or a document without their canary; where you can, name the `task_id` instead. A canary never goes into a prompt or into a file that an agent can read. See [CANARY.md](CANARY.md).
- **Say when a change affects scores.** A change to the agent prompt, the user simulator, a verifier, the scoring, or the default model settings changes what a result means. State it in the pull request. Such a change is merged with a new release, or as an option that is off by default, so that results under the released settings stay comparable.
- **Use the simulated service names.** New API, GUI, and task content names the services as the API releases do (for example `gridwell_mail`), not after real products.

## Setup

Follow the [README setup](README.md#setup-and-installation-of-dependencies), then enable the pre-commit hooks:

```bash
uv run pre-commit install
```

`pre-commit install` activates formatting checks that run on every `git commit`.

## Code style

We use **pyink** (Google's Black fork, 2-space indent, 80-char lines) and **isort** (Google import profile). Both are configured in `pyproject.toml`.

The pre-commit hook runs these automatically on staged files. To run manually:

```bash
# Check
uv run pyink --check .
uv run isort --check-only --diff .

# Fix
uv run pyink .
uv run isort .
```

Files under `api_runtime/` and `visualizer/bundles/` are excluded from formatting.

A new Python file starts with the license header of the existing files, then a module docstring.

## Tests

```bash
# Run all tests, as CI does. The `apis` extra installs what the simulated
# services import; without it, the test that imports them is skipped.
uv run --extra apis pytest tests/

# Run a specific file
uv run pytest tests/unittests/multiverse/benchmark/test_runner.py -v

# Run a single test
uv run pytest tests/unittests/tools/test_cleanup.py::test_cleanup_stops_if_container_listing_fails -v

# With coverage
uv run --extra apis pytest tests/ --cov=multiverse --cov-report=html
```

All tests must pass before submitting a PR.

## Frontends

The result viewer and the task visualizer are React apps with checks of their own in CI.

- **Result viewer** (`results-viewer/`): the built files under `static/` are committed. After a change to `frontend/`, rebuild with Node.js 20 and commit the result; CI rebuilds and fails on a difference. See the [result viewer guide](results-viewer/README.md#frontend-source-and-assets).
- **Task visualizer** (`visualizer/`): with Node.js 24, run `npm test` and `npm run build` in `visualizer/frontend`, run `visualizer/scripts/build_gui_bundle.sh` after a change to `gui-frontend/`, and run `bash visualizer/desktop-gui/build.sh` after a change to the desktop. See the [visualizer guide](visualizer/README.md#run-from-the-checkout).

## Model configurations

A model configuration is one JSON file in `multiverse/model_registry/configs/` that states only what differs from the defaults. Check it before you open the pull request:

```bash
uv run python tools/validate_model_config.py --file multiverse/model_registry/configs/<file>.json
```

The [model configuration guide](docs/model-configuration.md) describes the fields.

## Dependencies

When a pull request changes the dependencies in `pyproject.toml` or `cli/pyproject.toml`, run `uv lock` and commit `uv.lock` with it. The Docker images install from the lock file as it is.

## Development workflow

For the dev container (`dev/run_dev.sh`) and harness debugging, see [DEV_GUIDE.md](DEV_GUIDE.md).

## Task schema and API runtime

The release uses one task schema, documented in [docs/task-schema.md](docs/task-schema.md), and two debranded API snapshots under [`api_runtime/`](api_runtime/README.md). See [README.md](README.md#task-schema-and-api-runtime) and [DEV_GUIDE.md](DEV_GUIDE.md#api-runtime).

A pull request may change the files of an API release (`api_runtime/<version>/`). In the same pull request, run `uv run python -m multiverse_cli.api_archive update <version>`, which rewrites the release's `SHA256SUMS` and the manifests for the changed files; continuous integration fails when the files, the file list, and the manifests disagree. Describe in the pull request how the behavior of the API changes, because results from before and after the change come from different API files, and say which of the three kinds of update below it is. A Python file added to a release starts like the existing ones: the license header, then the comment with the tool canary of [CANARY.md](CANARY.md), then the module docstring.

### Versions of the API and data releases

The API releases and the data releases have versions of three numbers, such as `v1.1.0`. Each number stands for one kind of update:

| Number | Kind of update | Examples |
|---|---|---|
| First | A very large update. | The data is extended by a large number of tasks. |
| Second | An update that is not backward compatible. The data and the APIs are released together under the new version, because the new tasks need the new APIs. | A function of an API gets another signature; tasks use a service that the earlier APIs do not have. |
| Third | A small update of the data or of the APIs that does not require an update of the other. | The wording of a task is corrected; a small bug in an API is fixed and the function signatures stay as they are. |

A data release and an API release therefore work together when their first two numbers are the same. Their third numbers may differ.

## PR guidelines

- One concern per PR
- Tests for new functionality
- `uv run --extra apis pytest tests/` passes
- Pre-commit hooks pass (isort + pyink)
- Don't format the excluded folders (`api_runtime/`, `visualizer/bundles/`)
- Say whether the change affects scores
- No task data without its canary, and no keys or files from `output/`
