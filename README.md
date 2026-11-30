<p align="center">
  <img src="docs/assets/multiverse-banner.svg" alt="MultiVerse" width="100%">
</p>

<h3 align="center">MultiVerse: A Trustworthy Tool-Use Benchmark for Real-World Task Delegation under Harnesses</h3>

<p align="center">
  <b>Sohee Yang</b><sup>1,3,*,†</sup>,
  <b>Selcuk Gun</b><sup>2,*</sup>,
  <b>Nora Kassner</b><sup>1,*</sup>,
  <b>Rafael Mosquera-Gómez</b><sup>5,*</sup>,<br>
  Minsuk Chang<sup>1</sup>,
  Yennie Jun<sup>1</sup>,
  Yuan Shangguan<sup>1</sup>,
  Julie Liu<sup>1</sup>,
  Idan Heimlich Shtacher<sup>1</sup>,
  Michele Bevilacqua<sup>1</sup>,
  Yang Song<sup>1</sup>,
  Abhijit Rao<sup>1</sup>,
  Sun Jae Lee<sup>1</sup>,
  Eric Zhu<sup>1</sup>,
  Chenmei Li<sup>1</sup>,
  Palak Jain<sup>1</sup>,
  Abhirut Gupta<sup>1</sup>,
  Jifan Zhu<sup>1</sup>,
  Shashi Narayan<sup>1</sup>,
  Stephan Lee<sup>1</sup>,
  Prateek Kolhar<sup>1</sup>,
  Anirudha Rayasam<sup>2</sup>,
  Xiaowei Li<sup>2</sup>,
  Kurt Bollacker<sup>5</sup>,
  Peter Mattson<sup>5,2</sup>,<br>
  <b>Mor Geva</b><sup>4,*</sup>,
  <b>Max Bartolo</b><sup>1,*</sup>,
  <b>Sebastian Riedel</b><sup>1,*</sup>
</p>

<p align="center">
  <sup>1</sup><b>Google DeepMind</b> &nbsp;&nbsp; <sup>2</sup>Google &nbsp;&nbsp; <sup>3</sup>UCL &nbsp;&nbsp; <sup>4</sup>Tel Aviv University &nbsp;&nbsp; <sup>5</sup>MLCommons
</p>

<p align="center">
  <sup>*</sup>Core contributor &nbsp;&nbsp; <sup>†</sup>Project lead
</p>

<p align="center">
  🪐 <a href="https://multiverse-benchmark.com">Project page</a>
  &nbsp;·&nbsp;
  📄 <a href="https://arxiv.org/abs/2611.37957">Paper</a>
  &nbsp;·&nbsp;
  🗄️ <a href="https://huggingface.co/datasets/google/MultiVerse">Dataset</a>
  &nbsp;·&nbsp;
  🧭 <a href="https://multiverse-benchmark.com/deep-dive.html#explorer">Task explorer</a>
  &nbsp;·&nbsp;
  📊 <a href="https://multiverse-benchmark.com/deep-dive.html#leaderboard">Leaderboard</a>
  &nbsp;·&nbsp;
  📝 <a href="#citation">Citation</a>
</p>

MultiVerse is a trustworthy tool-use benchmark from Google DeepMind for
real-world task delegation under harnesses. It simulates 35 real-world
services, including Gmail, Slack, WhatsApp, Instagram, and Spotify, with >800
tools in a self-contained sandbox. There are four task settings: single-turn or
multi-turn (with a user simulator), with or without behavioral steering
instructions.

<p align="center">
  <img src="docs/assets/multiverse-overview.gif" alt="One MultiVerse task, step by step: the user query and instructions, the user simulator, the agent under evaluation in a failure case and a success case, the simulated services, and the verifiers." width="100%">
</p>

MultiVerse evaluates tool-using agents in simulated application environments.
Tasks combine user requests, developer instructions, and database state. Agents
interact with debranded APIs, and the evaluator checks their final state,
responses, and instruction following. The framework supports single-turn and
multi-turn tasks, the bare harness (a plain loop of model calls and tool
calls), and four end-user harnesses (OpenCode, OpenClaw, OpenHands, and
Hermes).

