# Model names and routing

Complete the [setup guide](../README.md#setup-and-installation-of-dependencies)
first. Run these commands from the repository root. The examples pass one task
setting of the released dataset through `--input`; without `--input`,
`multiverse eval` runs the four settings of the released dataset. The default
user simulator and verifiers use Gemini, even when the action model uses
another provider.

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
- `vllm/<served-model>`, or the alias of a vLLM model file, uses vLLM's
  OpenAI-compatible HTTP API. It needs no further option: the access profile is
  `local`, your own vLLM server, unless `--vllm_profile hosted` is given.
- An unregistered name without a prefix has no provider route and is rejected
  by the bare harness. An unknown prefix is also rejected; use
  `litellm/<provider>/<model>` when LiteLLM owns that provider route.

LiteLLM is a client-side translation library in the evaluation process, not a
separate hosted inference service. These two commands therefore contact the
same named provider through deliberately different client implementations:

```bash
export MULTIVERSE_DATASET=hf://datasets/google/MultiVerse@v1.1.0/data/ST

# Native OpenAI SDK and Responses API.
uv run multiverse eval --input "$MULTIVERSE_DATASET" \
  --action_model openai/gpt-5.6-sol --eval_name openai-native

# Explicit LiteLLM transport.
uv run multiverse eval --input "$MULTIVERSE_DATASET" \
  --action_model litellm/openai/gpt-5.6-sol --eval_name openai-litellm
```

A vLLM model has one of two access profiles, selected with `--vllm_profile`:

- `local` is the default. The endpoint is a vLLM server that you run, on this
  machine or on another one. `--vllm_host` and `--vllm_port` give its address,
  `http://HOST:PORT/v1`; their defaults are `127.0.0.1` and `8777`. Set
  `LOCAL_VLLM_API_KEY` only when the server was started with `--api-key`.
- `hosted` is the managed, attested deployment. It is used only when
  `--vllm_profile hosted` is given, and its endpoint, `HOSTED_VLLM_API_BASE`,
  has no default.

A run records the profile. The address of your own server is not part of what
identifies a run, so an evaluation that is continued against the server at a
new address keeps its finished cases. `--vllm_profile` without a vLLM model in
the run is an error.

```bash
# On the GPU machine (or this one): serve the model on the default port.
vllm serve thinkingmachines/Inkling-2-Mini --host 127.0.0.1 --port 8777 \
  --served-model-name inkling-2-mini --max-model-len 262144 \
  --enable-auto-tool-choice --tool-call-parser inkling \
  --reasoning-parser inkling

# On the evaluation machine: no profile and no address are needed.
uv run multiverse eval --action_model vllm/inkling-2-mini --eval_name inkling-2-mini
```

`vllm/<served-name>` names the model by the name the server serves it under,
here the model of the
[README's walkthrough](../README.md#evaluating-a-model-of-your-own), and needs
no model file.

`uv run multiverse vllm_commands <alias>` prints these commands for a model
file with a `deployment` section, for a server on another machine when
`--vllm_host` names it. It starts nothing. See the [model configuration
guide](model-configuration.md#vllm-models-in-the-same-directory). The [vLLM
guide](../tools/vllm/README.md) walks through serving a model yourself and
evaluating it. For the attested deployment, see [Secured vLLM
deployment](../tools/vllm/secured-deployment.md).

The native-client rule above applies to the bare harness, user simulator
models, and verifier models, which use MultiVerse's model factory. End-user
harnesses (`opencode`, `openclaw`, `openhands`, and `hermes`) own their model
routing and do not use the client selection of the bare harness.

Provider credentials are read from the matching environment variable, such as
`OPENAI_API_KEY` for both native `openai/...` and explicit
`litellm/openai/...`. Put the variable in `.env` or the shell. A custom
LiteLLM endpoint should declare an explicit `api_base_env` entry rather than
relying on an unrelated provider's endpoint.

## Adding a model

Most models need no file: name the model as `provider/model`. A model needs a
JSON file only when you serve it yourself, when its provider does not accept
the default settings, or when it runs under OpenCode; see the
[configurations folder](../multiverse/model_registry/configs/README.md). To evaluate
a model that you serve with vLLM, see the [vLLM guide](../tools/vllm/README.md).
