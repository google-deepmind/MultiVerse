# Result files

This page describes what an evaluation run writes under `output/results/` (or
under `results/` of the folder given with `--output`), for
readers who process results with their own code. The
[result viewer](../results-viewer/README.md) reads the same files.

## Layout of a run

```text
output/results/<eval_name>/<SETTING>/
  <sample_id>.<run_ts>.json           one case: trajectory, database states, scores
  run_metadata.<run_ts>.json          settings of one invocation
  run_metadata.json                   the newest invocation, and all of them under `runs`
  run_metadata.lock                   lock file for writing the run metadata; empty
  outcome_report.<run_ts>.json        counts by outcome and the category of each case
  skip_report.<run_ts>.md             the skipped cases of one invocation, for reading
  result_summary.csv                  one row per task
  scoring_disagreements.json          cases whose checks disagree with one another
```

Each task setting of the released dataset (`ST`, `IF`, `MT`, `MTIF`) is a run
of its own, in the folder `<SETTING>` of its evaluation:
`uv run multiverse eval --eval_name inkling-2-mini --agent_model inkling_2_mini`
writes `output/results/inkling-2-mini/ST/`,
`output/results/inkling-2-mini/IF/`, and so on. The name of such a run is
`inkling-2-mini/ST`, and `run_metadata.json` and the reports record it as
`eval_name`. An evaluation with `--input` is one run, and its files are in
`output/results/<eval_name>/` itself. A folder under `output/results/` is
either one run or the group of the runs of one evaluation: `multiverse eval`
does not save a run inside the folder of another run, or under the name of a
group.

An evaluation holds the results of one model. Each result file names it in
`model_name`: the resolved name of the agent model, such as
`gemini-3.5-flash`. For a model on your own vLLM server the name ends with a
fingerprint of the vLLM route, as in `vllm_local_inkling-2-mini__a3a1a8f711ae`;
the address of the server is not part of it.
`multiverse eval` does not add results of another model to an evaluation; it
asks for another `--eval_name`. The same model with another setting of its
configuration, such as its reasoning effort, continues the evaluation, and
the cases recorded under the other setting are run again.

A case is one task of a run. The result files of a run are the JSON files
whose names start with a sample ID; every other file in the folder is a record
of the run.

- `run_ts` names one invocation of `multiverse eval`: its start time in UTC as
  `YYYYMMDD_HHMMSS_ffffff`, then `-` and eight hexadecimal digits. Running a
  case again adds a file with a later `run_ts`. The newest file of a case is
  its result; earlier ones are kept.
- `sample_id` is `NNNNN_<task_id>`: the position of the task in the input
  dataset as five digits, then the `task_id` of the dataset.
- `result_summary.csv` exists only when every case of the run is scored. The
  names of its value columns start with the name of the model.
- Every time in these files is in UTC, written as ISO 8601 with `Z`. The one
  exception is `context_description`, which holds the simulated date and time
  of the task.

