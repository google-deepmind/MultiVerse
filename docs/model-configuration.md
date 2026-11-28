# Model configuration reference

Most models need no configuration: see the
[configurations folder](../multiverse/model_registry/configs/README.md) for
the default settings and for the three cases in which a model needs a file.
This page lists everything that a file can state. A model file is one JSON
file in `multiverse/model_registry/configs/`; adapters generate the harness
configuration from it, and no Python edits or harness templates are needed for
the providers listed below. A new provider or an unsupported API still needs
adapter work.

## Is a configuration needed?

Often not. A model of `openai`, `anthropic`, `google`, or `openrouter` can be
named as `provider/model` without a file, for example
`--action_model openai/gpt-6-luna`. It then runs with the default settings:

| Setting | Default |
| --- | --- |
| Reasoning | On, at effort `high` |
| Temperature | 1.0 |
| Output | No cap below the model's own maximum |
| Input | No limit below the model's own |
| Reasoning between the calls of a task | Carried over |

The defaults are stated in one file in the configurations folder,
[`_default.json`](../multiverse/model_registry/configs/_default.json).
Everything that calls a model reads them from it: the bare harness, the user
simulator, the verifiers, and the four end-user harness integrations.
A model without a configuration is handled as a configuration that states
only `alias`, `name` and `provider`, so the two cannot differ.

Before the image build, `multiverse eval` sends the provider of such a model
one check request with these settings and one tool:

- A provider that does not accept the reasoning setting stops the command,
  with the provider's answer. Add a configuration that states what the model
  takes, for example `supports_thinking: false` or its own `thinking_efforts`.
- A provider that rejects only the temperature does not stop it. The run sends
  no temperature, and the provider's own applies.
- Anthropic requires an output cap in every request. The check reads the
  model's maximum from Anthropic's model list, and the run sends that.
- OpenRouter leaves a setting that a model does not take out of the request
  without an error, so the check reads OpenRouter's model list first. A model
  without a reasoning parameter stops the command, because it would run
  without reasoning; a model without tool use stops it too, because every
  task needs tool calls; a model without a temperature parameter runs without
  one.
- A model name that the provider does not serve, and a key that it does not
  accept, stop the command as well.

The request is sent for the action model under a harness as well, because the
harness sends the same settings. `--no_model_check` skips the request. The
defaults are then sent as they are, and an Anthropic model gets an output cap
of 64,000 tokens.

Write a configuration for a model that departs from these defaults, for a
lower effort or a second variant of a model, for OpenRouter host pins, for a
vLLM deployment, and for a run under OpenCode. OpenCode takes the context
window and the output limit of a model from its model catalog, which a run
builds from the configurations, and these two have no default. With
`--harness opencode`, a model without a configuration stops the command before
the image build, with a message that names the two fields. OpenClaw, OpenHands
and Hermes do not require a configuration: they read the same defaults as the
bare harness, and take the limits from their own model metadata.

## Quick start

