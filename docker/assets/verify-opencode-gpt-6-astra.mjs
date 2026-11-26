// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import assert from "node:assert/strict"
import { createOpenAI } from "@ai-sdk/openai"
import { ProviderTransform } from "./src/provider/transform.ts"

const model = {
  id: "openai/gpt-policy-probe", providerID: "openai",
  api: { id: "gpt-policy-probe", npm: "@ai-sdk/openai" },
  capabilities: { reasoning: true },
  limit: { context: 1050000, input: 922000, output: 128000 },
}
// Helper/SDK boundary only. The native CodexAuthPlugin removes this cap for
// providerID=openai before sending real session requests.
assert.equal(ProviderTransform.maxOutputTokens(model), 32000)
assert.deepEqual(Object.keys(ProviderTransform.variants(model)), ["low", "medium", "high", "xhigh", "max"])
const small = ProviderTransform.smallOptions(model)
// The helper returns LOW; the native session later merges model options, so
// the selected model's configured HIGH wins. This probe does not exercise that merge.
assert.deepEqual(small, { store: false, forceReasoning: true, reasoningEffort: "low" })
const requests = []
const provider = createOpenAI({
  apiKey: "offline-build-only",
  fetch: async (url, init) => {
    assert.ok(String(url).endsWith("/responses"))
    requests.push(JSON.parse(String(init.body)))
    return new Response(JSON.stringify({
      id: "resp_test", created_at: 0, model: "gpt-policy-probe", status: "completed",
      output: [
        { type: "function_call", id: "fc_one", call_id: "call_one", name: "lookup", arguments: '{"key":"A"}', status: "completed" },
        { type: "function_call", id: "fc_two", call_id: "call_two", name: "lookup", arguments: '{"key":"B"}', status: "completed" },
      ],
      usage: { input_tokens: 10, output_tokens: 10, total_tokens: 20 },
    }), { headers: { "Content-Type": "application/json" } })
  },
})
const prompt = [{ role: "user", content: [{ type: "text", text: "Look up A and B" }] }]
for (const options of [
  { forceReasoning: true, reasoningEffort: "high", reasoningSummary: "auto", store: false, include: ["reasoning.encrypted_content"] },
  small,
]) {
  const result = await provider.responses("gpt-policy-probe").doGenerate({
    prompt, maxOutputTokens: 32000, temperature: 1, topP: 0.9,
    providerOptions: { openai: options },
  })
  const request = requests.at(-1)
  assert.equal(request.reasoning.effort, options.reasoningEffort)
  assert.equal(request.max_output_tokens, 32000)
  assert.equal(request.store, false)
  assert.ok(request.include.includes("reasoning.encrypted_content"))
  for (const key of ["temperature", "top_p", "top_logprobs", "prompt_cache_retention"]) assert.ok(!(key in request))
  const calls = result.content.filter(p => p.type === "tool-call")
  assert.deepEqual(calls.map(p => p.toolCallId), ["call_one", "call_two"])
}
console.log("OpenCode synthetic OpenAI SDK boundary: Responses routing, explicit reasoning/output parameters, sampling omission, and parallel call IDs passed; native session merging/plugins are outside this probe")