This checkout releases debranded **APIs v1.0.0 and v1.1.0**. Select the API
version matching your data release. The benchmark tasks are the Hugging Face
dataset [`google/MultiVerse`](https://huggingface.co/datasets/google/MultiVerse);
evaluation reads them from there.

- **Get started:** [Prerequisites](#prerequisites) · [Setup](#setup-and-installation-of-dependencies) · [Quickstart](#quickstart)
- **Evaluate:** [A model of your own](#evaluating-a-model-of-your-own) · [Full evaluation](#running-a-full-evaluation) · [Monitoring a run](#inspecting-the-results-in-real-time-while-an-evaluation-is-running) · [End-user harnesses](#evaluating-a-model-under-an-end-user-harness) · [Selecting tasks and models](#selecting-tasks-and-models) · [Resuming](#resuming-evaluations)
- **Results:** [Outputs and metrics](#outputs-and-metrics) · [Submitting to leaderboard](#submitting-to-leaderboard)
- **Reference:** [Browsing tasks and APIs](#browsing-tasks-and-apis) · [Task schema and API runtime](#task-schema-and-api-runtime) · [Repository layout](#repository-layout) · [Further documentation](#further-documentation) · [Citation](#citation) · [License](#license)

## Prerequisites

The commands below use Bash on Linux and run from the repository root.

- **Docker**, running and accessible without `sudo`. Check with
  `docker run --rm hello-world`. The evaluation image is about 4 GB, and a
  new one is built whenever the code of the checkout changes. Docker keeps the
  earlier ones: `docker image prune` and `docker builder prune` remove the
  images and the build cache that nothing uses any more.
- **Git**, to clone the repository.
- **[uv](https://docs.astral.sh/uv/)**, for Python dependencies. The checkout
  selects Python 3.12; uv can install it if needed.
- **A model to evaluate**: one that you serve yourself with
  [vLLM](https://docs.vllm.ai) on a GPU, or one of an API provider with its
  key.
- **A Gemini API key**, for the user simulator and the verifiers.

The benchmark tasks are downloaded from Hugging Face on first use.

Node.js is not required for evaluation, the result viewer, or the
[task visualizer](visualizer/README.md), which runs in Docker.

## Setup and installation of dependencies

### 1. Clone the repository

```bash
git clone https://github.com/google-deepmind/MultiVerse.git
cd MultiVerse
```

### 2. Install the CLI and dependencies

The first block installs `uv` only if it is not there yet, puts it on the
`PATH`, and restarts the shell. Other ways to install it are in
[uv's installation guide](https://docs.astral.sh/uv/getting-started/installation/).

```bash
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  source $HOME/.local/bin/env
  exec $SHELL
fi
```

```bash
uv run multiverse --help
```

The first call creates the environment of the checkout in `.venv` and installs
the CLI and its dependencies; later calls reuse it. Every `multiverse` command
below starts with `uv run`, so the environment of the checkout never has to be
activated, in this terminal or in another one. `uv run` installs the CLI
through the repository's development dependency group, which it enables by
default. Evaluation and the
[task visualizer](visualizer/README.md#quick-start) run the API simulation
inside Docker, so they do not require the `apis` extra on the host.

### 3. Configure credentials

You do not have to do this step by hand. When no Gemini key is set, the first
`multiverse eval` in a terminal asks for your API keys, one at a time, and
saves them in `.env`. To write the file yourself instead:

```bash
cp .env.example .env
```

Edit `.env` and set `GEMINI_API_KEY`. The default user simulator and verifiers
use Gemini, so every evaluation needs a Gemini key, whichever model it
evaluates. Gemini uses Google AI Studio; Vertex provider settings are not
supported.

The quickstart uses the same `GEMINI_API_KEY` for the model under evaluation.
For other API providers, set `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or
`OPENROUTER_API_KEY` as appropriate. A model that you serve yourself needs
no key of its own.

## Quickstart

The quickest way to see a whole evaluation, and the files it writes, is one
task with a model of an API provider. It needs no GPU and no configuration.

```bash
uv run multiverse eval \
  --eval_name debug-run \
  --agent_model google/gemini-4-neon \
  --settings ST \
  --limit 1
```

`--agent_model` names the model to evaluate as `provider/model`, here
Google's `gemini-4-neon`. Any model of a supported provider can be named this
way. Nothing has to be configured: the model runs with the default settings,
which are reasoning at high effort, temperature 1.0, and the longest output
that the model allows. Before the image is built, the command sends the
provider one check request with these settings and stops with the provider's
answer if it does not accept the reasoning setting. See
[selecting tasks and models](#selecting-tasks-and-models).

`--settings ST` selects the single-turn tasks and `--limit 1` the first of
them. The run goes through every part of an evaluation once: the Docker image,
the dataset download, the calls to the model, and the verifiers. The CLI builds
the required Docker image automatically, using Docker's normal layer cache.
Model calls use your configured provider accounts. The result is saved as
`debug-run/ST`. While the run is going, its result viewer is at the address the
command shows; afterwards `uv run multiverse view debug-run` opens the results.
That address opens on the evaluation machine only. When you run the evaluation
on a remote machine, add `--viewer_host 0.0.0.0` to this command and to the
ones below, and the viewer opens from your own computer.
See [inspecting the
results](#inspecting-the-results-in-real-time-while-an-evaluation-is-running).
[Outputs and metrics](#outputs-and-metrics) describes the files of a result.

## Evaluating a model of your own

A model that you serve yourself with [vLLM](https://docs.vllm.ai) needs one
small file. The example is
[`thinkingmachines/Inkling-2-Mini`](https://huggingface.co/thinkingmachines/Inkling-2-Mini),
the model of the Inkling 2 Mini entry on the leaderboard, which runs on one
80 GB GPU. A model of an API provider needs none of this: name it as in the
quickstart.

**Write the model's file:**

```bash
cat > multiverse/model_registry/configs/inkling-2-mini.json <<'JSON'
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
JSON
```

| Field | What to write for your model |
|---|---|
| `alias` | The name you pass to `--agent_model`. |
| `name` | The name the server serves the model under. |
| `deployment.repository` | The repository name on Hugging Face. |
| `deployment.max_model_len` | The context length in tokens. |
| `deployment.tool_call_parser` | The model's tool-call parser in vLLM. |
| `deployment.reasoning_parser` | The model's reasoning parser in vLLM. Leave it out for a model that does not reason. |

The model card states the context length and the parsers. Inkling 2 Mini
accepts up to 1,048,576 tokens; 262,144 is the length that leaves room on an
80 GB GPU for four tasks at once.

**Start the server** on the GPU machine with the command that
`uv run multiverse vllm_commands inkling_2_mini` prints for the file, and leave
it running:

```bash
# Inkling 2 Mini needs vLLM 0.35.0 or newer. Until that version is released,
# install the nightly build.
uv venv --python 3.12 vllm-env
source vllm-env/bin/activate
uv pip install -U vllm --torch-backend=auto \
  --extra-index-url https://wheels.vllm.ai/nightly

vllm serve thinkingmachines/Inkling-2-Mini \
  --host 127.0.0.1 \
  --port 8777 \
  --served-model-name inkling-2-mini \
  --max-model-len 262144 \
  --enable-auto-tool-choice \
  --tool-call-parser inkling \
  --reasoning-parser inkling
```

vLLM sets the server's random seed to `0` by default, and the evaluation sends
no seed of its own, so a server started with the same command samples with the
same seed every time. To get different results from a repeated run, keep using
the same server or start the server with another seed, for example `--seed 1`.

**Evaluate one task:**

```bash
uv run multiverse eval \
  --eval_name inkling-2-mini-debug \
  --agent_model inkling_2_mini \
  --settings ST \
  --limit 1
```

`inkling_2_mini` is the `alias` of the file. The file's provider is `vllm`, so
the evaluation calls your server and asks it for the model by the file's
`name`. It looks for the server at `127.0.0.1:8777`; `--vllm_host` and
`--vllm_port` name another address.

### The server on another machine

The server and the evaluation are separate commands, so they run on one
machine or on two: the **GPU machine** runs `vllm serve`, and the **evaluation
machine** runs `multiverse eval` and needs Docker. When they are two, start
the server so that it listens on the network, and give the evaluation its
address:

```bash
# On the GPU machine: the command above, with --host 0.0.0.0
vllm serve thinkingmachines/Inkling-2-Mini \
  --host 0.0.0.0 \
  --port 8777 \
  --served-model-name inkling-2-mini \
  --max-model-len 262144 \
  --enable-auto-tool-choice \
  --tool-call-parser inkling \
  --reasoning-parser inkling

# On the evaluation machine
export GPU_HOST=127.0.0.1  # replace with the public IP address if necessary
uv run multiverse eval \
  --eval_name inkling-2-mini-debug \
  --agent_model inkling_2_mini \
  --vllm_host ${GPU_HOST} \
  --vllm_port 8777 \
  --settings ST \
  --limit 1
```

`GPU_HOST` is the name or the IP address of the GPU machine; set it in the
`export` line. `--vllm_port` is the port under which the evaluation machine
reaches the server. A rented machine may map the server's port to another
number; `--vllm_port` is then that number.
`uv run multiverse vllm_commands inkling_2_mini --vllm_host ${GPU_HOST}`
prints both commands for the model's file.

The requests travel over plain HTTP, and a server that listens on the network
answers anyone who reaches its port. Start it with `--api-key KEY` and set
`LOCAL_VLLM_API_KEY=KEY` in `.env` on the evaluation machine. The key keeps
others from using the server; it does not encrypt the requests.

Rented GPUs that are containers themselves, such as RunPod Pods, cannot run
Docker. They can serve the model, and the evaluation then runs on another
machine.

**If the GPU machine can only be reached over SSH**, because it exposes no
port for the server, forward the server's port instead. Start the server as
in the walkthrough, with `--host 127.0.0.1`, and run this on the evaluation
machine in a terminal of its own, with the account and the port of the GPU
machine's SSH line in place of `USER` and `SSH_PORT`:

```bash
export GPU_HOST=127.0.0.1  # replace with the public IP address of the GPU machine
ssh -N -o ServerAliveInterval=15 -L 8777:127.0.0.1:8777 \
  -p SSH_PORT USER@${GPU_HOST}
```

While it runs, port 8777 of the evaluation machine is the server, so the
evaluation is started without `--vllm_host` and `--vllm_port`, and
`curl -s http://127.0.0.1:8777/v1/models` answers with the model's name. The
requests travel inside the SSH connection. If the connection ends, the
evaluation stops as it does when the server stops: start the forward again
and run the same evaluation command.

### Before a long run

Check these:

| | |
|---|---|
| Tool calling | Every task is solved through tool calls, so the server must be started with the model's tool-call parser. The printed command includes it. |
| Context length | The first request of a task carries the declarations of all its tools: 87,000 to 95,000 tokens at the median in one run, and the largest request of a task was above 131,072 tokens in about half of the cases. A model served with a much smaller window cannot complete most tasks. |
| Time | In the same run, on one H100, a task setting of 100 tasks took two to three hours. |
| Request limit | One request may take 240 seconds. A model that generates slowly may need `--model_call_timeout_seconds`. |
| Tasks at once | Four tasks run at once, and they share the server's cache. vLLM prints the size of the cache when it starts ("GPU KV cache size"); `--max_concurrency` sets another number of tasks. |
| Verifiers | The user simulator and the verifiers use Gemini by default, so `GEMINI_API_KEY` is needed as well. |

If the server stops during a run, the evaluation ends with a message and exit
status 74 and does not work through the remaining tasks. Restart the server
and run the same command again: finished cases are kept.

The [vLLM guide](tools/vllm/README.md) covers each step, running the server
and the evaluation on two machines, what to do when the server stops, and what
a run records about the server.

## Running a full evaluation

A full evaluation covers the four task settings. Data release `v1.1.0` has 100
tasks in each setting.

```bash
uv run multiverse eval \
  --eval_name inkling-2-mini \
  --agent_model inkling_2_mini \
  --max_retries 5
```

`--agent_model` names the model as in the two debug runs: `inkling_2_mini` is
the model file written under
[evaluating a model of your own](#evaluating-a-model-of-your-own), and a model
of an API provider is named as `provider/model`, for example
`openai/gpt-6.1-terra`. Both are described
under [selecting tasks and models](#selecting-tasks-and-models). `--eval_name`
is a name that you choose for the results. An evaluation holds the results of
one model, so each model gets a name of its own.

Without `--settings`, the command evaluates the four settings one after
another and builds the Docker image once. Each setting is a run of its own,
saved as `<eval_name>/<SETTING>`: here `inkling-2-mini/ST`, `inkling-2-mini/IF`,
`inkling-2-mini/MT`, and `inkling-2-mini/MTIF`.

`--max_retries` spares you from running the command again by hand. An
evaluation of several hours can end with cases that were skipped for an
infrastructure failure, such as a provider's rate limit, and a skipped case is
not scored. With the option, a setting that ends with cases that are not
scored is run again, up to that many times, and the retries end as soon as
every case is scored. Cases that are still not scored after the last retry,
for example because an API quota is used up, stay as they are.

Run the same command again to [resume](#resuming-evaluations) an evaluation
that was interrupted, or to evaluate the cases that are left; with
`--settings`, it does so for the settings you name. A setting that ends with an
error does not stop the settings after it. These four evaluations are the ones
that `multiverse submit` takes for a [submission to the validation set
leaderboard](#submitting-to-leaderboard).

`--verifier_votes` sets how many times each applicable LLM verifier judges a
task: `1` is the default. Use `3` to follow the setup used in the paper's
experiments. On the validation set of `v1.1.0`, the estimated cost of the
verifiers and the user simulator together is about $50 with one vote and about
$110 with three.

`--output` sets the folder that the results, logs, and materialized tasks are
written to, for example on a larger disk: `--output /data/multiverse`. The
default is `output/` in the repository. Give the same `--output` to
`multiverse view` and `multiverse submit`, which read the evaluations from it;
`multiverse submit` also writes the submission files to it.

### Evaluation settings

`multiverse eval` passes its settings to the Docker containers in a temporary
file that it writes and deletes itself; nothing needs to be set up.

### Getting notified on Slack

A full evaluation takes hours. To be notified on Slack when it starts and
when it ends, run this once before you start it:

```bash
uv run multiverse slack
```

The command shows how to create a
[Slack incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/),
asks for its URL, sends a test message to your channel, and saves the URL in
`.env` as `SLACK_WEBHOOK_URL`. From then on, every `multiverse eval` posts a
message when it starts, which shows that the connection works:

```text
🎬 MultiVerse evaluation inkling-2-mini: started
inkling_2_mini, bare harness, ST IF MT MTIF
📊 Results, while it runs: http://127.0.0.1:5000
(opens on the evaluation machine only; add --viewer_host 0.0.0.0 for other machines)
```

and one when it ends, which says how it ended and, for each setting, how many
cases are scored and how many passed. The link is the result viewer of the
evaluation. When the evaluation is started with `--viewer_host 0.0.0.0`, the
link has the address of the evaluation machine and opens from other machines.

In Slack, the two messages of a short evaluation look like this:

<p align="center">
  <img src="docs/assets/slack-messages.png" alt="Two Slack messages from a short evaluation. The first says that the evaluation started, names the model and the bare harness, and links the result viewer. The second says that the evaluation finished with every case scored, took 1 minute, and that 1 of 1 scored cases passed." width="100%">
</p>

## Inspecting the results in real time while an evaluation is running

`multiverse eval` starts the result viewer of its evaluation and shows the
address, `http://127.0.0.1:5000`. If that port is taken, the viewer uses the
next free one, and the address says which. Open the address in a browser. The
refresh button beside the name of the page loads the results again, with the
cases that have finished since, and keeps your filters and the open case. The
viewer stops when the command ends.

The address is reachable from the evaluation machine only. To open the page
from another machine, or to ask for another port:

```bash
uv run multiverse eval \
  --eval_name inkling-2-mini \
  --agent_model inkling_2_mini \
  --viewer_host 0.0.0.0 \
  --viewer_port 8600
```

The viewer has no login: with `--viewer_host 0.0.0.0`, everyone who reaches the
port can read the results.

The viewer shows the results as they arrive and writes nothing into the
folder of a run that still has cases to score. Each case's result file is
written when the case finishes. A case that a run has not finished is shown as
"Not finished", in neutral colors, and is counted neither as a result nor as
an error. The card of each run at the top of the page gives the number of such
cases. While a run is going, the line of counts above the samples ends with
"Progress": the start of the evaluation, the share of its cases done, the time
it needs to finish all its settings, and when it would end, estimated from the
time per case so far and again at each load of the page. A run that has not
started is shown as an empty card, "Not started", and is loaded once its
folder has results.

After the evaluation, or for another evaluation, start the viewer yourself:

```bash
uv run multiverse view inkling-2-mini
```

The page shows the trajectories, scores, and errors of the four task settings
together. Results are saved under `output/results/<eval_name>/<SETTING>/`, or
under the folder of [`--output`](#running-a-full-evaluation).
`multiverse view` listens on `127.0.0.1:5000`; pass `--host 0.0.0.0` to reach
it from another machine and `--port` for another port. One task setting is
opened by its name with the setting, for example
`uv run multiverse view inkling-2-mini/ST`. The evaluation of the quickstart is
opened with `uv run multiverse view debug-run`, which shows the settings it did
not run as "Not started".

See [outputs and metrics](#outputs-and-metrics) for the files and how to interpret
incomplete runs, and the [result viewer guide](results-viewer/README.md) for
comparing runs and frontend development.

## Evaluating a model under an end-user harness

`--harness` names the harness that runs the model. The default is `bare`, the
bare harness: a plain loop of model calls and tool calls. The other values are
the end-user harnesses: `opencode`, `openclaw`, `openhands`, and `hermes`.

```bash
uv run multiverse eval \
  --eval_name debug-run-openhands \
  --agent_model openai/gpt-6.1-terra \
  --harness openhands \
  --settings ST \
  --limit 1
```

The settings of a model have one source, whichever harness runs it: the
model's configuration if it has one, and otherwise the default settings in
[`multiverse/model_registry/configs/_default.json`](multiverse/model_registry/configs/_default.json).
The bare harness and the four end-user harness integrations read the same
record, and the check request before the image build is sent for a model under
an end-user harness as well. Each end-user harness then sends the settings
through its own client, and keeps its own budgets for one call and for the
context.

OpenCode needs two values that have no default. It takes the context window
and the output limit of a model from its model catalog, which a run builds
from the model configurations. With `--harness opencode`, a model without a
configuration therefore stops the command before the image is built, with a
message that names the two fields to state.

The [end-user harness guide](docs/harnesses.md) shows the command for each
end-user harness and describes their Docker images;
`uv run multiverse eval --help` lists the options that apply to Hermes only.

### Tested models and new models

The integration of an end-user harness with a model breaks easily. Every
end-user harness has its own client code for each provider, and a newly
released model often comes with request fields or response formats that a
harness does not handle yet. The integrations here are made to accept as many
models as possible, but you might need some debugging when you run a new model
under an end-user harness. They have been run with the models below, each under all
four end-user harnesses, and each of these models has a shipped configuration:

- OpenAI: GPT 5.4, GPT 5.6 Sol, GPT 6 Astra, GPT 6.1 Sol
- Anthropic: Claude Opus 4.6, Claude Sonnet 5, Claude Fable 5, Claude Sonnet
  5.5, Claude Opus 5.5, Claude Fable 5.1
- Google: Gemini 3 Flash, Gemini 3.1 Pro, Gemini 3.5 Flash, Gemini 3.8 Flash,
  Gemini 4 Argon
- OpenRouter: Kimi K3, GLM 5.2, GLM 5.3, DeepSeek V4 Flash, DeepSeek V4.1
  Flash, GPT-OSS 120B, Nemotron 3 Super, Qwen3.6 35B

## Selecting tasks and models

The tasks are read from the Hugging Face dataset
[`google/MultiVerse`](https://huggingface.co/datasets/google/MultiVerse),
which has one directory for each task setting (`ST`, `IF`, `MT`, `MTIF`). The
files are downloaded once into the Hugging Face cache; if the dataset
repository is private or gated, set `HF_TOKEN` to an access token that can
read it. `--data_version` selects the data release and `--api_version` the API
release, each on its own. Both default to `v1.1.0`. For data release
`v1.0.0`, pass `--data_version v1.0.0 --api_version v1.0.0`.

To evaluate a local copy of the dataset, or tasks of your own, pass `--input`
with a dataset reference in place of `--settings`: a Parquet task file, a
directory such as `MultiVerse-v1.1.0/data/ST`, or a Hugging Face reference.
Such an evaluation is one run, saved under `--eval_name` as given. See the
[task data format](docs/task-data-format.md) for the reference forms. The
tasks must use the shipped schema and debranded connector names.

`--settings` takes one task setting or several separated by spaces, such as
`--settings ST MT`, and an evaluation runs every task of each. To run a subset
of one setting, pass that setting and `--samples` with one `task_id` or a
comma-separated list of them.

Use the [task explorer](https://multiverse-benchmark.com/deep-dive.html#explorer)
to find `task_id` values.
The results name a task with its position in the dataset first,
`NNNNN_<task_id>`; `--samples` takes either form. `--limit N` limits the
selected tasks of each setting.

```bash
uv run multiverse eval --settings MT \
  --eval_name multi-turn --limit 5 \
  --agent_model openai/gpt-6.1-terra
```

`--agent_model` takes the one model that the evaluation is of. A model is
named in one of two ways:

- **A `provider/model` reference**, such as `openai/gpt-6.1-terra`: any model
  that the provider serves, sent to it under the name after the slash. The
  providers are `openai`, `anthropic`, `google` (also written `gemini`), and
  `openrouter`. This is all that a model needs. It runs with the default
  settings: reasoning on at high effort, temperature 1.0, no limit below the
  model's own on input and output, and its reasoning carried over between the
  calls of a task. The default settings are stated in one file,
  [`multiverse/model_registry/configs/_default.json`](multiverse/model_registry/configs/_default.json),
  and every harness reads them from it, the bare harness and the end-user
  harnesses.
- **The alias of a model file**, such as `gemini_3_1_pro_high`. A model needs
  a file in
  [`multiverse/model_registry/configs/`](multiverse/model_registry/configs/)
  in three cases only: you serve it yourself (without a file,
  `--agent_model vllm/<served-name>` runs it with generic settings and no
  reasoning), its provider does not accept the default settings, or it runs
  under OpenCode. The file states what the defaults cannot know and nothing
  else. The repository ships the files of the models that the end-user harness
  integrations have been run with, and a `provider/model` reference to one of
  them uses its file. The
  [configurations folder](multiverse/model_registry/configs/README.md) shows
  the file for each case.

For a model without a configuration, `multiverse eval` sends its provider one
check request with the default settings before the image is built. If the
provider does not accept the reasoning setting, the command stops and prints
the provider's answer and the example configuration to start from; a model
name that the provider does not serve and a key that it does not accept stop
the command in the same way. A provider that rejects only the temperature
does not stop it: the run then sends no temperature, and the provider's own
applies. `--no_model_check` skips the request. The request is sent for every
model without a configuration: the agent model, under the bare harness or an
end-user harness, the user simulator, and the verifier.

`--harness` names the harness that runs the model: `bare`, the default, or an
end-user harness (`opencode`, `openclaw`, `openhands`, or `hermes`). See
[evaluating a model under an end-user harness](#evaluating-a-model-under-an-end-user-harness)
for the settings that an end-user harness reads, and for the models that the
integrations have been run with.

`--user_simulator_model` selects the model that plays the user in multi-turn
tasks (default `gemini_3_5_flash`), and `--verifier_model` selects the model of
the evaluation verifiers (default `gemini_3_1_pro_high`). Each is set on its
own.

`--model_call_timeout_seconds` sets the limit on one request to a model
(default 240, at most 3600). A request that runs past it is retried, and then
the case is skipped as an infrastructure failure, not scored. A model that
generates slowly, such as a self-hosted one, may therefore need a longer limit
to finish its longest responses. The limit is recorded in the run metadata and
in every result file, and it does not decide whether a stored result is reused:
a run can be resumed under a longer limit, which retries its skipped cases and
keeps its scored ones.
See the [model-routing guide](docs/model-routing.md) for provider names and
transports, and the [configurations folder](multiverse/model_registry/configs/README.md)
for adding a model. For OpenCode, OpenClaw, OpenHands, and Hermes, use the
[end-user harness guide](docs/harnesses.md).

## Outputs and metrics

Evaluation artifacts are written under `output/`, or under the folder of
`--output`:

| Path | Contents |
| --- | --- |
| `output/logs/` | Runner, worker, harness, and container diagnostics |
| `output/samples/` | Materialized tasks used by the evaluation |
| `output/results/<eval_name>/<SETTING>/<sample_id>.<run_ts>.json` | A case's trajectory, scores, and token usage. Running the case again adds a file; the newest one counts |
| `output/results/<eval_name>/<SETTING>/outcome_report.<run_ts>.json` | Counts of scored, skipped, and unresolved cases for that invocation |
| `output/results/<eval_name>/<SETTING>/result_summary.csv` | One row per task with its scores, written once every case of the run is scored |

Each task setting is a run with these files in a folder of its own. An
evaluation with `--input` is one run, and its files are in
`output/results/<eval_name>/`.

Every file of a run, every field of a result file, and the shape of a
trajectory are described in the [result files guide](docs/result-files.md).
A result file states the version of its format in `schema_version`, and all
recorded times are in UTC.

The current checks are:

| Check | What it evaluates |
| --- | --- |
| Final assertion | Whether the task's executable final assertions pass |
| DB level | Whether the agent's database changes agree with the reference changes |
| Final response | Whether the final response agrees with the reference answer, when one is available |
| Instruction | Whether applicable instruction-following rubrics are satisfied |

An overall pass requires the final assertion, the DB-level check, and all
applicable optional checks to pass. A check that does not apply is excluded
from that check's denominator.

Security-invalid and infrastructure results are retained as skipped case
records, rather than counted as model failures. An unresolved case has not
reached a trusted terminal classification. A new `result_summary.csv` is written
only when every selected case has an ordinary scored outcome.
If a run cannot produce the aggregate summary, inspect its newest outcome
report, per-case results, and logs before resuming. `multiverse view` opens
such a run as well: it shows the result files that exist and writes no summary.
A case that the run has not finished, because the run is still going or was
interrupted, is shown as "Not finished" and is not counted as an error. Any
other case without a result file is listed as an error, with the category and
the reason that the outcome report gives.

### Token usage

For the bare harness, each model call in a case's trajectory (the `ai`
entries of `trajectory`) records the tokens its provider reported, in
`usage_metadata`. The case records their sum in `agent_token_usage`, together
with `number_of_model_calls_with_token_usage`, the number of calls behind the
sum. The calls of the user simulator and of the verifiers have sums of their own, with the
same fields: `user_simulator_token_usage` (zero calls in a single-turn task)
and `verifier_token_usage` (every vote of the scoring that wrote the
verdicts, recorded when the case is scored).

| Field | Meaning |
| --- | --- |
| `input_tokens` | Every prompt token, cached ones included |
| `uncached_input_tokens` | `input_tokens` minus the two cache counts |
| `cache_read_tokens` | Prompt tokens read from a cache |
| `cache_write_tokens` | Prompt tokens written to a cache |
| `output_tokens` | Every generated token, reasoning included |
| `reasoning_tokens` | The part of `output_tokens` spent on reasoning |
| `total_tokens` | The provider's total, otherwise input plus output |

The fields mean the same for every provider, so a cost is the uncached input,
cache, and output counts times the provider's prices. A value is `null` when
the provider did not report it and `0` when it reported zero: Anthropic does
not report reasoning tokens on their own, and a chat-completions server
reports the cache and reasoning counts only if it supports them.

Each of the three sums covers its own calls only, and they are not added
together. For the agent, a call that was retried after a failure is counted
once. For the user simulator and the verifiers, every call that returned a
reply is counted, also a reply that was rejected and asked again (blocked, cut
off, or late), since the provider charged for it; a call that failed without a
reply is not. Runs under
an end-user harness record `null` for `agent_token_usage`; the user simulator
and the verifiers record their tokens under every harness.

## Resuming evaluations

Run the same evaluation command again to resume. MultiVerse reuses fully scored
cases, retries missing, corrupt, and skipped results, and finishes scoring
inference records that have not yet been scored.

A case whose scoring failed, for example because the API quota of the verifier
was used up, keeps its finished conversation, and the next run only scores it.
A run that has no case left to run with the model does not connect to the vLLM
server, so the server of a self-hosted model can be stopped before that run.

With `--max_retries`, the command runs again by itself for the cases that are
not scored; see [running a full evaluation](#running-a-full-evaluation).

Reuse depends on the task's executable inputs, schema identity, agent and
harness, the non-secret settings of the agent model, the simulator model and
its settings, call budget, and harness execution settings. Changing these
reruns the affected inference.
Changes only to verifier configuration or scoring inputs can reuse inference
and rerun scoring. Changes to code, API release files, Docker images, or
provider endpoints do not by themselves force a rerun. Use `--force` when those
changes require new inference.

A change of `--verifier_votes` alone reuses the stored votes. From three votes
to one, the first vote becomes the verdict of each verifier, and no verifier
runs. From one vote to three, each verifier runs twice more, and the verdict is
the majority. Back to three after one, the three original votes are used again.
`--force_score` scores with new votes instead.

An evaluation holds the results of one model. With another `--agent_model`
under the same `--eval_name`, the command stops before it evaluates anything;
use another `--eval_name` for another model.

To replace inference and scores for selected cases, append `--force` to the
original command. **This deletes their prior result files.** If interrupted
during deletion, repeat the same `--force` command: a plain resume may reuse
results that were not yet deleted.

To rescore saved trajectories, append `--force_score` instead. MultiVerse copies
each selected case's newest scoreable result to a new timestamp, restores its
recorded final database state, runs the current task's final assertion, and
reruns the verifiers. The original result is preserved; agent inference and tool
execution are not repeated. Missing and skipped cases are ignored. Verifier
calls can incur model costs.

## Submitting to leaderboard

The [validation set leaderboard](https://multiverse-benchmark.com) lists
success rates on the 400 validation tasks of data release `v1.1.0`. A model is
added to it through an automatic pipeline: `multiverse submit` checks your
finished evaluations and opens a pull request on the leaderboard repository,
the repository checks the pull request, and the validation set leaderboard is
rebuilt once a maintainer merges it.

**Before you submit.** A maintainer reviews every submission by hand, so the
leaderboard takes at most one submission pull request per GitHub account, and
one per model and method, in any seven days; a pull request that comes sooner
is closed automatically. Anyone can submit a publicly available model, also one they did
not develop; a model that is not publicly available can only be submitted by
its developer. Submit from a GitHub account that is clearly connected to you or
your organization, not a throwaway one (the owner of the token
`multiverse submit --publish` uses). An account that abuses the submission
process can be permanently blocked from submitting. Submitted results rely on
the trust and good faith of each submitter: the evaluation is not run again,
so they are not guaranteed to be accurate. The
[submission guide](docs/leaderboard-submission.md#submission-rules) gives the
details.

**Your own agent.** A model with an agent of your own around it, such as your
own loop or prompting scheme, can be submitted too: name it with `--method`
(and a page about it with `--method_url`) in steps 2 and 3. The entry is then
shown as "<model> w/ <method>" under the harness it ran on, next to the model
without it.

**1. Evaluate the four task settings.** Run them with the default user
simulator, verifier, and limit on model calls, and change nothing that comes
from the benchmark: the tasks and their developer instructions, the tools and
simulated services, the user simulator and its prompt, the verifiers and their
prompts, and the scoring. Changes needed to run your model are fine, and
changes to the agent are declared as a method. This is
the [full evaluation](#running-a-full-evaluation), here for the model of
[evaluating a model of your own](#evaluating-a-model-of-your-own):

```bash
uv run multiverse eval \
  --eval_name inkling-2-mini \
  --agent_model inkling_2_mini \
  --max_retries 5
```

The command saves one evaluation for each setting: `inkling-2-mini/ST`,
`inkling-2-mini/IF`, `inkling-2-mini/MT`, and `inkling-2-mini/MTIF`. The
defaults of `--data_version` and `--api_version` are the release of the
validation set leaderboard, `v1.1.0`. The leaderboard accepts the default of
one verifier vote or three votes with `--verifier_votes 3` (see the
[submission guide](docs/leaderboard-submission.md#1-evaluate-the-validation-set)),
and the run details of the entry show which.

Every case has to be scored. A case skipped for an infrastructure failure is
not a model failure: `--max_retries` evaluates such cases again, and if some
are left, run the same command again to [resume](#resuming-evaluations) until
none is.

**2. Check and pack.** Hand the four evaluations to `multiverse submit`, by
the name they were saved under:

```bash
uv run multiverse submit inkling-2-mini \
  --model_name "Inkling 2 Mini" --model_developer "Thinking Machines Lab" \
  --model_access open \
  --model_url https://huggingface.co/thinkingmachines/Inkling-2-Mini \
  --submitter "Thinking Machines Lab"
```

The command reads the newest result of each of the 400 tasks and checks that
the evaluations are complete and were run under the settings of the entries
of the validation set leaderboard. It prints the success rates and writes two
files to
`output/submissions/<entry>/` (with `--output`, under that folder): a score
file with the verdict of every check
for each task, and a trajectory archive with the trajectory and the verifier
votes of each task. The score file also counts how often each task was
attempted. Nothing leaves your machine at this step.

**3. Publish.** Run the same command with `--publish`:

```bash
uv run multiverse submit inkling-2-mini \
  --model_name "Inkling 2 Mini" --model_developer "Thinking Machines Lab" \
  --model_access open \
  --model_url https://huggingface.co/thinkingmachines/Inkling-2-Mini \
  --submitter "Thinking Machines Lab" \
  --publish
```

This opens a pull request that adds the two files, the score file and the
trajectory archive, to the
[leaderboard repository](https://github.com/multiverse-benchmark/multiverse-benchmark.github.io/tree/main/submissions).
The pull request comes from a fork of the leaderboard repository under your
GitHub account; the command makes the fork if you have none. It needs a GitHub
account and a token that can fork a public repository and open a pull
request: a personal access token (classic) with the `public_repo` scope,
which gives write access to public repositories
([create one](https://github.com/settings/tokens/new?scopes=public_repo&description=MultiVerse%20leaderboard%20submission)).
When no token is set up, the command asks for it in the terminal and saves it
in `.env` as `GITHUB_TOKEN`, so it is asked for once. A token in
`GITHUB_TOKEN` or `GH_TOKEN`, or a [GitHub CLI](https://cli.github.com/)
logged in with `gh auth login`, is used without a question. No other account
is needed.

The description of the pull request ends with two boxes. Tick them on GitHub
to confirm that nothing that comes from the benchmark was changed (the tasks
and their user queries and developer instructions, the tools and simulated
services, the user simulator and its prompt, the verifiers and their prompts,
and the scoring) and that any change to the agent is declared as a method, and
that each task has one scored attempt (tasks run again only after an
infrastructure failure).

**What happens next.** The leaderboard repository checks the pull request
automatically and posts the result as a comment. The score file has to cover
the 400 validation tasks, state the settings of the validation set
leaderboard, and agree with the verifier votes in the trajectory archive. A
maintainer then merges the pull request once the boxes are ticked, and the
validation set leaderboard is
rebuilt with the new entry and its trajectories. The scores are the
submitter's own: the run is not repeated, and the public trajectory archive
lets anyone inspect it. An entry whose tasks were run again after a scored
result shows how many.

The [submission guide](docs/leaderboard-submission.md) describes the
conditions, the checks, what becomes public, and both files.

## Browsing tasks and APIs

The [task explorer](https://multiverse-benchmark.com/deep-dive.html#explorer)
on the project page lists the validation tasks of both data releases and needs
no installation. It filters the tasks by setting and service and searches
their text and task IDs. An opened task shows its query, user goals, and
developer instructions, the gold trajectory step by step, the rubrics and
assertion code, and the states of the services.

To explore the simulated APIs without a dataset:

```bash
uv run multiverse playground --api_version v1.1.0 --toolset notes_and_lists
```

The playground runs in Docker. Open `http://localhost:8000/playground`: choose a
toolset or filter the tools by name, read a tool's parameters, call it, and see
which entries of the service's database the call changed. The playground page
loads nothing from other hosts. `http://localhost:8000/docs` lists the HTTP
endpoints behind it; that page loads its script and style from
cdn.jsdelivr.net. Omit `--toolset` to load all toolsets, use a comma-separated
list to select several, or set `--port` to change the port.

To open a task with its simulated services running, start the task visualizer:

```bash
uv run multiverse visualize
```

The visualizer runs in Docker. Open `http://localhost:7500` when the command
reports that it is ready. It shows the validation tasks of data release
`v1.1.0` in all four task settings, each with its gold trajectory, the
states of the services before and after the task, and a playground with a
desktop GUI of the services. `--settings ST MT` selects task settings,
separated by spaces.
The [task visualizer guide](visualizer/README.md) describes the other options.
The animation shows one task carried out in the desktop GUI, with the
corresponding tool call under each step.

<p align="center">
  <img src="docs/assets/multiverse-gui-task.gif" alt="One MultiVerse task carried out in the desktop GUI of the simulated services. A strip under the desktop names the tool call that corresponds to each step, and a caption states that the agent acts through tool calls and does not use the GUI in the evaluation." width="100%">
</p>

## Task schema and API runtime

The release uses one task schema, described in
[`docs/task-schema.md`](docs/task-schema.md), and two debranded API snapshots,
under [`api_runtime/`](api_runtime/README.md):

| API release | Folder | Matching data release |
| --- | --- | --- |
| `v1.0.0` | [`api_runtime/v1.0.0/`](api_runtime/v1.0.0) | `hf://datasets/google/MultiVerse@v1.0.0` |
| `v1.1.0` | [`api_runtime/v1.1.0/`](api_runtime/v1.1.0) | `hf://datasets/google/MultiVerse@v1.1.0` |

Use the API release with the same version as the data release. We recommend
`v1.1.0` for new evaluations and extensions; `v1.0.0` is the release that the
paper describes. The project page describes
[how the releases differ](https://multiverse-benchmark.com/deep-dive.html#releases).

Each release folder holds the API source as plain files, with its own file
list and manifest. `--api_version` selects the
runtime for evaluation, playground, and harness serving. Docker images and
saved results record that version; resuming across API releases is rejected.

Task data follows the [task data format](docs/task-data-format.md). Every task
carries a `contamination_canary`, and every result record carries the canary
of its task: tasks and results should be excluded from training corpora. Every
Python file of an API release carries a different marker, the tool canary, in
a comment. It makes training on the tool code detectable. Preserve the canaries when redistributing data, results, or API
files; the [canary notice](CANARY.md) describes both. Evaluation keeps the
canaries of tasks and results out of agent, user simulator, and verifier
inputs.

Datasets must match the shipped schema and connector names. End-user harnesses
check the live tool schema against the approved debranded surface before
starting an agent. See the [known API limitations](docs/api-runtime-known-limitations.md)
for the two behaviors of API release `v1.0.0` that `v1.1.0` corrects.

## Repository layout

| Directory | Role |
| --- | --- |
| `multiverse/` | Evaluation, agents, harness integration, and task JSON helpers |
| `cli/` | The `multiverse` command |
| `api_runtime/` | Versioned API releases, their file lists and manifests, and the local cache |
| `docker/patches/<harness>/` | Patches and startup modules for end-user harnesses |
| [`results-viewer/`](results-viewer/README.md) | React source and served assets for `multiverse view` |
| [`visualizer/`](visualizer/README.md) | Task visualizer of `multiverse visualize`: gold trajectory, database states, and playground GUIs |
| `docs/` | Model routing and configuration, end-user harnesses, task data format and schema, result files, leaderboard submission, replay, and API limitations by release |

## Further documentation

- [Task data format](docs/task-data-format.md) and [task schema](docs/task-schema.md)
- [Result files](docs/result-files.md)
- [Submitting to the validation set leaderboard](docs/leaderboard-submission.md)
- [Model names and routing](docs/model-routing.md)
- [End-user harnesses](docs/harnesses.md)
- [When a model needs a file](multiverse/model_registry/configs/README.md), the [model configuration reference](docs/model-configuration.md), and [evaluating a model served with vLLM](tools/vllm/README.md)
- [Gold-trajectory replay](docs/gold_replay.md) and [offline gold and assertion replay](docs/offline_gold_replay.md)
- [Task visualizer](visualizer/README.md)
- [Developer guide](DEV_GUIDE.md) and [contribution guide](CONTRIBUTING.md)

## Citation

If you use MultiVerse in your work, please cite the paper:

```bibtex
@article{yang2026multiverse,
  title   = {{MultiVerse}: A Trustworthy Tool-Use Benchmark for Real-World Task Delegation under Harnesses},
  author  = {Sohee Yang and Selcuk Gun and Nora Kassner and Rafael Mosquera-G{\'o}mez and Minsuk Chang and Yennie Jun and Yuan Shangguan and Julie Liu and Idan {Heimlich Shtacher} and Michele Bevilacqua and Yang Song and Abhijit Rao and Sun Jae Lee and Eric Zhu and Chenmei Li and Palak Jain and Abhirut Gupta and Jifan Zhu and Shashi Narayan and Stephan Lee and Prateek Kolhar and Anirudha Rayasam and Xiaowei Li and Kurt Bollacker and Peter Mattson and Mor Geva and Max Bartolo and Sebastian Riedel},
  year    = {2026},
  journal = {arXiv preprint arXiv:2611.37957},
  url     = {https://arxiv.org/abs/2611.37957}
}
```

## License

Copyright 2026 Google LLC

This code is licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License. You may obtain
a copy of the License at https://www.apache.org/licenses/LICENSE-2.0.

Unless required by applicable law or agreed to in writing, software distributed
under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
CONDITIONS OF ANY KIND, either express or implied. See the License for the
specific language governing permissions and limitations under the License.

## Disclaimer

This is not an official Google product.
