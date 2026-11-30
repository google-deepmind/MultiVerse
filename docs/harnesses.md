# End-user harnesses

Complete the [setup guide](../README.md#setup-and-installation-of-dependencies)
first. Run the examples from the repository root. For harness internals and
manual server use, see the [developer
guide](../DEV_GUIDE.md#harness-development--debugging).

An end-user harness (OpenCode, OpenClaw, OpenHands, or Hermes) runs the model
in place of the bare harness, which is the default of `--harness`. MultiVerse
manages the containers of the harness for each sample automatically.

```bash
# The tasks of one setting; see docs/task-data-format.md for the reference forms.
export MULTIVERSE_DATASET=hf://datasets/google/MultiVerse@v1.1.0/data/ST

# OpenCode harness (native MCP)
uv run multiverse eval --input "$MULTIVERSE_DATASET" --harness opencode \
  --agent_model google/gemini-3.1-pro-preview \
  --eval_name opencode-eval

# OpenClaw harness (skill-based)
uv run multiverse eval --input "$MULTIVERSE_DATASET" --harness openclaw \
  --agent_model google/gemini-3.1-pro-preview \
  --eval_name openclaw-eval

# OpenHands harness
uv run multiverse eval --input "$MULTIVERSE_DATASET" --harness openhands \
  --agent_model google/gemini-3.1-pro-preview \
  --eval_name openhands-eval

# Hermes harness
uv run multiverse eval --input "$MULTIVERSE_DATASET" --harness hermes \
  --agent_model google/gemini-3.1-pro-preview \
  --eval_name hermes-eval
```

With an end-user harness, MultiVerse manages three runtime roles per sample: a
trusted MultiVerse server (MCP + REST APIs), the agent of the harness, and the
evaluation worker. OpenClaw splits its agent role across an untrusted sandbox
and a trusted boundary. Containers and model sessions are fresh per sample and
are stopped after evaluation.

`--agent_model` names the model that the harness runs, as it does for the
bare harness. All standard options apply: `--samples`, `--limit`, `--force`,
etc.

An end-user harness reads the settings of the model from the same record as
the bare harness: the model's configuration if it has one, and otherwise the
default settings in
[`multiverse/model_registry/configs/_default.json`](../multiverse/model_registry/configs/_default.json)
(reasoning at effort high, temperature 1.0). A `provider/model` reference
without a configuration is therefore given the same settings under OpenClaw,
OpenHands, and Hermes as under the bare harness. OpenCode also needs the
context window and the output limit of the model, which have no default, so
`--harness opencode` requires a configuration that states
`capabilities.context_window` and `capabilities.max_output_tokens`. The README
lists the
[models that the integrations have been run with](../README.md#tested-models-and-new-models).

## Docker images

The shared evaluation and trusted-harness images are built automatically from
`docker/eval.Dockerfile` and `docker/harness.Dockerfile`.

Harness-specific patches live under `docker/patches/hermes/`,
`docker/patches/openclaw/`, `docker/patches/opencode/`, and
`docker/patches/openhands/`. Each Docker recipe records its patch application
order and checksums. The Hermes directory also contains the Python startup
package installed into its image.

- OpenHands runs from the evaluation image; it has no separate harness image
  to prepare.
- The repository-owned OpenCode and OpenClaw defaults are built automatically
  from their recipes under `docker/` and launched by immutable image ID.
  Explicit prebuilt-image environment overrides skip those local builds but
  are still resolved and checked before launch.
- Hermes is built automatically from `docker/hermes.Dockerfile`; set
  `HERMES_IMAGE` in `.env.eval` in the MultiVerse checkout (a value exported in
  the shell is ignored) to select a prebuilt tag. The image loads the startup modules
  listed in `docker/patches/hermes/multiverse_hermes_patches.pth`.
