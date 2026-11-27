# Contributing

This guide is for developers modifying MultiVerse code. If you only need to run evaluations, see [README.md](README.md).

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

Vendor files under `api_runtime/` are excluded from formatting.

## Tests

```bash
# Run all tests
uv run pytest tests/

# Run a specific file
uv run pytest tests/unittests/multiverse/benchmark/test_runner.py -v

# Run a single test
uv run pytest tests/unittests/tools/test_cleanup.py::test_cleanup_stops_if_container_listing_fails -v

# With coverage
uv run pytest tests/ --cov=multiverse --cov-report=html
```

All tests must pass before submitting a PR.

## Development workflow

For the dev container (`dev/run_dev.sh`) and harness debugging, see [DEV_GUIDE.md](DEV_GUIDE.md).

## Task schema and API runtime

The release uses one task schema, documented in [docs/task-schema.md](docs/task-schema.md), and two debranded API snapshots under [`api_runtime/`](api_runtime/README.md). See [README.md](README.md#task-schema-and-api-runtime) and [DEV_GUIDE.md](DEV_GUIDE.md#api-runtime).

A pull request may change the files of an API release (`api_runtime/<version>/`). In the same pull request, run `uv run python -m multiverse_cli.api_archive update <version>`, which rewrites the release's `SHA256SUMS` and the manifests for the changed files; continuous integration fails when the files, the file list, and the manifests disagree. Describe in the pull request how the behavior of the API changes, because results from before and after the change come from different API files. A Python file added to a release starts like the existing ones: the license header, then the comment with the benchmark marker of [CANARY.md](CANARY.md), then the module docstring.

## PR guidelines

- One concern per PR
- Tests for new functionality
- `uv run pytest tests/` passes
- Pre-commit hooks pass (isort + pyink)
- Don't format the folder excluded from formatting (`api_runtime/`)
