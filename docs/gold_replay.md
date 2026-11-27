# Gold trajectory replay

Gold replay executes the gold tool calls stored with a task in the task dataset
against the task's initial environment. It records actual tool responses and
final state, runs the task's assertion code, and can submit the saved evidence
to the existing LLM verifiers. It does not generate agent actions or simulated
user replies. It does not edit the dataset or change verifier prompts.

For replaying an exported JSON task or comparing assertions against saved final
states, see [offline gold and assertion replay](offline_gold_replay.md).

## Inspect a task

Complete the [setup guide](../README.md#setup-and-installation-of-dependencies)
first. Run these commands from the repository root with the virtual environment
activated:

```bash
hf download google/MultiVerse --repo-type dataset --revision v1.0.0 \
  --local-dir /absolute/path/to/dataset
PYTHONPATH=.:cli python -m multiverse.gold_replay.run \
  --input /absolute/path/to/dataset/data/ST \
  --api_version v1.0.0 \
  --index 0 --family ST
```

Replay reads a local copy of the dataset: `--input` is the directory with the
Parquet files of one setting, or one Parquet task file. The index is
zero-based within that setting. Replay uses the canonical task
schema and the selected public APIs (`v1.0.0` or `v1.1.0`). Match this version
to the dataset and image. Without `--execute`, this
command checks the call batches and message grouping and prints a summary;
it makes no tool or model calls.

This native replay path accepts structured gold batches with canonical
`connector_tool` names. Some v1.1.0 gold trajectories instead contain Python
code steps or dotted `connector.tool` names; native preflight rejects those
formats. Use [offline gold replay](offline_gold_replay.md) for them. A format
rejection does not establish an API execution failure.

## Build the matching evaluation image

Run these commands from the repository root. The second one builds the
archive of the selected API release from its files and prints the archive
path.

```bash
replay_version=v1.0.0
replay_archive="$(.venv/bin/python -m multiverse_cli.api_archive build "$replay_version")"
docker build -f docker/eval.Dockerfile -t "multiverse-gold-replay:$replay_version" \
  --build-arg CONTENT_TAR="$replay_archive" \
  --build-arg API_VERSION="$replay_version" .
```

Use `replay_version=v1.1.0` when preparing the newer runtime for the offline
adapter or a supported native trajectory. Rebuild after code or
API file changes. Replay rejects mismatched image version/path metadata; it
does not compare the image's API contents with changed local release files.

## Replay without LLM calls

Create an output directory outside the dataset. Mount the dataset read-only,
and use a fresh container for each task:

```bash
mkdir -p /absolute/path/to/replay-output
docker run --rm --network none \
  --entrypoint /content/.venv/bin/python \
  -v /absolute/path/to/dataset:/gold-data:ro \
  -v /absolute/path/to/replay-output:/gold-results \
  "multiverse-gold-replay:$replay_version" \
  -m multiverse.gold_replay.run \
  --api_version "$replay_version" \
  --input /gold-data/data/ST --index 0 --family ST \
  --output_dir /gold-results/ST0 --execute
```

`ST0` must not already exist. Execution requires the evaluation image's
`/content` environment; it is not supported directly on the host.

The task directory contains:

- `result.json`: assertion outcome, replay status, errors and identifier
  substitutions.
- `evidence.json.gz`: authored gold steps and actual executed calls/responses.
- `score_inputs.json.gz`: saved inputs for the native verifiers, when available.
- `exceptions.jsonl`: exception details, when an exception is recorded.

An assertion rejection is a failure; an assertion program exception is an
error. Neither is silently treated as a pass. `score_eligible` means that replay
produced complete evidence suitable for judging, not that the task passed.

## Run the native verifiers

First inspect the planned verifier dimensions and vote count:

```bash
PYTHONPATH=.:cli python -m multiverse.gold_replay.verify \
  --input /absolute/path/to/replay-output/ST0/score_inputs.json.gz
```

To make the model calls, configure credentials for the selected verifier and
add `--execute --output /absolute/path/to/new-judged-result.json.gz`. The output
file must be new. Verification uses the existing scorer and its configured vote
count. Missing or invalid scores remain unresolved; the joint outcome is true
only when the assertion and every applicable verifier pass.

The batch launcher performs both replay and verification. Unlike the individual
commands, it has no inspection-only mode. It requires a checkout without a
local `.env`; if your evaluation checkout has one, create a separate worktree
with `git worktree add --detach ../multiverse-replay HEAD`, then install
dependencies and build the matching image there. Keep the judge credential
file outside that checkout and pass its absolute path:

```bash
python tools/run_gold_replay_batch.py \
  --dataset_dir /absolute/path/to/dataset \
  --output_dir /absolute/path/to/new-batch-output \
  --image "multiverse-gold-replay:$replay_version" \
  --api_version "$replay_version" --split validation \
  --env_file /absolute/path/to/judge.env \
  --tasks ST:0 IF:0 MT:0 MTIF:0 --jobs 2
```

The dataset directory is a local copy of the dataset. The tasks of a family
are read from its `data/<family>/<split>-*.parquet` files. Use
`--split validation` (the default) or `--split test`. The launcher
requires `GEMINI_API_KEY` in the explicitly selected environment file and
defaults to `gemini_3_1_pro_high`. A checkout-local `.env` is rejected to avoid
overriding that credential source. Credentials go to the separate judge
process, not the offline replay containers. The run records the selected task
indices, dataset hashes, API version, archive path and immutable image ID.

## Assistant-message boundaries

`Step.assistant_message_id` explicitly represents one assistant message that
contains both text and tool calls. Give the same positive ID to one nonempty
`AGENT` text step and all immediately following function calls in its batch.
Do not assign it to tool responses or user messages. Groups must be contiguous
and cannot split a batch. Each ID identifies one message within a trajectory.

The loader, replay, native gold formatting and result viewer validate this
field. Adjacent text and calls without it are never merged by task ID or by
guessing from their content.

## What a successful replay establishes

Replay uses the normal tool dispatcher and argument coercion. Generated IDs
can be rebound from observed responses, with initial-state values protected
against replacement. File IDs are scoped by API namespace and account;
revision and object IDs are scoped by their parent file. Drive parent arrays
and comma-separated parent arguments use exact ID matches. Ambiguous mappings
fail rather than choosing an arbitrary object.

A recorded tool error must reproduce the same error, allowing whitespace
differences. A changed error or an error becoming a success invalidates replay
eligibility. Successful structured responses are not compared exhaustively,
and calls within a batch execute sequentially. Passing therefore establishes
execution and verifier outcomes, not byte-for-byte reproduction of every
intermediate response or concurrent execution.

Identifier support is not universal. In particular, Notes list-item rebinding
currently covers creation and deletion, not `notes_and_lists_update_list_item`.
The replay does not rewrite authored assistant prose to substitute generated
IDs. Inspect the saved evidence when a task depends on an unsupported ID
reference; do not interpret a failed replay as proof of a dataset defect.
