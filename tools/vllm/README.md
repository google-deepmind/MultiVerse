# Evaluating a model served with vLLM

This guide shows how to evaluate a model that you serve yourself with
[vLLM](https://docs.vllm.ai), for example an open-weight model on one GPU.
The short version is in the
[main README](../../README.md#evaluating-a-model-of-your-own).

The server and the evaluation are separate commands. Nothing in MultiVerse
starts or stops your server.

## How it fits together

| Role | Runs | Needs |
|---|---|---|
| GPU machine | `vllm serve` | a GPU and a vLLM version that supports the model |
| Evaluation machine | `multiverse eval` | Docker, this repository, and a Gemini key for the user simulator and the verifiers |

The two roles can be one machine. When they are two, the evaluation is given
the address of the GPU machine with `--vllm_host` and `--vllm_port`.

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
bare harness, the four task settings of 100 tasks each). Token counts
depend on the model's tokenizer, so read them as orders of magnitude:

- The first request of a task had a median of 87,000 to 95,000 tokens,
  depending on the task setting, and reached 193,000.
- The largest request of a task was above 131,072 tokens in about half of the
  cases (55 of 99, 48 of 100, 64 of 100 and 48 of 100).
- With a 262,144-token window, 13 of 399 cases ended because the conversation
  no longer fit, 12 of them in the two multi-turn settings. In 3 more the
  answer was cut short because the request had nearly filled the window.
- One task setting took between 2 hours 20 minutes and 2 hours 57 minutes with
  four to six tasks in parallel. The server generated 100 to 165 tokens per
  second in total, whatever the number of parallel tasks.

A model served with a window well below 131,072 tokens cannot complete most
tasks.

## 1. Describe the model

Add one JSON file under `multiverse/model_registry/configs/`. Start from
[`examples/vllm-self-hosted.json`](../../multiverse/model_registry/configs/examples/vllm-self-hosted.json).
This guide uses the model of the
[README's walkthrough](../../README.md#evaluating-a-model-of-your-own),
[`thinkingmachines/Inkling-2-Mini`](https://huggingface.co/thinkingmachines/Inkling-2-Mini), in the file
`multiverse/model_registry/configs/inkling-2-mini.json`:

```json
{
  "alias": "inkling_2_mini",
  "name": "inkling-2-mini",
  "provider": "vllm",
  "deployment": {
    "repository": "thinkingmachines/Inkling-2-Mini",
    "max_model_len": 262144,
    "tool_call_parser": "inkling",
    "reasoning_parser": "inkling"
  }
}
```

- `alias` is the name you pass to `--agent_model`; `name` is the name the
  server is told to serve.
- `deployment.repository` is the model's repository on Hugging Face, and
  `tool_call_parser` and `reasoning_parser` are the parsers that vLLM
  documents for the model.
- `deployment` describes how the server is started. Only `repository` and
  `max_model_len` are required. Every other field is optional, and a field you
  leave out is not passed to vLLM, so vLLM's own default applies. The
  [model configuration guide](../../docs/model-configuration.md#managed-vllm-models-in-the-same-directory)
  lists all fields.
- Everything else is a default, read from
  [`_vllm_default.json`](../../multiverse/model_registry/configs/_vllm_default.json).
  The context window is `deployment.max_model_len`, and the model reasons, at
  effort high, when the file names a `reasoning_parser`. Leave the parser out
  for a model that does not reason.

For a first try, a file is not needed: `--agent_model vllm/<served-name>`
evaluates whatever model the server serves under that name, with generic
settings and no reasoning.

## 2. Print the commands

```bash
export GPU_HOST=127.0.0.1  # replace with the public IP address if necessary
uv run multiverse vllm_commands inkling_2_mini --vllm_host ${GPU_HOST}
```

This prints the `vllm serve` command for the GPU machine, a check, and the
evaluation command. It starts nothing. `GPU_HOST` is the name or the IP
address of the GPU machine; leave the option out when the GPU is in the
evaluation machine. `--port N` makes the server listen on a port other than 8777, and
`--vllm_port N` is the port under which the evaluation machine reaches the
server when that is another number, as on a rented machine that maps the
server's port.

## 3. Start the server

On the GPU machine, install the vLLM version that the model needs. A new model
often needs a recent or nightly build, and its model card or vLLM's recipe page
says which. Inkling 2 Mini needs vLLM 0.35.0 or newer; until that version is
released, the nightly build has it:

```bash
uv venv --python 3.12 vllm-env
source vllm-env/bin/activate
uv pip install -U vllm --torch-backend=auto \
  --extra-index-url https://wheels.vllm.ai/nightly
```

Then run the printed `vllm serve` command and leave it running, for example in
`tmux`. The server is ready when this answers with the model's name:

```bash
curl -s http://127.0.0.1:8777/v1/models
```

Without `--vllm_host` the command binds the server to `127.0.0.1`, and only
this machine reaches it. With `--vllm_host` it binds `0.0.0.0`, so that the
evaluation machine reaches it over the network.

vLLM sets the server's random seed to `0` by default, and the evaluation sends
no seed of its own, so a server started with the same command samples with the
same seed every time. To get different results from a repeated run, keep using
the same server or start the server with another seed, for example `--seed 1`.

## 4. Two machines

Skip this step when the GPU is in the evaluation machine.

- **The address.** `uv run multiverse eval --vllm_host HOST --vllm_port PORT`
  calls the server at `http://HOST:PORT/v1`. The defaults are `127.0.0.1` and
  `8777`. `HOST` is a name or an IP address, without a scheme or a path.
- **The port.** `PORT` is the port under which the evaluation machine reaches
  the server. A rented machine often maps the server's port to another
  number; use the number that the provider shows for the server's port.
- **The key.** A server that listens on the network answers anyone who
  reaches its port. Start it with vLLM's `--api-key KEY` and set
  `LOCAL_VLLM_API_KEY=KEY` in `.env` on the evaluation machine.
- **No encryption.** The requests travel over plain HTTP, so the key and the
  task text can be read on the way. Use a private network between the two
  machines when that matters.
- **A new address.** A rented machine gets a new address each time, and
  often a new port number when it is restarted. Run the same evaluation
  command with the new `--vllm_host` and `--vllm_port`: the finished cases are
  kept.

### Only SSH reaches the GPU machine

A machine that exposes no port for the server is reached by forwarding the
server's port over SSH. Start the server with `--host 127.0.0.1`, the command
that `multiverse vllm_commands` prints without `--vllm_host`, and run this on
the evaluation machine, with the account and the port of the GPU machine's SSH
line in place of `USER` and `SSH_PORT`:

```bash
export GPU_HOST=127.0.0.1  # replace with the public IP address of the GPU machine
ssh -N -o ServerAliveInterval=15 -L 8777:127.0.0.1:8777 \
  -p SSH_PORT USER@${GPU_HOST}
```

Port 8777 of the evaluation machine is then the server, so the evaluation is
started without `--vllm_host` and `--vllm_port`. No key is needed, because the
server listens only on its own machine, and the requests travel inside the SSH
connection.

The forward has to stay up for the whole evaluation. If it ends, the
evaluation stops as described under [If the server stops](#if-the-server-stops).
For an unattended run, a loop starts it again:

```bash
while true; do
  ssh -N -o ServerAliveInterval=15 -o ExitOnForwardFailure=yes \
    -L 8777:127.0.0.1:8777 -p SSH_PORT USER@${GPU_HOST}
  sleep 3
done
```

## 5. Evaluate

Run one task first, then everything:

```bash
uv run multiverse eval --eval_name inkling-2-mini-debug --agent_model inkling_2_mini \
  --settings ST --limit 1
uv run multiverse eval --eval_name inkling-2-mini --agent_model inkling_2_mini \
  --max_retries 5
```

The second command evaluates the four task settings one after another and
saves them as `inkling-2-mini/ST`, `inkling-2-mini/IF`, `inkling-2-mini/MT` and
`inkling-2-mini/MTIF`. With `--max_retries`, a setting that ends with cases
that are not scored is run again by the command, up to that many times.

`--max_concurrency` sets how many tasks run in parallel (default 4). More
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
limit is tried up to ten times in all, and then the case is skipped as an
infrastructure failure, not scored. A model that generates slowly, or that
sometimes produces very long reasoning, can hit this on every attempt.

Compare the limit with your server: `max_output_tokens` divided by the tokens
per second one request gets is the time the longest allowed response needs.
Then either state a `capabilities.max_output_tokens` in the model file that
the server can generate within the limit, or raise the limit:

```bash
uv run multiverse eval --eval_name inkling-2-mini --agent_model inkling_2_mini \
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

The endpoint address and the keys are not recorded. Of the address, only its
SHA-256 hash is recorded (`api_base_sha256`). A
[leaderboard submission](../../docs/leaderboard-submission.md) shows these
settings with the entry, and it is refused when the context length the server
reports differs from the context window of the model file
(`deployment.max_model_len`, unless the file states
`capabilities.context_window`).

## Harnesses, user simulator and verifiers

A vLLM model can be the agent model of the bare harness and of Hermes,
OpenClaw, OpenCode and OpenHands, and it can be the user simulator or the
verifier alongside any of them. Under OpenCode the model file also has to
state `capabilities.max_output_tokens`, which has no default. Each harness
uses the selected model's own key variable; the generic OpenAI credentials are
not redirected. Hermes, OpenCode and OpenHands call the server's address
directly. OpenClaw's isolated gateway reaches it through a relay on its
trusted bridge, which accepts only a per-run token. The pinned Hermes rejects
context windows below 64,000 tokens.

## A small end-to-end check

To check a new model with one tiny task whose result can be verified without a
model-based grade:

```sh
PYTHONPATH="$PWD:$PWD/cli" uv run python tools/vllm/create_e2e_sample.py \
  --output_dir /tmp/vllm-e2e-samples
uv run multiverse eval --eval_name inkling-2-mini-e2e \
  --agent_model inkling_2_mini \
  --input /tmp/vllm-e2e-samples/vllm-e2e.parquet
uv run python tools/vllm/verify_e2e_result.py \
  output/results/inkling-2-mini-e2e
```

The first command writes the task, which asks the model to create one note.
The second evaluates it, in about a minute. The third reads the stored result
and prints its checks, among them that the run ended normally, that the one
note is in the database, and that the final answer contains the id of the
note. It exits with status 0 when all of them hold.

## Troubleshooting

- **The model never calls a tool, or tool calls arrive as text.** The server
  was started without `--enable-auto-tool-choice` and the model's
  `--tool-call-parser`. Use the command that `multiverse vllm_commands`
  prints.
- **`multiverse eval` stops at once and says that no vLLM server is
  listening.** Nothing answers at the address of the run. Check the server
  with `curl`, and `--vllm_host` and `--vllm_port` if the GPU is another
  machine.
- **Cases end with `context_window`.** The conversation outgrew the served
  window. If the GPU can hold a larger window, raise `deployment.max_model_len`
  in the model file and restart the server with the command that
  `uv run multiverse vllm_commands` prints. The context window of the model
  follows from that number. Only a file without a `deployment` section states
  it as `capabilities.context_window`.
- **Cases are skipped with a timeout.** See [Slow responses](#slow-responses).
- **`vllm` is installed in a virtual environment.** Put its `bin` directory
  first on `PATH` when starting the server; FlashInfer runs `ninja` by name.
- **RunPod.** Expose the server's port as a TCP port of the Pod, and use the
  Pod's public address and the external port number as `--vllm_host` and
  `--vllm_port`. The Pod's HTTPS proxy address ends a request after about 100
  seconds and cannot be used. A Pod that exposes only SSH is reached with a
  [forward over SSH](#only-ssh-reaches-the-gpu-machine): use the Pod's "SSH
  over exposed TCP" line (`ssh root@ADDRESS -p PORT`), because the
  `ssh.runpod.io` line does not forward ports.

## Operating an attested endpoint

Hosting a model for others behind a controller, with a pinned image and a
deployment report, is described in
[Secured vLLM deployment](secured-deployment.md). It is operator tooling and is
not needed to evaluate a model.
