# Model providers

Everything that sends a request to a model provider. Which models exist and the settings each one runs with are in [`multiverse/model_registry/`](../model_registry/). This package imports the registry; the registry does not import this package.

Clients used by the bare harness, the user simulator and the verifiers, built on each provider's own SDK:

- `anthropic_client.py` (`AnthropicClient`), `gemini_client.py` (`GeminiClient`, via `google.genai` in `gemini_worker.py`), `openai_client.py` (`OpenAIClient`)
- `openrouter_client.py` (`OpenRouterClient`) and `litellm_client.py` (`LiteLLMClient`, also used for vLLM), sharing `chat_completions.py`
- `messages.py`: `SystemMessage`, `HumanMessage`, `AIMessage`, `ToolMessage`

Every client subclasses `BaseLLMClient` (`base.py`) and implements `invoke(messages)` and `bind_tools(tools)`. Do not construct clients directly; call `ModelFactory.get_llm(model_name)` in `model_factory.py`, which resolves the model configuration and picks the client.

Other modules:

- `default_settings_check.py`: the check request that `multiverse eval` sends for a model without a configuration file
- `provider_capacity.py`, `provider_proxy.py`, `google_capacity.py`: the limit on concurrent requests to one provider, for the clients and for harness calls
- `key_rotation.py`: API-key rotation for the clients

A provider LiteLLM already supports needs no new client: use `litellm/<provider>/<model>`. To add a native provider:

1. Add `<provider>_client.py` with a `BaseLLMClient` subclass (mix in `RotatingKeyMixin` from `key_rotation.py` for API-key rotation).
2. Add the provider to `PROVIDER_API_KEY_ENVS` and `_NATIVE_PROVIDER_PREFIXES` in `multiverse/model_registry/model_config.py`, and add a `case` in `ModelFactory._create_llm` plus the class in `LLMType`.
3. Register models for it as described in the [model configuration guide](../model_registry/configs/README.md).
