# Model configurations

Most models need no file here. Name the model as `provider/model`, for example
`--action_model openai/gpt-6-luna`, and it runs with the default settings.

| In this folder | What it is |
| --- | --- |
| [`_default.json`](_default.json) | The default settings of every model of OpenAI, Anthropic, Google, and OpenRouter: reasoning on at effort high, temperature 1.0, no output cap. |
| [`_vllm_default.json`](_vllm_default.json) | The default settings of a model that you serve yourself with vLLM. |
| [`examples/`](examples/) | A file to copy for each of the cases below. |
| The other files | The models that the harness integrations have been run with. Each states only what differs from the defaults. |

## When a model needs a file

Only in these three cases. The file states what the defaults cannot know, and
nothing else.

| Case | What the file states | File to copy |
| --- | --- | --- |
| You serve the model yourself with vLLM. | The repository, the context length, and the parsers of the server. | [`vllm-self-hosted.json`](examples/vllm-self-hosted.json), or [`vllm.json`](examples/vllm.json) for a deployment of the secured controller |
| The provider does not accept the default settings. `multiverse eval` finds this out with one request before it builds anything, and prints the provider's answer. | What the answer asks for: no reasoning setting, or a token budget for a Claude model of the older format. | [`openai-standard.json`](examples/openai-standard.json), [`anthropic-standard.json`](examples/anthropic-standard.json), [`anthropic-manual.json`](examples/anthropic-manual.json) |
| The model runs under OpenCode. | The context window and the output limit, which OpenCode reads from its model catalog. | [`openai-responses.json`](examples/openai-responses.json), [`anthropic-adaptive.json`](examples/anthropic-adaptive.json), [`google.json`](examples/google.json), [`openrouter.json`](examples/openrouter.json) |

A provider that rejects only the temperature needs no file: the run then sends
none.

## A model that you serve yourself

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

`alias` is the name for `--action_model`, and `name` is the name that the
server serves the model under. The context window is `max_model_len`, and the
model reasons when the file names a `reasoning_parser`. Save the file in this
folder, check it with
`uv run python tools/validate_model_config.py --file <path>`, and print its
server command with `uv run multiverse vllm_commands inkling_2_mini`.

## Everything else

The [model configuration reference](../../../docs/model-configuration.md)
lists every field that a file can state.