`run_metadata` records what is needed to tell runs apart: the command, the
agent, user simulator and verifier models with their routes, the harness, the
API version, the hash of the input dataset (`dataset_sha256`), the code commit
(`git_commit`, `git_dirty`, and `git_new_model_files`, the user's own new model files, which do not make `git_dirty` true), the image ids, the limit on model calls, and the
limit on one model request (`model_call_timeout_seconds`). Its
paths are those of the machine that ran the evaluation.

For a model on your own vLLM server (the `local` access profile),
`vllm_routing.endpoints[].served_models` describes each configured model as it
was served when the invocation started, by served model name:

```json
"served_models": {
  "inkling-2-mini": {
    "max_model_len": 262144,
    "vllm_version": "0.34.1rc1.dev326+g3a0b7f12c",
    "repository": "thinkingmachines/Inkling-2-Mini",
    "revision": null,
    "quantization": null,
    "dtype": null,
    "tool_call_parser": "inkling",
    "reasoning_parser": "inkling"
  }
}
```

`max_model_len` and `vllm_version` are what the server reported (`/v1/models`
and `/version`); a value it did not report has no key. The other six fields are
what the model file's `deployment` section declares, `null` where the section
leaves a field out, and they are absent for a model without that section. They
are declarations and are not checked against the server. The object is
recorded in `run_metadata` only: it is not part of the route fingerprint, of
the model name, or of any result file, so a server restarted with another
context window or vLLM version continues the same run.

## A result file

A result file is one JSON object. Its first field, `schema_version`, is the
version of the format described here (currently `1`).

| Field | Content |
| --- | --- |
| **Identity** | |
| `schema_version` | Version of this format |
| `sample_id`, `model_name`, `agent` | The case. `agent` is `bare_harness_agent` for the bare harness and `end_user_harness_agent` for an end-user harness |
| `api_version`, `user_simulator_model`, `verifier_model`, `scored_at` | The API version of the simulated services, the two other models of the run, and when the case was scored |
| `multiverse_inference_identity`, `multiverse_scoring_identity` | The settings the case was run and scored under. Resuming a run compares them to decide whether a stored result still applies |
| `contamination_canary` | The canary of the task. See the [canary notice](../CANARY.md) |
| **The task, copied from the dataset** | |
| `query`, `context_description` | The user query and the simulated date and time |
| `multiturn_info` | The user goals of a multi-turn task as text; empty for a single-turn task |
| `developer_instructions`, `developer_instruction_text` | The developer instructions with their rubrics, and their text; `null` for a task without them |
| `case_description` | The expected outcome of the task |
| `available_services` | Lowercase connector names, such as `["gridwell_mail", "slick"]` |
| `rubrics`, `assertion_code`, `reference_response`, `gold_db_diff` | What the verifiers check against: the rubrics by verifier, the final assertions, the reference final response (empty when the task has none) and the reference database changes |
| **The run** | |
| `trajectory` | The trajectory. See below |
| `final_response_text` | The agent's final response |
| `termination_reason`, `termination_error` | How the run ended: `completed`, or the reason it stopped |
| `number_of_model_calls`, `number_of_tool_calls`, `number_of_turns` | Model calls, tool calls, and agent turns (1 for a single-turn task) |
| `agent_token_usage`, `user_simulator_token_usage`, `verifier_token_usage` | Tokens of the model calls of the agent, of the user simulator and of the verifiers, each on its own. See [token usage](../README.md#token-usage) |
| `time_taken_minutes` | Minutes spent by the agent and the user simulator, without scoring |
| `model_call_timeout_seconds` | The limit on one request to a model that the case ran under, in seconds (`--model_call_timeout_seconds`) |
| `agent_model_supports_thinking`, `developer_instruction_placement`, `developer_instruction_injection` | Whether the model supports reasoning, which message carried the developer instructions, and, for an end-user harness, the evidence that they reached its system prompt |
| `skipped`, `skip_kind`, `skip_reason`, `failure_disposition` | Present on a skipped case: an infrastructure or security failure, which is not a model failure |
| **Database states** | |
| `initial_db_state`, `final_db_state` | The databases of the services before and after the run |
| `db_diff` | The changes the agent made, as a JSON list in a string |
| `gold_final_db_state` | The initial state with the reference changes applied |
| **Scores** | |
| `final_assertion_verdict`, `final_assertion_errors`, `assertion_failing_line`, `setup_errors` | The verdict of the final assertions and, when they fail, why |
| `verifier_dimension_status` | For each verifier: `scored`, `not_applicable` or `error` |
| `verifier_votes` | Every voter (`voter_id`), with its `verdict` and `output_text` for each verifier |
| `verifier_<verifier>_verdict`, `_output_text`, `_majority_vote_verdict_representer` | The majority verdict of one verifier, the rationale of the pass that represents it, and the number of that pass |

The verifier names in these fields are `dblevel` (database changes against the
reference changes), `final_response` (final response against the reference
response) and `instruction` (developer instructions). They are the DB level,
Final response and Instruction checks of the
[README](../README.md#outputs-and-metrics). A case passes when the final
assertion and the DB-level check pass and no applicable optional check fails.

Database states are most of a result file: a file is several megabytes, and
the 400 tasks of an evaluation take a few gigabytes. The files compress to
less than a tenth of their size.

## The trajectory

`trajectory` is the list of messages of the run, in order. Each message is
`{"type": ..., "data": {...}}`:

| `type` | `data` |
| --- | --- |
| `system` | `content`: the system prompt, with the developer instructions when they are placed there |
| `human` | `content`: a user message. The first one starts with `USER_QUERY:`. A multi-turn trajectory ends with an empty user message when the dialogue is over |
| `ai` | One model call. `content` is a string or a list of blocks of type `text`, `thinking` (reasoning) and `tool_use`; `tool_calls` lists the calls as `{id, name, args}`; `usage_metadata` holds the token counts of the call |
| `tool` | One tool result: `tool_call_id`, `name`, and `content` |

Three points matter when parsing:

- **Tool results are text.** `tool.data.content` is the string the agent
  received: the Python literal form of the value the tool returned, not JSON
  (`{'id': 1, 'done': True}`). `ast.literal_eval` reads it.
- **The last entry is a summary, not a message.** It has no `type`. Its
  `number_of_messages` counts the preceding messages and
  `final_assertion_passed` records the final assertion verdict.
  `tool_call_results` lists each tool call with its response, and
  `number_of_tool_calls` counts those calls.
- **`ai` messages carry provider fields.** Besides the fields above, an `ai`
  message keeps what its provider returned for replay and diagnosis, for
  example `finish_reason`, `terminal_outcome`, `gemini_replay`,
  `responses_output`, `reasoning_details` or `served_by`. Which ones are
  present depends on the provider. A run under an end-user harness adds fields
  that tie its messages to the harness's own turns.

Of the trajectory, the verifiers read the visible text, the tool calls and the
tool results. They do not read reasoning, token counts, or the provider
fields.

## Compatibility

`schema_version` changes when a field is renamed or removed, or when its type
or meaning changes. Adding a field does not change it, so a reader should
ignore fields it does not know. The trajectory of a run under an end-user
harness, and the provider fields of `ai` messages, follow the harness and the
provider and can gain fields in the same way.
