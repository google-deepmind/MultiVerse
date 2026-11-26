# Offline gold and assertion replay

`scripts/validate_offline_replay.py` replays a task's first gold trajectory or
compares recorded and proposed assertions on saved final states. It makes no
model calls and writes evidence to a new output file. It does not edit datasets
or saved scores.

## Running

Select debranded APIs `v1.0.0` or `v1.1.0` to match the input tasks. First build
the evaluation image using the
[gold replay instructions](gold_replay.md#build-the-matching-evaluation-image).
It supplies the API runtime, dependencies, and content files. Run from the
repository root in a fresh, network-disabled container, with the script and
inputs mounted read-only and a separate directory for evidence:

```bash
mkdir -p /absolute/path/to/replay-output
replay_version=v1.1.0
docker run --rm --network none \
  --entrypoint /content/.venv/bin/python \
  -e DATA_REPAIR_OFFLINE=1 \
  -e PYTHONPATH=/content/APIs \
  -v "$PWD/scripts/validate_offline_replay.py:/runner.py:ro" \
  -v /absolute/path/to/replay-inputs:/inputs:ro \
  -v /absolute/path/to/replay-output:/results \
  "multiverse-gold-replay:$replay_version" \
  /runner.py gold /inputs/task.json /results/gold.json --api_version "$replay_version"
```

For assertion comparison, replace the final line with
`/runner.py assertions /inputs/comparison.json.gz /results/comparison.json --api_version "$replay_version"`.
The script checks that the image's release identity matches the request before
initializing task state.
Each invocation runs the task's initialization code in a new container. The
`DATA_REPAIR_OFFLINE` flag and Python audit hook are additional guards; they do
not replace container isolation.

Choose a new output filename for each invocation. Assertion comparison also
appends per-record results to a sibling `.jsonl` file, so that path should be
new as well. `--start N` and `--stop N` select a zero-based slice of comparison
records, with `--stop` exclusive.

Inputs are JSON (optionally gzip-compressed) with a `task` object in the task
JSON format of the dataset, preserving snake_case field names. The task uses the
[field names of the task schema](task-schema.md), such as `task_id`,
`environment_config.initialization.setup_code`, and
`verification.assertion_code`. Rebuild the evaluation image after changing
`multiverse/schema/task_schema.py` so the mounted script and its
`multiverse.schema` dependency match.

Assertion-comparison inputs also contain `records`, each with `final_db_state`,
recorded `assertion_code`, `model`, and `setup`. The recorded result key is
`assertion_code`; the task's `verification.assertion_code` is the proposed
code. Each assertion runs against an independently restored copy of
the same state.

## Gold formats and results

- Structured `function_call` steps may use `connector.method` or
  `connector_method`. Names resolve against the declared connector modules'
  `_function_map` registry (or `__all__`), including names containing underscores.
  Unknown and ambiguous names are rejected. Each call must have an adjacent,
  matching `function_call_response` before execution begins.
- `steps[i].code.code` runs as Python in a namespace shared across code steps.
  Connector modules are available by name. The final expression's return value
  and captured output replace `code.code_output` in the returned trajectory.
  Assignments remain available to subsequent steps.
- Both representations can occur in the same trajectory and execute in source
  order. Source objects are copied before recording fresh observations.

`gold_replay` records executable/executed step counts, each representation's
count, error indices, and `completed` or `completed_with_errors`. An executed
step here means an attempted execution, including a recorded exception. Empty
trajectories and malformed call/response pairs are rejected; comment-only code
is recorded as an execution error. Syntax and runtime errors are retained while
later steps continue, so a recovery or a later failure remains inspectable.

Check **both** `gold_replay` and `assertion` when interpreting evidence. An
assertion pass does not erase a gold execution error, certify the task's semantic
requirements, or establish a new benchmark score. A completed process is not
itself a passing validation result.

## Regression tests

```bash
uv run pytest -q tests/unittests/scripts/test_validate_offline_replay.py
```

The suite covers all replay formats, mixed ordering, persistent code bindings,
fresh observations, name ambiguity, empty/malformed replay, execution errors,
source preservation, and the unchanged saved-state comparison path.
