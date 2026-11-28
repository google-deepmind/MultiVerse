# Evaluating a model served with vLLM

This guide shows how to evaluate a model that you serve yourself with
[vLLM](https://docs.vllm.ai), for example an open-weight model on one GPU.
The short version is in the
[main README](../../README.md#evaluating-a-model-you-host-yourself).

The server and the evaluation are separate commands. Nothing in MultiVerse
starts or stops your server.

## How it fits together

| Role | Runs | Needs |
|---|---|---|
| GPU machine | `vllm serve` | a GPU and a vLLM version that supports the model |
| Evaluation machine | `multiverse eval` | Docker, this repository, and a Gemini key for the user simulator and the verifiers |

The two roles can be one machine. When they are two, the evaluation machine
reaches the server through an SSH port forward, because MultiVerse only talks
to a vLLM server on a loopback address.

Rented GPUs that are containers themselves, such as RunPod Pods, cannot run
Docker. They can serve the model, and the evaluation then runs on another
machine.

## What to check before a long run

| | |
|---|---|
| Tool calling | Every task is solved through tool calls. The server must be started with the model's tool-call parser, and with its reasoning parser if the model reasons. Without them every case fails. |
| Context length | The first request of a task carries the declarations of all its tools. See the numbers below. |
| Time | See the numbers below. The server, not the evaluation, sets the pace. |
| Request limit | One request to the model may take 240 seconds by default. See [Slow responses](#slow-responses). |
| Verifiers | The user simulator and the verifiers use Gemini by default, so `GEMINI_API_KEY` is needed even when the evaluated model is your own. |

Numbers from one run of a self-hosted model on one H100 (data release v1.1.0,
built-in agent, three task settings of about 100 tasks each). Token counts
depend on the model's tokenizer, so read them as orders of magnitude:

- The first request of a task had a median of 76,000 to 95,000 tokens,
  depending on the task setting, and reached 193,000.
- The largest request of a task was above 131,072 tokens in about half of the
  cases (55 of 99, 48 of 100 and 64 of 100).
- With a 262,144-token window, 10 of 299 cases ended because the conversation
  no longer fit, 9 of them in the multi-turn setting.
- One task setting took between 2 hours 20 minutes and 2 hours 51 minutes with
  four to six tasks in parallel. The server generated 100 to 165 tokens per
  second in total, whatever the number of parallel tasks.

A model served with a window well below 131,072 tokens cannot complete most
tasks.

## 1. Describe the model

Add one JSON file under `multiverse/model_registry/configs/`. Start from
[`examples/vllm-self-hosted.json`](../../multiverse/model_registry/configs/examples/vllm-self-hosted.json).
This guide uses the model of the
[README's walkthrough](../../README.md#5-evaluate-a-model-of-your-own),
[`Qwen/Qwen3.5-0.8B`](https://huggingface.co/Qwen/Qwen3.5-0.8B), in the file
`multiverse/model_registry/configs/qwen3.5-0.8b.json`:

```json
{
  "alias": "qwen3_5_0_8b",
  "name": "qwen3.5-0.8b",
  "provider": "vllm",
  "capabilities": {
    "context_window": 262144,
    "max_output_tokens": 16384,
    "supports_thinking": true,
    "supports_sampling": true,
    "thinking_efforts": ["low", "medium", "high"]
  },
  "generation": {"thinking_level": "high"},
  "deployment": {
    "repository": "Qwen/Qwen3.5-0.8B",
    "max_model_len": 262144,
    "tool_call_parser": "qwen3_coder",
    "reasoning_parser": "qwen3"
  }
}
```

- `alias` is the name you pass to `--action_models`; `name` is the name the
  server is told to serve.
- `deployment.repository` is the model's repository on Hugging Face, and
  `tool_call_parser` and `reasoning_parser` are the parsers that vLLM
  documents for the model.
- `deployment` describes how the server is started. Only `repository` and
  `max_model_len` are required. Every other field is optional, and a field you
  leave out is not passed to vLLM, so vLLM's own default applies. The
  [model configuration guide](../../multiverse/model_registry/configs/README.md#managed-vllm-models-in-the-same-directory)
  lists all fields.
- `capabilities.context_window` must be the window the server serves, which is
  `deployment.max_model_len`.
- A model that does not reason has `"supports_thinking": false`, no
  `thinking_efforts`, an empty `generation` section, and no
  `reasoning_parser`.

Check the file without starting anything:

```bash
uv run python tools/validate_model_config.py \
  --file multiverse/model_registry/configs/qwen3.5-0.8b.json
```

For a first try, a file is not needed: `--action_models vllm/<served-name>`
evaluates whatever model the server serves under that name, with generic
settings and no reasoning.

## 2. Print the commands

```bash
multiverse vllm_commands qwen3_5_0_8b --gpu_host user@gpu-host
```

This prints the `vllm serve` command for the GPU machine, the SSH command that
forwards its port, a check, and the evaluation command. It starts nothing.
Leave out `--gpu_host` when the GPU is in the evaluation machine. Write
`user@gpu-host:2222` when SSH listens on another port, and add `--port N` to
use a loopback port other than 8777.

## 3. Start the server

On the GPU machine, install the vLLM version that the model needs. A new model
often needs a recent or nightly build, and its model card or vLLM's recipe page
says which. Then run the printed `vllm serve` command and leave it running, for
example in `tmux`. The server is ready when this answers with the model's name:

```bash
curl -s http://127.0.0.1:8777/v1/models
```

The command binds the server to `127.0.0.1`. If you start it with vLLM's
`--api-key` option, set the same value as `LOCAL_VLLM_API_KEY` on the
evaluation machine.

## 4. Connect the two machines

Skip this step when the GPU is in the evaluation machine. Otherwise run the
printed forward on the evaluation machine and leave it running:

```bash
ssh -NT -L 8777:127.0.0.1:8777 user@gpu-host
```

A vLLM model uses `http://127.0.0.1:8777/v1` unless `LOCAL_VLLM_API_BASE` names
another address. The address must be a loopback one of the form
`http://127.0.0.1:PORT/v1`; network addresses, redirects, credentials in the
address, query strings and fragments are rejected.

## 5. Evaluate

Run one task first, then everything:

```bash
multiverse eval --eval_name qwen3.5-0.8b-debug --action_models qwen3_5_0_8b \
  --settings ST --limit 1
multiverse eval --eval_name qwen3.5-0.8b --action_models qwen3_5_0_8b
```

The second command evaluates the four task settings one after another and
saves them as `qwen3.5-0.8b-ST`, `qwen3.5-0.8b-IF`, `qwen3.5-0.8b-MT` and
`qwen3.5-0.8b-MTIF`.

`MULTIVERSE_MAX_THREADS` sets how many tasks run in parallel (default 4). More
is not always faster: all parallel conversations share the server's cache, and
when it is full the server evicts and recomputes prompts. vLLM prints the size
of the cache at startup ("GPU KV cache size"). In the run above an H100 held
about 595,000 tokens, four parallel tasks fit, and six stalled the server for
minutes at a time.

## If the server stops

When a case fails because the server did not answer, the evaluation checks the
server again. If it is gone, the evaluation starts no further tasks, lets the
running ones end, prints what happened, and exits with status 74. The
remaining task settings are not started either.

Restart the server, wait until `/v1/models` answers, and run the same
`multiverse eval` command again. Finished cases are kept and only the others
are evaluated. In a submission, the cases that were cut off count as retried
after an infrastructure failure, which is allowed.

For an unattended run, a loop on the GPU machine restarts the server when its
process is gone:

```bash
while true; do
  pgrep -f "bin/[v]llm serve" > /dev/null || <the vllm serve command>
  sleep 20
done
```

## Slow responses

One request to the model may take 240 seconds. A request that runs past the
limit is retried up to ten times, and then the case is skipped as an
infrastructure failure, not scored. A model that generates slowly, or that
sometimes produces very long reasoning, can hit this on every attempt.

Compare the limit with your server: `max_output_tokens` divided by the tokens
per second one request gets is the time the longest allowed response needs.
Then either lower `max_output_tokens` in the model file, or raise the limit:

```bash
multiverse eval --eval_name qwen3.5-0.8b --action_models qwen3_5_0_8b \
  --model_call_timeout_seconds 900
```

The limit is recorded with the results, and a run can be resumed under a
longer limit: skipped cases are retried and scored ones are kept.

## What is recorded about the server

The run metadata of every run (`run_metadata.json`, field `vllm_routing`)
states that the endpoint was the user's own (`profile: local`,
`trust: user_managed_unattested`) and, for each model, how it was served:

- reported by the server: the context length (`max_model_len`) and the vLLM
  version;
- as declared in the model file: `repository`, `revision`, `quantization`,
  `dtype`, `tool_call_parser` and `reasoning_parser`.

The endpoint address and keys are never recorded. A
[leaderboard submission](../../docs/leaderboard-submission.md) shows these
settings with the entry, and it is refused when the context length the server
reports differs from `capabilities.context_window` in the model file.

## Harnesses, user simulator and verifiers

A vLLM model can be the action model of the built-in agent and of Hermes,
OpenClaw, OpenCode and OpenHands, and it can be the user simulator or the
verifier alongside any of them. Each harness uses the selected model's own key
variable; the generic OpenAI credentials are not redirected. Hermes, OpenCode
and OpenHands call the loopback endpoint directly. OpenClaw's isolated gateway
reaches it through a relay on its trusted bridge, which accepts only a per-run
token. The pinned Hermes rejects context windows below 64,000 tokens.

## A small end-to-end check

To check a new model with one tiny task whose result can be verified without a
model-based grade:

```sh
PYTHONPATH="$PWD:$PWD/cli" .venv/bin/python tools/vllm/create_e2e_sample.py \
  --output_dir /tmp/vllm-e2e-samples
python tools/vllm/verify_e2e_result.py output/results/<eval-name>
```

## Troubleshooting

- **The model never calls a tool, or tool calls arrive as text.** The server
  was started without `--enable-auto-tool-choice` and the model's
  `--tool-call-parser`. Use the command that `multiverse vllm_commands`
  prints.
- **`multiverse eval` stops at once with "endpoint" in the message.** Nothing
  answers on the loopback port. Check the server with `curl`, and the SSH
  forward if the GPU is another machine.
- **Cases end with `context_window`.** The conversation outgrew the served
  window. Serve a larger `max_model_len` if the GPU can hold it, and state the
  same number as `capabilities.context_window`.
- **Cases are skipped with a timeout.** See [Slow responses](#slow-responses).
- **`vllm` is installed in a virtual environment.** Put its `bin` directory
  first on `PATH` when starting the server; FlashInfer runs `ninja` by name.
- **RunPod.** Its `ssh.runpod.io` gateway cannot forward ports. Use the Pod's
  direct TCP SSH address for `ssh -L`.

## Operating an attested endpoint

Hosting a model for others behind a controller, with a pinned image and a
deployment report, is described in
[Secured vLLM deployment](secured-deployment.md). It is operator tooling and is
not needed to evaluate a model.
