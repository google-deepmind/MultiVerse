# LLM clients

Direct provider clients used by the core agents, built on each provider's own SDK:

- `anthropic_client.py` (`AnthropicClient`), `gemini_client.py` (`GeminiClient`, via `google.genai` in `gemini_worker.py`), `openai_client.py` (`OpenAIClient`)
- `openrouter_client.py` (`OpenRouterClient`) and `litellm_client.py` (`LiteLLMClient`, also used for vLLM), sharing `chat_completions.py`
- `messages.py`: `SystemMessage`, `HumanMessage`, `AIMessage`, `ToolMessage`

Every client subclasses `BaseLLMClient` (`base.py`) and implements `invoke(messages)` and `bind_tools(tools)`. Do not construct clients directly; call `ModelFactory.get_llm(model_name)` in `multiverse/models/model_factory.py`, which resolves the model configuration and picks the client.

A provider LiteLLM already supports needs no new client: use `litellm/<provider>/<model>`. To add a native provider:

1. Add `<provider>_client.py` with a `BaseLLMClient` subclass (mix in `RotatingKeyMixin` from `key_rotation.py` for API-key rotation).
2. Add the provider to `PROVIDER_API_KEY_ENVS` and `_NATIVE_PROVIDER_PREFIXES` in `multiverse/models/model_config.py`, and add a `case` in `ModelFactory._create_llm` plus the class in `LLMType`.
3. Register models for it as described in the [model configuration guide](../models/configs/README.md).
