# Task data format

Tasks are distributed as the Hugging Face dataset
[`google/MultiVerse`](https://huggingface.co/datasets/google/MultiVerse):
Parquet files with one row per task. The files of one setting (`ST`, `IF`,
`MT`, `MTIF`) are under `data/<SETTING>/` and are named
`<split>-NNNNN-of-NNNNN.parquet`. Each data version is a revision of the
repository named after the version, for example `v1.0.0` and `v1.1.0`; the
default revision holds the latest version.

## Dataset references

A dataset reference names the tasks of one setting. `multiverse eval` and
`multiverse harness_serve` take it as `--input`; `multiverse visualize --input`
takes Hugging Face references only. `multiverse eval` needs none for the
released dataset:
`--settings` names the task settings (all four by default) and
`--data_version` the data release, and each setting is read from
`hf://datasets/google/MultiVerse@<data_version>/data/<SETTING>`. A reference
is one of:

- `hf://datasets/<repository>[@<revision>]/<path>`: a directory or a Parquet
  file inside a Hugging Face dataset repository, for example
  `hf://datasets/google/MultiVerse@v1.1.0/data/ST`. Without `@<revision>` the
  default revision is read.
- A local directory that holds the Parquet files of one setting and one
  split, such as `data/ST` of a downloaded copy of the dataset.
- A local Parquet task file.

Files of a Hub reference are downloaded once into the Hugging Face cache. A
private or gated repository needs an access token in `HF_TOKEN`. To work
without network access, download the dataset first and pass the local
directory:

```bash
uv run hf download google/MultiVerse --repo-type dataset --revision v1.1.0 \
  --local-dir MultiVerse-v1.1.0
uv run multiverse eval --input MultiVerse-v1.1.0/data/ST \
  --eval_name local-copy-ST --agent_model openai/gpt-6-luna
```

## Rows and task JSON

The [task schema](task-schema.md) lists every field of the task JSON, with
its type and meaning. A row has one column for every top-level field of a
task:

- A nested field is stored as JSON text that uses the field names of the
  schema: `user_simulation_metadata`, `environment_config`, `verification`,
  `gold_trajectories` and `task_properties`.
- A plain field keeps its value: `task_id` and `contamination_canary`.
- A null means that the field is not set.

The rows also carry derived columns (`id`, `setting`, `task_name`,
`scenario_type`, `main_capabilities`, `available_services` and `query`). They
repeat parts of a task for filtering and for dataset viewers and are not part
of the task.

`multiverse.benchmark.tasks.parse_samples(reference)` returns the task JSON
of every row in file order, and `multiverse.schema.task_schema.task_from_row`
converts one row. A column that this release does not know is an error, so a
newer dataset is never read with part of a task missing.

To evaluate tasks of your own, write their task JSON to a Parquet task file
with `multiverse.benchmark.tasks.write_tasks(path, tasks)` and pass the file
as the dataset reference.

## Field names

The [task schema](task-schema.md) uses one name for every field: `task_id`,
`verification`, `query`, `expected_outcome`, `available_services`,
`setup_code`, `assertion_code`, `gold_db_diff`, `reference_response` and
`tool_call_count` are the names to use in task JSON and in code. A result file
copies some of them under names of its own (`case_description` for
`expected_outcome` and `gold_db_diff` for `gold_db_diff`). The result field
`available_services` contains lowercase connector names. The task field
`environment_config.available_services` contains records with a `connector` key.
The [result files guide](result-files.md#a-result-file) lists the result fields.
`tool_call_count` is a string field.

The [`Connector`](task-schema.md#connector) and
[`TaskCategory`](task-schema.md#taskcategory) enums list the values that the
tasks use.

Task setup is built from the install and setup code of
`environment_config.initialization`. The rubrics of a task are those of
`verification.rubrics` and of the developer instruction chunks in
`environment_config.developer_instruction`.

## Canary metadata

The `contamination_canary` of a task is
`MULTIVERSE-CANARY-<benchmark UUID>-<task token>`: a marker shared by all
tasks, followed by a 128-bit token of that task. A task keeps its token in
every data version it appears in.

The shared marker is published in [`CANARY.md`](../CANARY.md) and in the
dataset card. Redistributors should preserve the canaries and exclude marked
evaluation data from training corpora.

Canaries are host-only metadata. The agent, user simulator, and verifiers
receive explicit projections of a task that exclude them, and so do the harness
bootstrap files that an agent can read. Do not pass the complete task JSON
into a model context or agent workspace. Canary recognition is an exposure
signal; failure to recognize one does not prove lack of exposure.

A result record carries the `contamination_canary` of its task, so a
published trajectory is marked like the task it attempts. The host adds the
field when it publishes the result, after inference and scoring of the task
have finished. Verifiers read named fields of a result and never this one.

The Python files of an API release carry a different marker, the tool canary
(`MULTIVERSE-TOOLS-CANARY-<UUID>`), in a comment after the license header. It
does not contain the marker of the tasks, so the two are filtered and detected
separately. The comment is not part of a tool name, description, schema, or
database.

## Task JSON and results

`multiverse.schema.task_schema.normalize_task` returns an independent copy of a
task and leaves every key as it is. Result records keep the names of `query`,
`reference_response` and `assertion_code`; the other copied fields have names
of their own.

Sample IDs are `NNNNN_<task_id>`, with the index taken from the position of
the task in its setting. Extraction cache directories include both the SHA256
of the dataset files and `TASK_SCHEMA_FINGERPRINT`, so a change of the task
columns cannot reuse stale JSON. The directory format is
`<dataset_name>-<dataset_sha256>-schema-<schema_fingerprint>/`. CLI selectors
such as `--samples` accept the `task_id` of the dataset, or the sample ID that
the results use (`NNNNN_<task_id>`).

Each result record carries an inference identity and a scoring identity
computed from the task JSON. A run can be resumed or rescored only against
the task data it was started with. Run metadata records the dataset reference
and the SHA256 of the dataset files.
