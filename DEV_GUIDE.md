# Developer Guide

This guide covers development workflows for MultiVerse. For installation and
running evaluations, see [README.md](README.md).

---

## Table of contents

- [The two workflows](#the-two-workflows)
- [Architecture](#architecture)
- [API runtime](#api-runtime)
- [Development workflows](#development-workflows)
- [Testing](#testing)
- [Harness development & debugging](#harness-development--debugging)

---

## The two workflows

There are two workflows:

- **Production** (`multiverse eval`): full benchmark runs of one model,
  production results, and CI/CD pipelines.
- **Development** (`dev/run_dev.sh`): one sample at a time in a long-running Docker
  container with the source mounted from the host, so edits take effect without
  rebuilding the image. Use it to develop features, debug agent behavior
  interactively, try single samples with different configurations, and
  experiment with new model integrations.

---

## Architecture

### Source ownership

Production Python code lives under `multiverse/`, and the `multiverse` command
under `cli/`. Standalone scripts and the cleanup script are under `tools/`, the
development container and the scripts for manual harness debugging are under
`dev/`, and the image recipes are under `docker/`. The tasks are not part of
the repository: `multiverse eval` reads the released dataset from Hugging
Face, and `--input` names another dataset.

| Package | Owns |
| --- | --- |
| `multiverse.benchmark` | Run normalization, task scheduling, Docker worker orchestration |
| `multiverse.execution` | Evaluation-worker entrypoint, conversation policy, turns, active prompts |
| `multiverse.harnesses` | Per-harness backends, native traces, OpenClaw security runtime, shared lifecycle |
| `multiverse.tool_server` | Playground and benchmark API servers, dispatch, trust/control planes |
| `multiverse.results` | Result paths, staging/publication, accounting, CSV/summary/viewer |
| `multiverse.verification` | Verifiers, verifier prompts, log formatting, scoring records |
| `multiverse.credentials` | Frozen run credentials and role-scoped runtime views |
| `multiverse.model_registry` / `multiverse.providers` | Model resolution and provider clients |
| `multiverse.agents` | Bare harness agent and end-user harness agent |
| `multiverse.leaderboard` | Submission format, checks, and `multiverse submit` |
| `multiverse.schema` | Task columns and task JSON helpers |

The main ownership boundaries inside those packages are:

```text
multiverse/
├── benchmark/
│   ├── run_plan.py       # normalized immutable CLI plan
│   ├── tasks.py          # dataset loading and exact task identity
│   ├── scheduler.py      # selection, rerun, and force policy
│   ├── runner.py         # run-level orchestration
│   └── worker.py         # one scheduled task and its containers
├── execution/
│   ├── task_preparation.py  # pure dataset normalization
│   ├── task_runtime.py      # side-effecting task-runtime preparation
│   ├── engine.py            # one task's evaluation coordinator
│   ├── single_turn.py / multi_turn.py / replay.py
│   ├── finalization.py      # final assertion and DB-state capture
│   ├── record.py            # immutable execution record/history
│   └── worker.py            # evaluation-container entrypoint
├── harnesses/
│   ├── common/              # lifecycle, ports, protocol, reconciliation
│   └── {hermes,openclaw,opencode,openhands}/
├── tool_server/
│   ├── harness_server.py / playground_server.py
│   ├── dispatch.py / surface.py / filesystem.py
│   └── control.py / trust.py / infra.py
├── results/              # paths, state, publication, reports, viewer
└── verification/
    ├── evaluator.py / prompts.py
    ├── verdicts.py / scoring.py
    └── record.py / score_outputs.py
```

Prompt ownership follows the process that consumes the prompt:
`execution/prompts.py` contains only action-agent and simulated-user prompts;
`verification/prompts.py` contains only scoring prompts. The constants have
configuration-based names, and their adjacent comments state when they are
selected.

The supported direct module entrypoints are:

```bash
uv run python -m multiverse.benchmark.runner
uv run python -m multiverse.execution.worker
uv run python -m multiverse.benchmark.tasks
uv run python -m multiverse.results.csv_report
uv run python -m multiverse.results.summary
uv run python -m multiverse.results.viewer
uv run python -m multiverse.tool_server.playground_server
uv run python -m multiverse.tool_server.harness_server
```

Most users should use the corresponding `multiverse` commands instead of invoking
these modules directly.

### Docker image recipes

The Dockerfiles live under `docker/`, except the development image in `dev/`
and the task visualizer image in `visualizer/`.
All are built with the repository root as their Docker context:

| File | Runtime role |
|---|---|
| `eval.Dockerfile` | Per-sample benchmark worker and OpenHands runtime |
| `harness.Dockerfile` | Trusted simulated API/DB server and call logger |
| `dev/dev.Dockerfile` | Mount-based local development environment |
| `playground.Dockerfile` | Interactive API playground server |
| `hermes.Dockerfile` | Pinned Hermes agent and HTTP bridge |
| `openclaw-boundary.Dockerfile` | Trusted OpenClaw REST gate and network relays |
| `openclaw-sandbox.Dockerfile` | Credential-free, untrusted OpenClaw shell |
| `openclaw.Dockerfile` | Patched OpenClaw gateway, built from the pinned upstream revision |
| `opencode.Dockerfile` | Patched OpenCode binary, built from the pinned upstream revision |
| `vllm.Dockerfile` | Inference guard on a pinned vLLM base image (secured deployment) |
| `vllm-cpu-test.Dockerfile` | CPU-only image of the vLLM Docker gate |
| `visualizer/Dockerfile` | Task visualizer of `multiverse visualize` |

The two OpenClaw support images are deliberately separate. The sandbox runs
model-controlled commands; the boundary enforces which MultiVerse requests may
leave that sandbox. Combining them would put the policy enforcer in the same
container as the untrusted shell it constrains.

The Hermes recipe contains both strict build-time patches against its pinned
upstream revision and the startup modules listed in
`docker/patches/hermes/multiverse_hermes_patches.pth`. Treat changes to either as an image
contract change. At eval startup, MultiVerse resolves `HERMES_IMAGE` to an
immutable image ID and runs a functional tool-surface probe against that
exact ID before workers start. The probe is networkless, read-only, and
capability-free; the same immutable ID is then used for sample containers.

### Development Docker setup

The development workflow uses `dev/dev.Dockerfile`, which:

- Installs all dependencies using `uv`
- Extracts `api_runtime/<version>/content.tar`, the archive that the launcher
  builds from the selected API release folder
- Does not copy source code into the image; the source is mounted as volumes
  at runtime
- Keeps the container running (`tail -f /dev/null`) for interactive use

### Volume mounts

When you run `dev/run_dev.sh`, the following directories are mounted:

```
Host → Container
multiverse/ → /content/multiverse/
.env (without Vertex/GCP settings) → /content/.env (read-only)
models.json → /content/models.json (optional override; mounted only if present)
<selected sample JSON> → /content/tool_use_metadata.json
output/dev_results/ → /content/results/
```

Edits made on the host take effect inside the container immediately, without
rebuilding the Docker image.

---

## API runtime

Development and evaluation support debranded APIs `v1.0.0` and `v1.1.0`.
The releases are the folders `api_runtime/<version>/`, which hold the API
source as plain files; each has its own file list and manifest.
Select the release matching the dataset with `--api_version` or the shell's
`MULTIVERSE_API_VERSION` (default `v1.1.0`). Both data releases use the same
task columns, defined in `multiverse.schema.task_schema`.
Release selection is defined in `cli/multiverse_cli/release.py`; local source
serving copies the selected release into a verified cache, and image builds
take it from an archive built from the folder. See
[`api_runtime/README.md`](api_runtime/README.md) for the layout.

The [task data format guide](docs/task-data-format.md) covers dataset
references, the task columns, field names, and schema-aware extraction caches.
At task-input boundaries, use `multiverse.schema.task_schema.normalize_task`
to work on an independent copy. Full task JSON is evaluator metadata; pass
only the existing prepared projections to models and agent containers so
canaries stay excluded.

Set an explicit dataset before starting a development container:

```bash
export MULTIVERSE_API_VERSION=v1.1.0
export MULTIVERSE_DATASET=hf://datasets/google/MultiVerse@v1.1.0/data/ST
```

Choose a task and copy its `task_id` into a shell variable for the examples
below. The
[task explorer](https://multiverse-benchmark.com/deep-dive.html#explorer)
shows the tasks of the released dataset. For any dataset, this command prints
the task IDs:

```bash
uv run python -c 'import sys; from multiverse.benchmark import tasks; print("\n".join(tasks.dataset_task_ids(sys.argv[1])))' "$MULTIVERSE_DATASET"
task_id='replace-with-a-task-id-from-your-dataset'
```

The dataset must use the shipped debranded connector names. Every invocation
of `dev/run_dev.sh` builds the development image from the current checkout, using
Docker's normal layer cache. It launches the image produced by that build and
stops if the build fails. Source edits remain available through the mounted
checkout.

---

## Development workflows

Set `MULTIVERSE_DATASET` to the dataset reference for both modes.
The `dev/run_dev.sh` script supports two modes:

1. **Interactive mode** (default): the container stays running for iterative development
2. **Auto mode**: runs the evaluation automatically and exits

### Workflow 1: Auto mode (quick test)

Run a complete evaluation in one command.

```bash
# Syntax: dev/run_dev.sh <task_id> <model> <eval_name> auto
dev/run_dev.sh "$task_id" gemini_3_1_pro_high quick-test auto
```

The script starts the container, runs the evaluation, streams the output to
your terminal, stops the container, and exits with the evaluation's exit code.

Use auto mode for quick end-to-end tests, one-off evaluations, CI/CD
pipelines, and checking that a change works.

### Workflow 2: Interactive development

This is the recommended workflow for iterative development and debugging.

**Step 1: Start the dev container**

```bash
# Syntax: dev/run_dev.sh <task_id> <model> <eval_name>
dev/run_dev.sh "$task_id" gemini_3_1_pro_high quick-test
```

The container will start and remain running in the background.

**Step 2: Exec into the container**

Open a new terminal and execute:

```bash
docker exec -it quick-test /bin/bash
```

You're now inside the container at `/content`.

**Step 3: Run the evaluation**

```bash
uv run python -m multiverse.execution.worker \
  --action_model gemini_3_1_pro_high \
  --eval_name quick-test
```

**Step 4: Iterate on code**

1. Edit code on your host machine (e.g., `vim multiverse/execution/engine.py`)
2. Re-run the command inside the container
3. The changes take effect immediately; no rebuild is needed

**Step 5: Stop the container**

```bash
# Exit the container shell
exit

# Stop the container from your host
docker stop quick-test
```

---

## Testing

Run tests on the host; see [CONTRIBUTING.md](CONTRIBUTING.md#tests).

---

## Harness development & debugging

### How `uv run multiverse eval --harness` works (production)

In production,
`uv run multiverse eval --harness hermes|opencode|openhands|openclaw` manages
the full lifecycle. For each sample, the packaged benchmark runner delegates
Docker and workspace ownership to the shared harness lifecycle:

```
multiverse.benchmark.worker (per sample):
  1. Create a private per-run staging directory and declared cell record
  2. harnesses.common.lifecycle.start_harness_containers()
     → MultiVerse harness-server container (tool APIs + trusted call logging)
     → End-user harness container (Hermes, OpenCode, or OpenClaw), or an
       OpenHands workspace consumed by the evaluator process
  3. run_docker_for_sample()
     → Evaluation-worker container; EndUserHarnessAgent performs the scored turns
  4. harnesses.common.lifecycle.stop_harness_containers()
     → Logs are captured and every exact container/workspace/port is released
  5. Atomically publish that case only after worker and teardown succeed
  6. Reconcile exact scored/attempted outcomes and open the CSV gate only
     when the complete declared matrix is ordinarily scored
```

Port blocks are reserved across both worker threads and concurrent runner
processes. Hermes, OpenCode, and OpenHands use host-facing endpoints. OpenClaw
instead creates per-sample trusted and sandbox networks plus guarded published
ports; it does not put the model-controlled shell on the host network.

Worker, teardown, or publication failures keep their
case artifacts and bounded diagnostics but block the aggregate. They do not
silently disappear from the score denominator.

### Developer instruction placement

A sample's developer instructions (`environment_config.developer_instruction.
instruction_text`) go into the **system** prompt under every harness by
default. For the bare harness that is the composed action prompt; for
an end-user harness the complete benchmark system block is delivered through
the harness's own additive system-prompt channel. Benchmark instructions and
global context stay in that channel under both DI placements.

Placement is selectable under every harness with
`uv run multiverse eval --developer_instruction_placement {system|user}` (or
`MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT`), so either arm of an A/B can be held
fixed on both sides of the comparison:

- `system` (default): DI follows global context in the system prompt.
- `user`: DI precedes the task query (including any additional task data) in
  the first user message. Follow-up user messages are unchanged.

| Configuration | System message | First user message |
|---|---|---|
| Bare harness + system DI | Benchmark instructions → global context → DI | Task query |
| Bare harness + user DI | Benchmark instructions → global context | DI → task query |
| End-user harness + system DI | Native prefix → benchmark instructions → global context → DI → native remainder | Task query |
| End-user harness + user DI | Native prefix → benchmark instructions → global context → native remainder | DI → task query |

The benchmark-controlled block order is identical in all four cases. We use
the provided native extension points without reordering the harness's own
text. "Native remainder" means any native sections that follow that extension
point; it is empty for the configured OpenCode route. OpenHands, Hermes, and
OpenClaw retain the following sections described below. Consequently, the
benchmark block is not guaranteed to be the last text in the system message.
No append-last plugin or custom prompt-rendering adapter is used.

An unrecognised value raises rather than defaulting. The runner resolves the
setting once and forwards it into every container (worker and evaluator). The
native system channel is used under both placements. With `user` placement the
default eval name gains a `-diuser` suffix.

| Harness | Prompt-customization feature | Composed in | Native placement |
|---|---|---|---|
| Hermes | `agent.environment_hint` in profile `config.yaml` | worker | After identity/tool guidance; profile guidance and runtime information follow, with other native context depending on configuration (anchor: `Conversation started:`) |
| OpenCode | project `AGENTS.md` in the workspace | worker | auto-discovered and appended after OpenCode's prompt and `<env>` block (anchor: `You are opencode`) |
| OpenClaw | `system`-role message on `/v1/chat/completions` → gateway `extraSystemPrompt` | evaluator | Under `## Group Chat Context`, after the cache boundary; `## Runtime` follows in our configuration (anchor: `running inside OpenClaw`) |
| OpenHands | `AgentContext(system_message_suffix=...)` | evaluator | In the dynamic tier, before the native date section and any registered-secret guidance; `static_system_message` untouched (anchor: `<ROLE>`) |

Deliberately unused because they *replace* rather than append: OpenHands
`system_prompt_filename` / `system_prompt_kwargs`, an OpenCode custom-agent
`prompt`, and OpenClaw workspace bootstrap files (silently budget-truncated).

Hermes keeps its SOUL identity.
The benchmark block uses its native environment-hint setting instead: SOUL
loading scans file content and truncates it at 20,000 characters, whereas the
trusted configuration setting preserves the full block. The container clears
`HERMES_ENVIRONMENT_HINT` so an environment override cannot shadow the setting.

Two guarantees, both fail-closed:

- **Not silently dropped:** before any model call the benchmark system block is
  verified (Hermes/OpenCode via the `MULTIVERSE_HARNESS_SYSTEM_PROMPT_DIGEST`
  sha256, OpenClaw via its outgoing payload, OpenHands via the agent's assembled
  system message); a mismatch or absent digest refuses to run.
- **Preserves native prompt assembly:** each backend uses its native extension
  point, and guards check the full suffix plus the retained native anchors.

System-suffix delivery is checked in both placements, even for samples with no DI.

Every result records
`developer_instruction_placement`, and results under an end-user harness also
carry a `developer_instruction_injection` record (channel, placement, needle
present, sha256, verified_by), so placement is auditable without a rerun.

OpenClaw's `extraSystemPrompt` is run-scoped, not session-persisted, so the
block is re-sent on every turn.

### Hermes trusted terminal evidence

The pinned Hermes runtime reports each turn's outcome (model response, provider,
model, or harness failure) through a nonce-bound sideband record; missing or
mismatched records stay unresolved. Don't classify errors from response text;
extend the nonce-bound sideband when adding a terminal path.

### Manual debug workflow

For developing and debugging harness integrations, use the manual three-terminal workflow instead. This gives full control over each container's lifecycle: you can inspect call logs, test individual tool calls, and iterate without waiting for the full eval pipeline.

Complete the [setup](README.md#setup-and-installation-of-dependencies) first and
run each terminal from the repository root.
Choose a task in the
[task explorer](https://multiverse-benchmark.com/deep-dive.html#explorer), or
print the task IDs of your dataset as under [API runtime](#api-runtime), and
use its `task_id` below. For scored runs and harness configuration, see the
[harness guide](docs/harnesses.md).

### Terminal 1: Start the harness server

```bash
uv run multiverse harness_serve 'replace-with-a-task-id-from-your-dataset' \
  --api_version v1.1.0 \
  --input "$MULTIVERSE_DATASET" --port 7018 --mcp_port 7019
```

Wait for `HARNESS API SERVER READY`. The server loads the sample's tools and DB state.

### Terminal 2: Start the end-user harness

**OpenCode:**
```bash
dev/run_opencode.sh google/gemini-3.1-pro-preview
```

**OpenClaw (unscored manual debug):**
```bash
dev/run_openclaw.sh google/gemini-2.5-flash
```

This standalone path intentionally uses host networking and is useful for
interactive debugging only. It does not reproduce the scored run's per-sample
network, credential, lease, cleanup, trace, and terminal-sealing boundary.
Use `uv run multiverse eval --harness openclaw` for benchmark results.

The wrapper runs `dev/openclaw_gateway.py`. For additional options,
run `uv run python -m dev.openclaw_gateway --help` from the repository root.
Gateway tokens are not printed; supply `--token` when you need a known token
for a manual client.

**OpenHands:**
```bash
dev/run_openhands.sh "List my contacts" gemini/gemini-2.5-flash
```

### Terminal 3: Test manually

The examples below use Contacts and Gridwell Mail. Choose a task that declares
those connectors, or substitute tools from your task's schema.

```bash
# Test tool calls via REST
curl -s http://localhost:7018/contacts/list_contacts -X POST -H "Content-Type: application/json" -d '{}'

# Test MCP
uv run python -m dev.mcp_debug http://localhost:7019/sse

# Send prompt to OpenCode
docker exec opencode-harness opencode run --attach http://localhost:4096 "List my contacts"

# Multi-turn (continues session)
docker exec opencode-harness opencode run --attach http://localhost:4096 --continue "Send an email to the first contact"

# Check tool call log
curl -s http://localhost:7018/_control/call_log | python3 -m json.tool

# Clear log between turns
curl -s -X DELETE http://localhost:7018/_control/call_log

# View DB state
curl -s http://localhost:7018/contacts/_db_state | python3 -m json.tool

# Discover available APIs (not logged)
curl -s http://localhost:7018/discover
curl -s http://localhost:7018/discover/gridwell_mail
```

### Cleanup

```bash
docker stop opencode-harness    # or openclaw-harness
# Ctrl+C in Terminal 1
```

**Important:** Always restart the end-user harness container before a new eval run. Session state persists and can give the agent unfair context from prior interactions.
