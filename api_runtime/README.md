# API releases

MultiVerse ships two debranded API snapshots. Use the API release with the
same version as the data release.

| Version | Folder | File list | Manifest |
| --- | --- | --- | --- |
| `v1.0.0` | `v1.0.0/` | `v1.0.0/SHA256SUMS` | `v1.0.0/manifest.json` |
| `v1.1.0` | `v1.1.0/` | `v1.1.0/SHA256SUMS` | `v1.1.0/manifest.json` |

A release folder holds the service APIs (`APIs/`), their databases (`DBs/`)
and schemas (`Schemas/`), supporting scripts (`Scripts/`), and their test
suite, as plain files. `SHA256SUMS` lists every release file with its SHA256;
a file that the list does not name is not part of the release. `manifest.json`
in this folder lists both releases; each version's manifest records the
SHA256, size, and file count of the release archive.

Every Python file of a release has the tool canary of the
[canary notice](../CANARY.md) in a comment after its license header. The tool
canary differs from the canary of the tasks: it asks for no exclusion from
training and makes training on the tool code detectable. Databases, schemas,
and the other data files do not carry it.

## Select a release

From the repository root:

```bash
uv run multiverse eval --input hf://datasets/google/MultiVerse@v1.1.0/data/ST \
  --api_version v1.1.0 \
  --action_model gemini_3_1_pro_high --eval_name first-run
uv run multiverse playground --api_version v1.0.0 --toolset contacts
```

Evaluation, playground, and harness serving accept `--api_version`. Without
that flag, they use the shell's `MULTIVERSE_API_VERSION`, defaulting to
`v1.1.0`. Both `1.1.0` and `v1.1.0` are accepted by the main CLI. Docker images
record the selected version and archive path; evaluation rejects a mismatched
image or an attempt to resume results from the other API release.

## Release archive

A Docker image takes a release from `<version>/content.tar`, an archive of
exactly the files that `SHA256SUMS` names. Evaluation, playground, and harness
serving build the archive from the release folder before they build an image;
Git ignores it. The archive is reproducible: its members are sorted by path
and carry no owner, time, or directory entries, so the same files always give
the same bytes, and its SHA256 identifies the release.

To build the archive for a direct `docker build`, and print its path:

```bash
uv run python -m multiverse_cli.api_archive build v1.1.0
```

To compare both release folders with their file lists and manifests:

```bash
uv run python -m multiverse_cli.api_archive check
```

The module needs only the Python standard library, so
`PYTHONPATH=cli python3 -m multiverse_cli.api_archive` runs the same commands
without an installed environment.

## Local source access

Docker extracts the selected archive into `/content`. Local harness serving,
the visualizer, and schema inspection use an automatically prepared copy of
the release files: `api_runtime/.cache/<version>/<actual-archive-sha256>/`. It
contains `APIs/`, `DBs/`, `Schemas/`, and `Scripts/`, plus any other files in
the file list. The cache is ignored by Git and Docker build contexts.

To prepare a release and print its local path:

```bash
uv run python -c 'from multiverse_cli.runtime import resolve_api_runtime_root; print(resolve_api_runtime_root("v1.0.0"))'
```

Preparation validates the listed paths, copies regular files only, publishes a
complete directory atomically, and checks cached files against their recorded
hashes before reuse. `.multiverse-runtime.json` records the public version,
actual archive digest, release digest, and per-file hashes. Missing or
unsupported releases never fall back to another snapshot.

The test suite of a release runs with a plain `pytest` from the release
folder. A test run writes log and state files beside the sources; they are not
release files, so neither the archive nor a prepared copy includes them.

## Changed release files

Changed release files give an archive with another SHA256. While the file
list and the manifests still record the published files, an image build prints
a warning, and local serving uses a separate cache keyed by the new SHA256,
with `modified_archive: true` in the cache metadata. Leave them unchanged
during local experiments so that difference remains visible. Rebuild Docker
images after file changes; same-version edits do not automatically invalidate
previously saved evaluation results.

A pull request that changes release files rewrites the file list and both
manifests from the folder, and commits them with the files:

```bash
uv run python -m multiverse_cli.api_archive update v1.1.0
```

`update` lists every file in the folder except Python bytecode and pytest
caches, so remove the log and state files of a test run first.

Continuous integration fails when a release folder, its file list, and its
manifest disagree, and when Git tracks a release file that the list does not
name.
