# API releases

MultiVerse ships two debranded API snapshots. Use the API release with the
same version as the data release.

| Version | Archive | Manifest |
| --- | --- | --- |
| `v1.0.0` | `v1.0.0/content.tar` | `v1.0.0/manifest.json` |
| `v1.1.0` | `v1.1.0/content.tar` | `v1.1.0/manifest.json` |

The archives are Git LFS objects. `manifest.json` lists both releases; each
version's manifest records its archive SHA256, size, and file count. An
archive holds the service APIs, their databases and schemas, and their test
suite, which runs with a plain `pytest` from the archive root.

## Select a release

From the repository root:

```bash
git lfs pull --include='api_runtime/*/content.tar'
multiverse eval --input hf://datasets/google/MultiVerse@v1.1.0/data/ST \
  --api_version v1.1.0 \
  --action_models gemini_3_1_pro_high --eval_name first-run
multiverse playground --api_version v1.0.0 --toolset contacts
```

Evaluation, playground, and harness serving accept `--api_version`. Without
that flag, they use the shell's `MULTIVERSE_API_VERSION`, defaulting to
`v1.1.0`. Both `1.1.0` and `v1.1.0` are accepted by the main CLI. Docker images
record the selected version and archive path; evaluation rejects a mismatched
image or an attempt to resume results from the other API release.

## Local source access

Docker extracts the selected archive into `/content`. Local harness serving,
the visualizer, and schema inspection use an automatically extracted cache:
`api_runtime/.cache/<version>/<actual-archive-sha256>/`. It contains `APIs/`,
`DBs/`, `Schemas/`, and `Scripts/`, plus any other files in the archive. The
cache is ignored by Git and Docker build contexts.

To prepare a release and print its local path:

```bash
.venv/bin/python -c 'from multiverse_cli.runtime import resolve_api_runtime_root; print(resolve_api_runtime_root("v1.0.0"))'
```

Extraction validates archive paths and file types, publishes a complete
directory atomically, and checks cached files against their recorded hashes
before reuse. `.multiverse-runtime.json` records the public version, actual
archive digest, release digest, and per-file hashes. Missing or unsupported
releases never fall back to another snapshot.

For local development, a modified archive receives a separate cache keyed by
its actual bytes, with `modified_archive: true` in the cache metadata. Keep
the release manifest unchanged so that difference remains visible. Rebuild
Docker images after archive changes; same-version development edits do not
automatically invalidate previously saved evaluation results.