1. Copy a [provider example](#provider-examples) from `examples/` into the top
   level of `multiverse/model_registry/configs/`. Use a descriptive filename; it does
   not have to match the model ID.
2. Replace the example alias and provider model ID. Fill in **verified** limits,
   modalities, and reasoning settings. Example values are illustrative.
3. Set credentials and [run an evaluation](#run-an-evaluation) using the JSON
   **alias**. The launcher validates the selected configuration and supplies
   each harness's runtime settings automatically.

The optional
`uv run python tools/validate_model_config.py --file path/to/model.json`
checker explains settings without starting an evaluation.

## What is required?

| Field | Meaning |
| --- | --- |
| `alias` | Unique command-line name, preferably lowercase with underscores. |
| `name` | Exact provider model ID, including any vendor prefix and original case. |
| `provider` | `openai`, `anthropic`, `google`, `openrouter`, or `vllm`. |

For `openai`, `anthropic`, `google`, and `openrouter`, these three fields are a
complete configuration. Every other setting has a default, the same one that a
model without a configuration runs with, and a file states only what differs
from it:

| Setting | Default | State it when |
| --- | --- | --- |
| `capabilities.supports_thinking` | `true` | The model takes no reasoning setting: `false`. |
| `capabilities.thinking_efforts` | `["low", "medium", "high"]` | The provider accepts other efforts for the model. |
| `generation.thinking_level` | `"high"` | The model should run at another effort. |
| `capabilities.supports_sampling` | `true` | The provider rejects a temperature for the model: `false`. |
| `generation.default_temperature` | `1.0` | Another temperature should be sent. |
| `capabilities.thinking_contract` | `"adaptive"` for an Anthropic model that reasons | The model takes a token budget and no effort: `"manual_budget"`. |
| `generation.responses_reasoning_replay` | `true` for an OpenAI model that reasons | The model should not carry its reasoning over between calls: `false`. |
| `capabilities.context_window`, `capabilities.max_output_tokens` | Not set: no output cap is sent | OpenCode runs the model, or a cap should be sent. |

The defaults are read from [`_default.json`](../multiverse/model_registry/configs/_default.json), and nowhere else
are they written. Its `capabilities` and `generation` sections hold the
defaults of every API provider, and `providers.<provider>` holds the ones of a
single provider:

```json
{
  "capabilities": {
    "supports_thinking": true,
    "thinking_efforts": ["low", "medium", "high"],
    "supports_sampling": true
  },
  "generation": {
    "thinking_level": "high",
    "default_temperature": 1.0
  },
  "providers": {
    "anthropic": {"capabilities": {"thinking_contract": "adaptive"}},
    "openai": {"generation": {"responses_reasoning_replay": true}}
  }
}
```

`_default.json` describes no model, and only the seven settings of the table
above with a stated default can appear in it. A default that depends on
another setting is applied only where it has a meaning: the effort and its
ladder for a model that sends an effort, and the request format and the
reasoning replay for a model that reasons.

An Anthropic model with `thinking_contract: "manual_budget"` sends a token
budget and no effort, so it has no effort default. A value that a file states
is kept, and `null` is not a way to ask for a default.

A vLLM configuration has defaults of its own, in
[`_vllm_default.json`](../multiverse/model_registry/configs/_vllm_default.json):
reasoning on at effort `high` on the ladder `low`/`medium`/`high`, and
temperature `1.0`. Two of its settings follow from the `deployment` section,
which says how its server is started: `capabilities.context_window` is the
server's `max_model_len`, and the model reasons exactly when the section names
a `reasoning_parser`. A file therefore states only the `deployment` section,
and a managed deployment requires it.

For a model that runs under OpenCode, declare `capabilities.context_window`
and `capabilities.max_output_tokens`, with the provider's published limits.
OpenCode requires both; its catalog is built from the registry at startup. The
other integrations can use their SDK metadata or discovery paths when the
limits are omitted.

| Section | What belongs here |
| --- | --- |
| `capabilities` | What the model is and accepts: limits, modalities, whether it thinks and samples, its effort ladder and Anthropic thinking request format. |
| `generation` | What an evaluation sends: effort level, temperature, thinking budget, betas, and Responses replay. |
| `pricing` | Optional known rates in USD per million tokens. |
| `metadata` | Optional display name, family, and release date. |
| `advanced` | Integration exceptions; leave it out for ordinary onboarding. |
| `deployment` | vLLM only, optional: how the model's server is started. Only `repository` and `max_model_len` are required in it. Forbidden for API providers. |

Limits are declared only in `capabilities`. `max_output_tokens` is the model's output
limit and the cap sent on routes that send one. OpenRouter requests carry no
cap: declare the smallest limit across the hosts your pins allow, which can
leave no room for the prompt. Harnesses with their own per-call budgets keep
them (OpenCode sends at most 32,000; OpenHands applies its SDK default when no
cap is sent). For a vLLM model with a `deployment` section, every limit must
fit `deployment.max_model_len` and the output cap must leave room for the
prompt. Omitted limits keep adapter defaults.

For a model with a configuration file, adapters take the provider from the
`provider` field, not from the model name, and OpenRouter routing pins come
only from the file. A local `models.json` record and an unregistered
`litellm/` reference are matched to a provider by name. An unregistered
`provider/model` reference of the four API providers is handled as a
configuration that states only its name and provider.

<a id="managed-vllm-models-in-the-same-directory"></a>

## vLLM models in the same directory

A vLLM model is a JSON file with `provider: "vllm"`. `alias` selects it as an
action, user simulator, or verifier model, and `name` is the exact name that
the inference server advertises. `capabilities` declares the client limits.
Unsupported vLLM generation settings fail validation; they are not silently
discarded. Changing a filename does not change identity.

The optional `deployment` section says how the model's server is started. A
vLLM file has one of three forms:

| Form | `deployment` section | Use it when |
| --- | --- | --- |
| Client only | Absent. | A server is already running and the file needs only the client settings. The [Qwen3-1.7B test model](../multiverse/model_registry/configs/vllm-qwen3-1.7b-e2e.json) uses this form. |
| Self-hosted | Present, without `profile_id`. | You start the server yourself with `vllm serve`, on this machine or on a GPU machine. Start from the [self-hosted example](../multiverse/model_registry/configs/examples/vllm-self-hosted.json). |
| Managed | Present, with `profile_id`. | The secured deployment controller starts the server as an attested deployment. Start from the [managed example](../multiverse/model_registry/configs/examples/vllm.json). |

The first two forms do not register anything with the secured deployment
controller. All three are evaluated the same way:

```sh
uv run python tools/validate_model_config.py --file path/to/model.json
uv run multiverse eval --eval_name example-self-hosted-model --action_model example_self_hosted_model --max_retries 5
```

A vLLM model runs with the `local` access profile unless `--vllm_profile
hosted` is given. The `local` endpoint is your own server at
`http://127.0.0.1:8777/v1`, or at the address that `--vllm_host` and
`--vllm_port` of `multiverse eval` give. Set
`LOCAL_VLLM_API_KEY` only for a server started with `--api-key`. The `hosted`
profile reads the `HOSTED_VLLM_*` variables and has no default endpoint (see
[Secured vLLM deployment](../tools/vllm/secured-deployment.md)). The
[vLLM guide](../tools/vllm/README.md) walks through serving a model
yourself and evaluating it.

### The `deployment` section

Only `repository` and `max_model_len` are required. A field that is absent is
not passed to vLLM, so vLLM's own default applies.

| Field | Passed to vLLM as | Value |
| --- | --- | --- |
| `repository` | The model argument. | Required. A Hugging Face `owner/model` ID. |
| `max_model_len` | `--max-model-len` | Required. Positive integer. Every limit in `capabilities` must fit it. |
| `profile_id` | Not passed. | Managed form only: the ID that the host's server configuration enables. Lowercase letters, digits, `.`, `_`, `-`. |
| `revision` | `--revision` | A commit, tag, or branch of the repository. |
| `tensor_parallel_size` | `--tensor-parallel-size` | Integer from 1 to 64. |
| `gpu_memory_utilization` | `--gpu-memory-utilization` | Number above 0 and at most 1. |
| `max_num_seqs` | `--max-num-seqs` | Positive integer. |
| `max_num_batched_tokens` | `--max-num-batched-tokens` | Positive integer, at most `max_model_len`. |
| `dtype` | `--dtype` | Text, for example `auto` or `bfloat16`. |
| `quantization` | `--quantization` | Text, for example `fp8`. |
| `disable_custom_all_reduce` | `--disable-custom-all-reduce` | `true` adds the switch. |
| `enable_prefix_caching` | `--enable-prefix-caching` | `true` adds the switch. |
| `stream_interval` | `--stream-interval` | Integer from 1 to 10,000. |
| `language_model_only` | `--language-model-only` | `true` adds the switch. The model's `capabilities.input_modalities` must then be text only. |
| `tool_call_parser` | `--tool-call-parser`, with `--enable-auto-tool-choice` | Text: any tool-call parser of your vLLM version. |
| `reasoning_parser` | `--reasoning-parser` | Text: any reasoning parser of your vLLM version. |
| `enable_auto_tool_choice` | `--enable-auto-tool-choice` | Need not be written: it is true exactly when a `tool_call_parser` is given. A written value that contradicts the parser is an error. |
| `pytorch_cuda_alloc_conf` | The `PYTORCH_CUDA_ALLOC_CONF` environment variable of the server. | Text, for example `expandable_segments:True`. |

No field has a list of allowed values: the vLLM server decides which parser,
dtype, or quantization it supports. The numeric ranges are sanity bounds. A
text value must start with a letter or digit and contain only letters, digits
and `_ . : = , -`, so that it is always a single command-line word. A switch
set to `false` passes nothing, the same as an absent one.

Never write `served_model_name` in `deployment`; it comes from `name`. With a
`deployment` section, `name` must be lowercase letters, digits, `.`, `_` or
`-`. Variants share the `deployment` section and may override supported
evaluation settings.

### Self-hosted form

Copy the [self-hosted example](../multiverse/model_registry/configs/examples/vllm-self-hosted.json) into
`multiverse/model_registry/configs/` and edit `alias`, `name`,
`deployment.repository`, `deployment.max_model_len`, and the parsers of your
model. Four `deployment` fields are enough for most
models: `repository`, `max_model_len`, `tool_call_parser`, and
`reasoning_parser` for a model that reasons. Add any other field of the table
when your hardware needs it.

`uv run multiverse vllm_commands <alias>` prints the commands for the file. It
starts nothing: the server and the evaluation stay separate commands that you
run.

```sh
uv run multiverse vllm_commands example_self_hosted_model
```

```sh
# On the GPU machine (this machine): start the vLLM server and leave it running.
vllm serve Qwen/Qwen3.6-35B-A3B-FP8 \
  --host 127.0.0.1 \
  --port 8777 \
  --served-model-name example-self-hosted-model \
  --max-model-len 262144 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3

# On the evaluation machine (this machine, another terminal): check that the server answers, then evaluate.
curl -s http://127.0.0.1:8777/v1/models
uv run multiverse eval --eval_name example-self-hosted-model --action_model example_self_hosted_model --max_retries 5
```

When the GPU machine is another machine, `--vllm_host HOST` names it. The
printed server command then binds `0.0.0.0`, and the printed evaluation
command ends with `--vllm_host HOST`. `--port` makes the server listen on
another port than 8777, and `--vllm_port` is the port under which the
evaluation machine reaches it when that is another number. The command works
for a managed file too, and for `vllm/<name>` in place of the alias.

### Managed form

Copy the [managed example](../multiverse/model_registry/configs/examples/vllm.json) into `multiverse/model_registry/configs/`. Its pinned
SmolLM3 revision is a concrete example; choose server limits and parsers that
fit your model and hardware. `deployment.profile_id` is the stable ID that the
host's server configuration enables.

The secured deployment needs more than the schema requires, and its tools
check this themselves when they are used:

- `revision` must be a full 40-character commit. Prefetch publishes one
  immutable snapshot per commit, and the deployment report records it.
- `tensor_parallel_size` must be set. The controller gives the container
  exactly that many GPU IDs from the server configuration.

A managed file that lacks one of these is still a valid model file for the
`local` access profile. See
[Secured vLLM deployment](../tools/vllm/secured-deployment.md).

Only top-level JSON files are discovered. API and vLLM documents can sit side by
side.

A provider-qualified reference uses the primary declaration for that wire ID.
Select a variant's alias to use its different generation settings or limits;
unselected variants do not replace the primary in another run's catalog.

For editor completion, generate a local schema from the authoritative Python
and Pydantic types and associate it with `configs/*.json` in your editor:

```sh
uv run python tools/validate_model_config.py --schema > /tmp/model.schema.json
```

The checker also enforces cross-field and transport rules which JSON Schema
cannot fully express. Its static report does not certify endpoint availability,
GPU compatibility or actual tool calling. Pricing is optional.

## Provider requirements

Each provider needs a credential and a few settings in the model JSON.
Credentials belong in the shell or `.env`, never in the JSON. `api_key_env` can
name a different credential variable; its value is the variable's name, not its secret.
The settings named in the last column of the table are fields of the model JSON.

| Provider | Default credential | What to declare in the model JSON |
| --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | Every harness uses the Responses API; there is no API setting to declare. A chat-completions-only server is not an `openai` model; serve it as `vllm`. Reasoning at effort `high`, a temperature, and reasoning replay are the defaults; state `supports_thinking: false`, `supports_sampling: false`, or `responses_reasoning_replay: false` for a model that differs. |
| Anthropic | `ANTHROPIC_API_KEY` | State `capabilities.supports_thinking: false` for a model that takes no thinking setting. `capabilities.thinking_contract` is `"adaptive"` by default, without a budget; set it to `"manual_budget"` with `generation.thinking_budget_tokens` and `capabilities.max_output_tokens` for a model of the older format. |
| Google | `GEMINI_API_KEY` | Uses Google AI Studio. Reasoning at effort `high` is the default; state `generation.thinking_level` for another level. Models rejecting sampling declare `capabilities.supports_sampling: false`. |
| OpenRouter | `OPENROUTER_API_KEY` | Use a vendor-qualified `name`. Reasoning is on by default and its replay follows it; state `capabilities.supports_thinking: false` for a model without a reasoning parameter. Provider and precision pins are optional. |

`capabilities.thinking_contract` applies to Anthropic models only. It names the
format of the thinking request that the model accepts: `"manual_budget"` sends
a fixed token budget (`generation.thinking_budget_tokens`), and `"adaptive"`
sends an effort level and no budget.

Thinking is a capability: `capabilities.supports_thinking: true` declares a
thinking model, and every harness then requests thinking from it. A thinking
model has a level and a ladder: `generation.thinking_level`, how much it
thinks, and `capabilities.thinking_efforts`, the provider's effort ladder,
which must contain the level. For a model of an API provider both have
defaults, `high` and `low`/`medium`/`high`, and so have they for a vLLM
model. The one exception is an Anthropic `manual_budget` model
that sends no effort: its thinking is set by `generation.thinking_budget_tokens`
and it declares neither a level nor a ladder. Variants inherit the level and
cannot clear it. Copy the ladder from the provider's documentation (for
example Google's thinking page lists `minimal` for Gemini 3 Flash but not for
Gemini 3.1 Pro); when a provider documents none, leave `thinking_efforts` out:
the default ladder is `low`/`medium`/`high`, the efforts every provider
accepts. An effort outside the ladder, or an unknown name, is refused when the
model is selected, on every harness; it is never remapped. A `manual_budget`
Claude without
`thinking_effort_with_manual_budget` takes its budget, not an effort, so
selecting one is refused. A model with `supports_thinking: false` gets no
thinking configuration from any harness.
`MULTIVERSE_REASONING_EFFORT` is a Hermes-only run override: the runner checks
it against the action model's ladder before the run starts and refuses it
for any other harness (use a variant's `thinking_level` instead).

## Provider examples

These schema-tested templates live in `multiverse/model_registry/configs/examples/`.
They are not automatically loaded: the registry reads only top-level JSON files
in `configs/`. Copy a template into that top level to register your model.
Their IDs are fictitious and limits/prices are illustrative. Replace them with
verified model facts before running an evaluation. Do not copy a feature flag
unless the model supports it. None requires an `advanced` block.

| Start here | Use when |
| --- | --- |
| [OpenAI standard](../multiverse/model_registry/configs/examples/openai-standard.json) | No reasoning is requested: `supports_thinking` is `false`. |
| [OpenAI Responses](../multiverse/model_registry/configs/examples/openai-responses.json) | A reasoning model that takes no temperature. Effort `high` and reasoning replay are the defaults and are not written. Includes an optional illustrative pricing section. |
| [Anthropic standard](../multiverse/model_registry/configs/examples/anthropic-standard.json) | No reasoning is requested: `supports_thinking` is `false`. |
| [Anthropic manual thinking](../multiverse/model_registry/configs/examples/anthropic-manual.json) | Manual thinking budget; the output cap must exceed that budget. |
| [Anthropic adaptive thinking](../multiverse/model_registry/configs/examples/anthropic-adaptive.json) | Adaptive thinking at effort `high`. Both are the defaults and are not written, so the file states the limits only. |
| [Google](../multiverse/model_registry/configs/examples/google.json) | A Gemini model with its limits; reasoning at effort `high` is the default and is not written. |
| [Self-hosted vLLM](../multiverse/model_registry/configs/examples/vllm-self-hosted.json) | A model you serve yourself with `vllm serve`: a short `deployment` section with the repository, the context length and the parsers. |
| [Managed vLLM](../multiverse/model_registry/configs/examples/vllm.json) | A model the secured controller deploys: a complete `deployment` section with a `profile_id` and a pinned revision. |
| [OpenRouter](../multiverse/model_registry/configs/examples/openrouter.json) | Vendor-qualified model with its limits; reasoning at effort `high` is the default. |

## Harness requirements

The optional checker examines all modes by default; narrow the checks when useful:

```bash
uv run python tools/validate_model_config.py --model gpt_6_astra
uv run python tools/validate_model_config.py --all --json
uv run python tools/validate_model_config.py --file multiverse/model_registry/configs/examples/anthropic-adaptive.json --harness openclaw --harness hermes
```

The checker shows a file under the bare harness and under every end-user
harness. It exits with an error only for what the file was checked for: the
harnesses named with `--harness`, every harness with `--all`, and otherwise
the bare harness. A file that states too little for another harness is shown as
`not_configured` for it, with what to add: the file of a self-hosted model
with its four facts, for example, lacks the output limit that OpenCode needs.

The checker reads files only: no credentials, provider calls, Docker startup,
or generated-file writes. It checks candidates against the current registry
for duplicate identities and expands all variants. Checking an existing registry
file does not count that same file twice.

Its results distinguish:

- **valid_local_configuration**: local parsing and adapter configuration succeeded.
- **configuration_error**: fix the reported file/variant/field; the command exits nonzero.
- **external_verification_required**: the configuration depends on an external or
  bundled runtime catalog/discovery that this offline check cannot confirm.

Output shows advertised limits, request settings, the selected API,
and the sources of defaults. JSON output includes adapter options. Every result
still needs a request test to establish provider availability and API
acceptance. Missing pricing is informational and does not prevent evaluation.


| Mode | What is derived automatically, and what to check |
| --- | --- |
| Bare harness | Uses shared generation settings and sends the declared output cap, except to OpenRouter. |
| OpenCode | Catalog metadata and standard provider reasoning options derive from shared settings. Every selected ID needs declared context/output limits. Responses replay settings generate the matching provider options. |
| OpenClaw | Gateway registration, template mechanics, and supported modalities derive from the provider and the declared limits. Explicit endpoint overrides take precedence. OpenRouter models use the gateway's own context discovery and output budget. Manual thinking uses the gateway SDK's effort-to-budget mapping; the shared manual budget is not forwarded on that path, which the checker flags for external verification. |
| Hermes | Anthropic declarations supply the thinking request format for each exact model ID. References that a local `models.json` record or a `litellm/` prefix describes are matched by model-name prefix. OpenRouter context uses live discovery. |
| OpenHands | Selected model settings and routing pins are serialized into the evaluator. Missing SDK capability entries derive from the declaration without authoring prices or request caps. OpenAI, no-sampling and manual-budget Claude models send the declared limits; other models use the SDK's defaults. |

**A declared limit is not a promise of identical request payloads across harnesses.**
Each harness keeps its own budget and compaction policies. Use request captures
and smoke tests for the modes you intend to support.

The checker also flags SDK transformations that need request verification.
For example, OpenHands' pinned LiteLLM may map an unfamiliar Google ID's
reasoning effort to a token budget instead of a thinking-level field. Adding
capability metadata does not by itself prove that an SDK path accepts the request.

Adding a model needs no manual image rebuild; the evaluation launcher builds
the required runtime images. Do not add internal serialization versions to the
JSON.

### Advanced settings: exceptions and compatibility

Most new configurations should omit this section. Shared facts cannot be
contradicted by an exception. An auxiliary call can deliberately have a different
reasoning policy from the main action call.

| Object | Appropriate uses |
| --- | --- |
| `advanced.opencode` | Optional experimental catalog modes, interleaved reasoning metadata, auxiliary-call settings, or exceptional provider options. Responses replay cannot be contradicted by `store: true` or by dropping encrypted reasoning content. |
| `advanced.openclaw` | Exceptional gateway entries. `use_catalog_defaults: true` keeps OpenClaw on its built-in catalog row instead of a derived gateway entry. `gemini-3-flash-preview` keeps it: the gateway's baked catalog already describes that model, and a derived entry would replace the baked context and output limits with the declared ones, which cannot be verified offline. |
| `advanced.hermes` | Optional profile settings, and `adaptive_guard_prefix`, the model-name prefix that Hermes treats as adaptive-only. Anthropic models derive the prefix from the declared `thinking_contract`. |
| `advanced.openhands` | Optional LLM constructor settings. The same LLM is used for action and compaction calls. |
| `advanced.litellm` | `register_costs: true` registers the declared prices with LiteLLM and requires `pricing`. `register_reasoning` registers reasoning support with LiteLLM: OpenRouter thinking models register automatically, and `false` keeps the SDK's own handling. |

### Harness-owned options

To use an option supported by your installed harness, put it under
`advanced.<harness>.options`. These objects accept JSON strings, numbers,
booleans, arrays, nested objects, and `null`, including new fields that this
repository does not recognize. You do not need to extend a field allowlist.

Each adapter forwards the object to a specific destination:

| Configuration object | Runtime destination |
| --- | --- |
| `advanced.opencode.options` | Selected model's provider `options`, merged with derived reasoning/replay settings. |
| `advanced.opencode.auxiliary_options` | OpenCode's options for auxiliary-model calls; separate from main-action options. |
| `advanced.openclaw.options` | `agents.defaults` in the gateway configuration. For provider request options, nest them under `params`. |
| `advanced.hermes.options` | Hermes profile `config.yaml`, merged with generated defaults. |
| `advanced.openhands.options` | OpenHands `LLM` constructor. Provider completion extras belong under `litellm_extra_body` when supported by the installed SDK. |

For example, this customizes Hermes's compaction threshold while keeping the
model's shared generation settings:

```json
{
  "advanced": {
    "hermes": {
      "options": {
        "compression": {"threshold": 0.9}
      }
    }
  }
}
```

This is a fragment to merge into a complete model file. Most models need no
options. Objects merge recursively; arrays and scalar values replace defaults.
`null` is forwarded as JSON null, so its meaning depends on the harness. Use
nested objects, not dotted paths, for OpenClaw options.

The shared schema and the outer `advanced` structure remain validated. Model
identity, credentials, endpoints, routing, shared limits, sampling, and main
reasoning settings must use their existing fields. Options cannot replace those
fields or the adapter's evaluation wiring (for example MCP servers or sandbox
configuration). Existing explicit replay requirements also remain enforced.
Do not put credentials or other secrets into model JSON.

**Validation belongs to the installed harness, SDK, or provider.** Our checker
checks JSON structure and these shared boundaries, then reports forwarded
options as `external_verification_required`, without printing their values. It
does not claim a new option is supported, detect every deprecated option, or
verify its request effect. The upstream consumer may reject, warn about, or
ignore an unsupported option. Check its version's documentation and capture a
request or run a smoke evaluation when adding an option. Updating options does
not upgrade a pinned harness or change the APIs it supports.

All forwarded options are saved with run settings and included in resume
identity comparisons. Changing one requires a fresh run. A run saved without
forwarded options can be resumed only while the options are absent and the
rest of the behavior matches.

A configuration that sets `advanced.openclaw.gateway_template` itself can use
`claude-sonnet-4-5` / `claude-opus-4-5` (Anthropic), `flash` / `pro` /
`flash-lite` (Google), and `gpt-5.2` / `gpt-5.2-pro` / `gpt-5-mini` /
`gpt-5-nano` (OpenAI). Projection flags and explicit API/endpoint settings are
optional; a derived template does not need them. Gateway price overrides
require all four rates, including cache rates; never invent zero rates to satisfy
validation.

## Field reference

No section is required: `capabilities` and `generation` take the defaults above
when they are left out, and `pricing`, `metadata` and `advanced` may be
omitted. Every setting other than identity, credentials, and routing lives in
a section; a top-level setting such as `max_tokens` is rejected as an unknown
field.

### Identity, credentials, and routing

| Field | Default / usage |
| --- | --- |
| `api_key_env` | Provider default from the table above. Custom variable name; never a credential value. |
| `api_base_env` | Omitted. Names an environment variable for a custom endpoint on adapters that support it; it is not a URL and does not switch providers or transports. |
| `openrouter_provider_pin` | Omitted. Array of serving-provider names; OpenRouter only. |
| `openrouter_quantization_pin` | Omitted. Array of allowed precisions; OpenRouter only. |
| `whole_toolset_discovery` | `false`. Opt-in for built-in models whose full tool catalog has been verified against context limits. Ordinary onboarding should leave it off. |
| `variants` | Omitted. Alias-to-override mapping; see below. |

### Capabilities

| Field | Default / usage |
| --- | --- |
| `context_window`, `max_input_tokens`, `max_output_tokens` | Undeclared. Positive integer limits; input cannot exceed context. Declare `max_input_tokens` only when the provider publishes a separate input limit; otherwise the input limit falls back to `context_window`. These are model capabilities; when and how a harness compacts is its own policy (OpenCode and OpenClaw reserve a token budget, OpenHands compacts by event count). `max_output_tokens` is also the request output cap on routes that send one (not OpenRouter). Required with `manual_budget` and must be greater than `thinking_budget_tokens`. |
| `supports_thinking` | `true`; in a vLLM file with a `deployment` section, `true` exactly when the section names a `reasoning_parser`. Whether the model thinks; every harness requests thinking from a thinking model and none from any other. Reasoning replay across tool turns follows it (OpenRouter reasoning fields, Google thought signatures); it is not configurable. Google thinking models use the Gemini 3 thinking-level request format (level from the declared effort, no sampling when `supports_sampling` is false) whatever their name; budget-only models such as Gemini 2.5 are not supported. |
| `supports_sampling` | `true`. `false` makes requests omit temperature and the other sampling parameters. Otherwise every path sends `generation.default_temperature` and no top_p/top_k, except that an Anthropic request with thinking enabled carries no sampling parameters (the API rejects them with thinking). |
| `input_modalities`, `output_modalities` | Undeclared. Arrays such as `["text", "image"]`. Each adapter exposes only the modalities it supports. |
| `attachment` | Undeclared. Catalog attachment support. |
| `thinking_efforts` | `["low", "medium", "high"]` for a thinking model that sends an effort; rejected otherwise. The provider's effort ladder in weakest-first order: a subset of `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, lowercase. Must contain `generation.thinking_level`. |
| `thinking_contract` | `"adaptive"` for an Anthropic model that thinks; otherwise undeclared. Anthropic only: `"manual_budget"` or `"adaptive"`, the thinking request format the model accepts. |
| `thinking_effort_with_manual_budget` | `false`. The model accepts an effort alongside a manual budget (Opus 4.5); requires `manual_budget`. |
| `adaptive_thinking_required` | `false`. Requires `thinking_contract: "adaptive"`. |

### Generation

| Field | Default / usage |
| --- | --- |
| `thinking_level` | `"high"` for a thinking model that sends an effort (not a `manual_budget` Claude without `thinking_effort_with_manual_budget`); otherwise omit it. The effort sent, for example `"low"` or `"high"`; must be on `capabilities.thinking_efforts`. |
| `default_temperature` | `1.0`. Finite number sent by every client and harness when the model supports sampling; it cannot be `null` then. Omitted (and must not be declared) when `supports_sampling` is false. |
| `thinking_budget_tokens` | `null`. Positive integer token budget sent with `manual_budget`; required there, rejected otherwise. |
| `betas` | `null`. Array of Anthropic beta header strings sent with requests. |
| `responses_reasoning_replay` | `true` for an OpenAI thinking model, `false` otherwise. Send encrypted Responses reasoning items back on the native OpenAI replay path (`store: false`); requires an OpenAI thinking model. |

### Pricing and metadata

| Field | Default / usage |
| --- | --- |
| `pricing.input`, `pricing.output` | Both required **if `pricing` is supplied**. Finite, non-negative USD per million tokens. |
| `pricing.cache_read`, `pricing.cache_write` | Optional unless required by gateway pricing. Same units. OpenAI and Google do not bill cache writes: declare `cache_write: 0`. |
| `pricing.context_tiers` | Optional object keyed by token thresholds. The pinned integrations support `"200000"` for OpenCode's context tier and `"272000"` for LiteLLM's tier. Values contain named prices using the same four rate keys. |
| `pricing.modes` | Optional named rates for OpenCode experimental modes. Each mode must exist under `advanced.opencode.catalog.experimental.modes`. |
| `metadata.display_name`, `metadata.family`, `metadata.release_date` | Optional non-empty strings. Use `YYYY-MM-DD` for the release date. |

## Files, aliases, and variants

- The loader reads **all top-level `*.json` files** of `multiverse/model_registry/configs/` whose names do not start with an underscore, once at
  module import. It validates the whole registry, not just the selected model.
  An invalid unrelated file can therefore prevent an evaluation from starting.
- Filenames need not match `name` or `alias`. Model-like names are recommended
  for readability. `README.md` and files inside the `examples/`
  subdirectory are not loaded as built-in model configurations.
- Keep one file per `(provider, name)` pair. Register different settings for
  that same model under `variants`, rather than duplicating files.
- Select the root `alias` or a variant key with `--action_model`. A filename
  or a file's position does not select a reasoning variant. Use the alias to
  preserve variant-specific behavior instead of relying on shared wire-ID lookup.
- Variants merge nested objects. Arrays replace inherited arrays; `null`
  clears a nullable field. Variants cannot override `alias`, `name`,
  `provider`, or `deployment`. Non-nullable sections cannot be cleared
  wholesale.
- Keep shipped aliases stable. New model aliases need no Python edits.
- Enum names derive from aliases. Do not add `enum_name` or `order` fields.
  Discovery is deterministic: filenames first, then variant aliases in sorted
  order.

## Run an evaluation

After saving the JSON, use the normal evaluation command. Restart running
processes to load edits.

Set the action-model credential and credentials for your chosen user simulator
and verifier models. Then replace the example alias and dataset reference:

```bash
export MULTIVERSE_DATASET=hf://datasets/google/MultiVerse@v1.1.0/data/ST

uv run multiverse eval --eval_name model_smoke \
  --action_model example_openai_responses --input "$MULTIVERSE_DATASET" --limit 1

uv run multiverse eval --eval_name model_smoke_opencode --harness opencode \
  --action_model example_openai_responses --input "$MULTIVERSE_DATASET" --limit 1
```

Use `--harness hermes`, `--harness openhands`, or `--harness openclaw` for the
other harnesses. Test every mode you intend to support; a pass under the bare
harness does not validate a harness's request translation. To select a
variant, use its alias, for example `--action_model gemini_3_1_pro_low`.
To compare variants, evaluate each under an `--eval_name` of its own. A
variant is the same model with other settings: under the `--eval_name` of
another variant its cases are run again, and the newest result of a case is
the one that counts.

## Common validation errors

| Error | Fix |
| --- | --- |
| Missing identity or unknown field | Supply `alias`, `name`, and a supported `provider`; use the exact nested field names above. |
| Missing explicit declaration | `capabilities.supports_thinking`, `capabilities.supports_sampling`, the `generation` section or `capabilities.thinking_efforts` is written as `null`: state a value or leave the field out. |
| Duplicate JSON key, alias, or derived enum name | Remove duplicate keys. Use distinct aliases that also remain distinct after uppercasing and replacing punctuation with underscores. |
| Duplicate provider/model | Move alternate settings into the existing file's `variants`. |
| Top-level setting reported as an unknown field | Move it into its section; limits belong in `capabilities`. |
| Invalid type or limit | Use JSON numbers and booleans, not quoted strings; limits must be positive integers. |
| Thinking level without thinking support | Enable thinking only if the model supports it, or remove the effort setting. |
| Effort outside the ladder | Correct `thinking_efforts` or select a supported effort explicitly. |
| Manual budget conflict | Supply a budget for `manual_budget` and set `capabilities.max_output_tokens` greater than that budget. Omit the budget for `adaptive`. |
| Sampling disabled | `capabilities.supports_sampling: false` automatically suppresses temperature and the other sampling parameters. |
| Missing catalog/gateway limits | Declare context and output limits; enable the capability projection flags when a gateway template needs them. |
| Incomplete gateway pricing | Supply all four rate fields when pricing is published to a gateway template. |
| Generated policy collision | Check models/variants that share a policy lookup name; some generated policies are keyed by the final model-ID segment. |

Errors include the offending file and, where applicable, the variant and nested
field. A missing or empty configuration directory fails at startup. API errors
such as unsupported reasoning, unavailable routing pins, or excessive tool
counts require a runtime smoke test; passing JSON validation does not rule them out.

## Local model overrides

For a temporary experiment, an optional `models.json` in the repository root
can override a canonical `provider/model` reference. A built-in alias continues
to use its committed registration. Local records use the flat input format
shown below; built-in files use the nested sections documented above.

```json
{
  "openai/gpt-5.6-sol": {
    "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
    "thinking_level": "xhigh",
    "max_tokens": 64000
  }
}
```

Local records use this flat shape: `supports_thinking`, `thinking_efforts`,
`thinking_contract` and `thinking_effort_with_manual_budget` are top-level
keys here. Unknown keys are rejected with the record's key in the error.

A record of `openai`, `anthropic`, `google`, or `openrouter` states only what
differs from [`_default.json`](../multiverse/model_registry/configs/_default.json), as a configuration file does, and
gets the rest from it. The record above keeps reasoning on and temperature
`1.0`, and changes the effort and the output cap. A record of another provider
gets no defaults from that file and states its thinking settings itself.

Select this record with `--action_model openai/gpt-5.6-sol`, or use the
explicit `litellm/openai/gpt-5.6-sol` transport where supported; the record
resolves to the same settings either way. Output-cap forwarding still depends
on the adapter as described above. A `provider/model` reference of the four
API providers with no registration or override runs with the default settings.
A `litellm/` reference with none runs at temperature `1.0`, with thinking
disabled and no configured output cap; provider/client fallbacks still apply.

The runner freezes local records for each evaluation and passes the snapshot
to workers and evaluators. The file is not needed by the Docker build. Edits
take effect on the next run; local records do not grant `whole_toolset_discovery`. Use a built-in JSON file for published
comparisons. `api_key_env: "not_needed"` is only for an endpoint that requires
no credential.

## Other configuration sources

The schema is defined in [shared_settings.py](../multiverse/model_registry/shared_settings.py), identity
and loading in [model_config.py](../multiverse/model_registry/model_config.py), and runtime projections
in [harness_artifacts.py](../multiverse/model_registry/harness_artifacts.py).
