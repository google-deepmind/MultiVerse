# Model names and routing

Complete the [setup guide](../README.md#setup-and-installation-of-dependencies)
first. Run these commands from the repository root with the virtual environment
activated and a debranded dataset supplied through `--input`. The default user
simulator and verifiers use Gemini, even when the action model uses another
provider.

The model reference determines which transport MultiVerse uses:

- A built-in alias such as `gpt_5_6_sol` uses its configured provider-native
  client.
- A supported native `provider/model` reference uses that provider's dedicated
  client. The native prefixes are `openai`, `anthropic`, `google`/`gemini`, and
  `openrouter`. In particular, `openai/gpt-5.6-sol` strips the routing prefix,
  sends `gpt-5.6-sol` to MultiVerse's `OpenAIClient`, and uses the OpenAI
  Responses API. An explicit `OPENAI_BASE_URL` remains an endpoint override for
  that SDK path; vLLM never borrows it.
- `litellm/<provider>/<model>` explicitly opts into `LiteLLMClient`. For
  example, `litellm/openai/gpt-5.6-sol` uses LiteLLM's OpenAI adapter.
- `vllm/<served-model>` uses vLLM's OpenAI-compatible HTTP API and requires
  `--vllm_profile local` or `--vllm_profile hosted`.
- An unregistered bare name has no provider route and is rejected by
  `llm_agent`. An unknown prefix is also rejected; use
  `litellm/<provider>/<model>` when LiteLLM owns that provider route.

LiteLLM is a client-side translation library in the evaluation process, not a
separate hosted inference service. These two commands therefore contact the
same named provider through deliberately different client implementations:

```bash
export MULTIVERSE_DATASET=hf://datasets/google/MultiVerse@v1.1.0/data/ST

# Native OpenAI SDK and Responses API.
multiverse eval --input "$MULTIVERSE_DATASET" \
  --action_models openai/gpt-5.6-sol --eval_name openai-native

# Explicit LiteLLM transport.
multiverse eval --input "$MULTIVERSE_DATASET" \
  --action_models litellm/openai/gpt-5.6-sol --eval_name openai-litellm
```

For vLLM access profiles (`--vllm_profile local` for a user-managed endpoint,
`hosted` for the managed, attested endpoint), see the
[vLLM deployment guide](../tools/vllm/README.md).

The native-client rule above applies to `llm_agent`, user simulator models, and
verifier models, which use MultiVerse's model factory. `adk_agent` has its own
model interface: Gemini remains native, while `vllm/...` uses the explicitly
OpenAI-compatible vLLM adapter. ADK does not have a MultiVerse native
OpenAI/Anthropic adapter, so it rejects those native references instead of
silently changing transports; use `litellm/openai/...` or
`litellm/anthropic/...` explicitly with ADK. External harnesses (`opencode`,
`openclaw`, `openhands`, and `hermes`) own their model routing and do not use
`llm_agent`'s client selection.

Provider credentials are read from the matching environment variable, such as
`OPENAI_API_KEY` for both native `openai/...` and explicit
`litellm/openai/...`. Put the variable in `.env` or the shell. A custom
LiteLLM endpoint should declare an explicit `api_base_env` entry rather than
relying on an unrelated provider's endpoint.

## Adding a model

Add one JSON file per model (API or self-hosted vLLM); see the
[model configuration guide](../multiverse/models/configs/README.md). For hosting
vLLM, see the [deployment guide](../tools/vllm/README.md).
