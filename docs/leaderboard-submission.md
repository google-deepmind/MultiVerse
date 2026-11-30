# Submitting to the leaderboard

The [MultiVerse leaderboard](https://multiverse-benchmark.com) lists success
rates on the validation set of data release `v1.1.0`. `multiverse submit` turns
four finished evaluations of a model into a submission: it checks them, writes
a score file and a trajectory archive, and opens the pull request that adds
the two files, and with them the entry, to the leaderboard. A submission
needs a GitHub account and nothing else.

An entry is one model under one harness: the bare harness (`bare`) or one of
the [end-user harnesses](harnesses.md).

## 1. Evaluate the validation set

One command evaluates the four task settings, one after another. The
examples of this guide use the model of the
[README's walkthrough](../README.md#evaluating-a-model-of-your-own),
Inkling 2 Mini with the model configuration `inkling_2_mini`:

```bash
uv run multiverse eval \
  --eval_name inkling-2-mini \
  --agent_model inkling_2_mini \
  --max_retries 5
```

`--agent_model` takes a model configuration or a `provider/model` reference
such as `openai/gpt-6.1-terra`, and `--eval_name` is a name that you choose for
the results. Each setting is an evaluation of its own, saved as
`<eval_name>/<SETTING>`: here `inkling-2-mini/ST`, `inkling-2-mini/IF`,
`inkling-2-mini/MT`, and `inkling-2-mini/MTIF`. The
defaults of `--data_version` and `--api_version` are the release of the
leaderboard, `v1.1.0`. `--settings` limits a call to the settings you name,
for example to resume one of them.

For the results to be comparable with the entries of the leaderboard, the
run must meet these conditions. `multiverse submit` checks each of them.

- **The released tasks.** The input is the unchanged task file of each setting
  of `v1.1.0`, from the Hub or, with one `--input` evaluation for each
  setting, from a local copy with the same bytes.
- **The default settings.** API version `v1.1.0`, the default user simulator
  and verifier models, and the default limit on model calls. Do not pass
  `--user_simulator_model` or `--verifier_model`.
- **Verifier votes.** Use the default of `1` or `--verifier_votes 3` for all
  four settings. The experiments in the paper and the submissions made by the
  maintainers used three votes to reduce verifier noise, but in the paper's
  human audit of 200 trajectories, majority voting did not improve agreement
  with the human reviewers. Therefore, we accept submissions with one vote. The
  leaderboard shows the count in the entry's run details.
- **An unchanged evaluation.** Change nothing that comes from the benchmark:
  the tasks and the content they give the agent (the user query and the
  developer instructions), the tools and the simulated services (API code and
  databases), the user simulator and its prompt, the verifiers and their
  prompts, and the scoring. Changes needed to run your model
  are fine, such as a model file or a fix in the client code that connects a
  provider to an end-user harness. Trying models, settings, or methods on the
  validation set and submitting the best of them is allowed. Neither committed
  nor uncommitted changes are recorded; you confirm this rule when you publish
  (see below).
- **Your own agent is a method.** An agent of your own around the model,
  such as your own loop, planning, memory, tool-use strategy, or prompting
  around the task content, is welcome. Name it with `--method` (and give a page
  about it with `--method_url`): the entry is then shown as
  "<model> w/ <method>" under the harness it ran on, next to the model
  without it. Without `--method`, the agent prompt and loop of the harness
  must be unchanged. A method may not use the verifiers' output or the
  reference answers during a run.
- **Every case scored.** All 100 tasks of each setting need a scored result.
  Skipped cases are infrastructure failures, not model failures:
  `--max_retries` evaluates them again, and if some are left, run the same
  `multiverse eval` command again to [resume](../README.md#resuming-evaluations)
  until none is.
- **A limit on one model request that the model can meet.** One request to a
  model may take 240 seconds by default; a request that keeps running past
  the limit is retried, and then the case is skipped. A model that generates
  slowly has to finish its longest response within the limit: compare its
  longest output (`capabilities.max_output_tokens` of its configuration, or
  the model's own limit when the file states none) with the speed it generates
  at, and set a longer limit with `--model_call_timeout_seconds` where needed,
  also when resuming. The limits the cases ran under are part of the
  submission.
- **One model per submission.** The four evaluations are of the same model,
  as the four settings of one `--eval_name` are.

## 2. Check and pack

```bash
uv run multiverse submit inkling-2-mini \
  --model_name "Inkling 2 Mini" \
  --model_developer "Thinking Machines Lab" \
  --model_access open \
  --model_url https://huggingface.co/thinkingmachines/Inkling-2-Mini \
  --submitter "Thinking Machines Lab"
```

The evaluations are given by the name they were saved under (a folder under
`output/results/`, or under `results/` of the folder that `multiverse eval`
was given with `--output`; pass the same `--output` here) or by the path of
that folder. Evaluations in folders of
their own, such as one `--input` evaluation for each setting, are given one by
one, by name or by path, in any order:
`uv run multiverse submit eval-ST eval-IF eval-MT eval-MTIF` with the same
options. `--model_access` is `open` for an
open-weight model and `closed` for a proprietary one. `--model_url` is the
public page that best represents the model, such as its announcement, its
Hugging Face model card or its paper: the model name on the leaderboard links
to it. `--submitter_url` adds a link for the submitter. `--method` names your
own agent around the model, and `--method_url` a page about it, which the
method's name on the leaderboard links to; both are optional. Every address
must start with `https://`.

Without `--publish` nothing leaves your machine. The command reads the newest
result file of every case, reports each problem with the evaluation it belongs
to, and on success prints the success rates and writes two files to
`output/submissions/<entry>/` (with `--output`, to `submissions/<entry>/` of
that folder):

| File | Content |
| --- | --- |
| `<entry>.json` | The score file: the entry, the settings of the run, and the verdict of every check for each of the 400 tasks |
| `<entry>.trajectories.tar.gz` | The trajectory archive: for each task, the result file without the database states |

`<entry>` is the identifier of the model, then the harness:
`inkling_2_mini-bare`.
The identifier is the model name in lowercase with underscores; give another
one with `--model_id` (lowercase letters, digits and underscores), which a
name without ASCII letters or digits needs. A submission that fails a check
writes no files.

## 3. Publish

```bash
uv run multiverse submit inkling-2-mini \
  --model_name "Inkling 2 Mini" --model_developer "Thinking Machines Lab" \
  --model_access open \
  --model_url https://huggingface.co/thinkingmachines/Inkling-2-Mini \
  --submitter "Thinking Machines Lab" \
  --publish
```

The same command with `--publish` opens a pull request on the leaderboard
repository, from a fork under your GitHub account. Its one commit adds the two
files to
[`submissions/v1.1.0/`](https://github.com/multiverse-benchmark/multiverse-benchmark.github.io/tree/main/submissions):
the score file `<entry>.json` and, beside it, the trajectory archive
`<entry>.trajectories.tar.gz`. The score file names the archive by its sha256
and its size. An archive may be 95 MB at most: GitHub refuses a file of more
than 100 MB.

The command needs a GitHub account and a token that can fork a public
repository and open a pull request; a personal access token (classic) with the
`public_repo` scope, which gives write access to public repositories, is
enough. It takes the token from `GITHUB_TOKEN` or
`GH_TOKEN`, then from `GITHUB_TOKEN` in `.env`, then from a logged-in GitHub
CLI (`gh auth login`). With none of them, a terminal asks for the token and
saves it in `.env` as `GITHUB_TOKEN`; elsewhere the command tells you how to
add the two files by hand. The fork is made under your account if you have
none.

The description of the pull request ends with two boxes. Tick them on GitHub
to confirm that:

- nothing that comes from the benchmark was changed (the tasks and the content
  they give the agent, the tools and simulated services, the user simulator
  and its prompt, the verifiers and their prompts, and the scoring), and any
  change to the agent is declared as a method;
- each task has one scored attempt, and tasks were run again only after an
  infrastructure failure.

If one does not apply, say why in a comment on the pull request.

The leaderboard repository checks the pull request automatically and posts the
result as a comment. A maintainer then merges it once the boxes are ticked, and
the leaderboard is rebuilt with the new entry and its trajectories. To correct
an entry, run the command with `--publish` again: the new pull request replaces
both files.

## Submission rules

A maintainer reviews every submission by hand before it is merged. These rules
keep this review possible.

**At most one submission pull request per GitHub account, and one per model
and method, in any seven days.** The leaderboard repository applies this rule
automatically when a pull request is opened. It closes the pull request, with
a comment, when another pull request that adds or changes submission files was
opened less than seven days before it and

- was opened by the same GitHub account, or
- has a score file with the same model, by its identifier (`--model_id`, or
  the one made from `--model_name`) or its page (`--model_url`), and the same
  method (`--method`), or no method in both, whoever opened it.

The earlier pull request counts whether it is still open, was merged, or was
closed by a maintainer or by its author. A pull request that this rule closed
does not count, so one opened too soon does not make the wait longer; its
comment says from when a new one is accepted. The rule is applied again when
new commits are pushed to a pull request.

One pull request can add several entries, for example one model under several
harnesses. `multiverse submit --publish` opens a pull request for one entry;
to add another entry, run `multiverse submit` without `--publish` for it and
add its two files to the branch of your open pull request (on GitHub, "Add
file" on the branch, or a push to it). A second pull request with another
entry within seven days is closed.

To correct a pull request that is still open, run the same
`multiverse submit ... --publish` command again. When every earlier pull
request that counts is still open, comes from your account, and has the files
of the same entry, the new pull request replaces them, and they are closed. A
correction of an entry that is already merged is a new submission: if the rule
closes it, say so in a comment on the pull request, and a maintainer can
reopen it.

**Anyone can submit a publicly available model.** A model is publicly
available when anyone can download its weights or call it through a public
API. You can submit results for such a model also when you did not develop
it: the score file names the developer (`--model_developer`) and the submitter
(`--submitter`) separately. A model that is not publicly available, such as an
unreleased checkpoint, can only be submitted by its developer.

**The submitter must be identifiable.** The GitHub account that opens the pull
request is the owner of the token that `multiverse submit --publish` uses
(from `GITHUB_TOKEN`, `GH_TOKEN`, `.env`, or the logged-in GitHub CLI), not the
`--submitter` name. Use an account that is clearly connected to you or your
organization, not a throwaway account. If the maintainers cannot tell who
submitted an entry, they may ask for more information on the pull request
before merging it.

An account that abuses the submission process, for example by repeatedly
opening pull requests that the limit closes, or by claiming a name or a model
that is not its own, can be permanently blocked from submitting to the
leaderboard.

**About submitted entries.** The validation set leaderboard accepts
submissions so that results are easy to access and share across the community,
and it relies on the trust and good faith of each submitter. The checks
confirm that an entry's numbers follow from its published trajectories and
verifier votes, but neither the evaluation nor the verification is run again,
so results submitted by anyone other than the maintainers are not guaranteed
to be accurate or free of fabrication. For a controlled comparison, run the
evaluation yourself. If you suspect that a submission is fabricated, comment
on its
[pull request](https://github.com/multiverse-benchmark/multiverse-benchmark.github.io/pulls?q=is%3Apr),
tagging @multiverse-benchmark.

## What becomes public

The score file and the trajectory archive are public once you publish: both
are files of the pull request, and of the leaderboard repository after it is
merged. The archive holds, for every task, the system prompt and the messages of the run,
the model's visible text and reasoning text, its tool calls and their
results, token counts, the final response, the changes the run made to the
databases, and every verifier vote with its rationale. It leaves out the
database states, the copies of the task, and the provider-specific fields of a
model message other than `finish_reason`.

The score file holds no path of your machine. Before writing the archive,
`multiverse submit` stops if a trajectory contains your home directory or the
value of an environment variable whose name suggests a credential.

## How an entry is checked

The scores are your own: the leaderboard does not repeat the run. The checks,
which run in `multiverse submit` and again on the pull request, establish that
the entry is complete, that it was run under the settings above, and that its
numbers follow from the published trajectories:

- every one of the 400 validation tasks has a result, with the task's setting;
- each applicable LLM verifier has the declared number of votes on every task.
  With one vote its verdict is that vote. With three it is the majority.
  Which checks apply is a property of the task, so a failed check cannot be
  reported as not applicable;
- a task counts as passed exactly when the final assertion and the DB-level
  check pass and no other applicable check fails;
- the archive beside the score file is the file the score file names by sha256
  and size, and for every task the verifier votes in it give the verdicts of
  the score file.

## Run settings

A submission states the settings of the run that can affect its result, and
the leaderboard shows them with the entry:

- the settings of the agent model, as every result file records them: the
  model and its provider, the context window and the limits on input and
  output tokens, whether sampling parameters are sent and the temperature, the
  reasoning effort or budget, and the route of the requests (`name`,
  `provider`, `transport`, `context_window`, `max_input_tokens`, `max_tokens`,
  `supports_sampling`, `default_temperature`, `supports_thinking`,
  `thinking_level`, `thinking_contract`, `thinking_budget_tokens`,
  `whole_toolset_discovery`, `openrouter_provider_pin`,
  `openrouter_quantization_pin`, `vllm_profile`);
- for a self-hosted model, how it was served, where the invocation recorded
  it: the model files (`repository`, `revision`), their precision
  (`quantization`, `dtype`), the parsers that turn the model's output into
  tool calls and reasoning (`tool_call_parser`, `reasoning_parser`), and the
  vLLM version the server reported (`vllm_version`);
- which message carried the developer instructions;
- the limit on model calls, and the limits on one model request.

The cases of an entry need not share the settings of the agent model. Where
some cases ran under other settings, for example with a larger context window,
the score file lists each settings record with its number of tasks. The model,
the agent and harness, the API version, the user simulator, the verifier, the
limit on model calls and the placement of the developer instructions are the
same for every case of an entry.

## Attempts

For every task, the score file states how often the task was attempted in its
evaluation:

- `scored`: the attempts that reached a score;
- `skipped`: the attempts that ended as an infrastructure failure.

Retrying a skipped case is part of a normal run. A task with more than one
scored attempt was run again after it already had a result: `--force` does
this, and so does resuming an evaluation under changed settings of the agent
model. The newest result of a task is the one submitted, and the entry shows
on the leaderboard how many tasks were run again after a scored result.

`multiverse submit` counts the attempts from the result files and the outcome
reports of the evaluation, and prints both totals. A result that was scored
again without running the model (`--force_score`) is one attempt. An attempt
whose result file was deleted by `--force` is counted from the outcome report
of its invocation. A case that an invocation did not bring to an end, because
the invocation stopped before the case was started or finished, is no attempt.
Like the scores, the counts are the submitter's own.

## The score file

A score file is one JSON object with `"format":
"multiverse-leaderboard-submission"` and `"schema_version": 1`.

| Field | Content |
| --- | --- |
| `release`, `split` | `v1.1.0`, `validation` |
| `entry.id` | `<model id>-<harness>`, or `<model id>_w_<method id>-<harness>` with a method; also the name of the file |
| `entry.model` | `id`, `name`, `developer`, `access` (`open` or `closed`), and `url`, the public page that best represents the model |
| `entry.method` | Only with `--method`: `id` (the name in lowercase with underscores), `name`, and `url` where given |
| `entry.harness` | `bare`, `hermes`, `opencode`, `openhands` or `openclaw` |
| `entry.submitter` | `name`, optional `url` |
| `entry.submitted_on` | The date of the submission |
| `run` | `api_version`, `agent`, `action_model`, `resolved_model_name`, `user_simulator_model`, `verifier_model`, `number_of_verifier_votes`, `max_model_calls_allowed`, `completed_at`, and `agent_token_usage`, `user_simulator_token_usage` and `verifier_token_usage`: the sum of each over the cases, given when every case reports it |
| `run.model_call_timeout_seconds` | The limits on one model request that the cases ran under, in ascending order; `[240]` for a run under the default |
| `run.action_model_behavior` | The settings of the agent model that the cases ran under: a list of `{tasks, settings}`, the most frequent first; one entry when every case ran under the same settings |
| `run.developer_instruction_placement` | `system` or `user`: the message that carried the developer instructions |
| `run.datasets` | The sha256 of the task file of each setting |
| `tasks.<task_id>` | `setting`, `passed`, `checks`, `termination`, `model_calls`, `tool_calls`, `turns`, and `trajectory_sha256` of the task's file in the archive |
| `tasks.<task_id>.attempts` | `scored` and `skipped`: how often the task reached a score and how often it was skipped in its evaluation |
| `tasks.<task_id>.checks` | `final_assertion`, `dblevel`, `final_response`, `instruction`, each `pass`, `fail` or `not_applicable` |
| `summary` | Passed and scored tasks for `Average` and each setting |
| `trajectories` | `sha256` and `bytes` of the trajectory archive, the file `<entry>.trajectories.tar.gz` beside the score file |

The checks carry the names of the [result files](result-files.md).

## The trajectory archive

In the trajectory archive, the file of a task is `<entry>/<task_id>.json`,
written as ASCII JSON with sorted keys. It holds `task_id`, `setting`, and
these fields of the task's [result file](result-files.md):

| Group | Fields |
| --- | --- |
| The case | `schema_version`, `sample_id`, `model_name`, `agent`, `api_version`, `user_simulator_model`, `verifier_model`, `scored_at`, `contamination_canary` |
| The run | `trajectory`, `final_response_text`, `termination_reason`, `number_of_model_calls`, `number_of_tool_calls`, `number_of_turns`, `agent_token_usage`, `user_simulator_token_usage`, `verifier_token_usage`, `time_taken_minutes`, `model_call_timeout_seconds`, `developer_instruction_placement`, `db_diff` |
| The scores | `final_assertion_verdict`, `final_assertion_errors`, `assertion_failing_line`, `setup_errors`, `verifier_dimension_status`, `verifier_votes`, and `verifier_<verifier>_verdict`, `_output_text` and `_majority_vote_verdict_representer` of each verifier |

It also holds `action_model_behavior`: the settings of the agent model from
the inference identity of the result file, as listed under
[run settings](#run-settings). Every other field of a result file is left out,
among them the database states (`initial_db_state`, `final_db_state`,
`gold_final_db_state`), the fields copied from the task, and the identity records.

Of each message in `trajectory` the archive keeps `content`, and for a model
message `tool_calls` (`id`, `name`, `args`), `usage_metadata` and
`finish_reason`, for a tool message `tool_call_id` and `name`. In a list of
content blocks it keeps the `text`, `thinking` and `tool_use` blocks.
Reasoning that a provider returns outside `content` is kept as text in
`reasoning_text` of the model message. The summary entry at the end of
`trajectory` is left out. The leaderboard refuses an archive whose messages
hold anything else.
