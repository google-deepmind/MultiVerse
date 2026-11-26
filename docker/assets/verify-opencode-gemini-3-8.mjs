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
import { readFileSync } from "node:fs"
import { createGoogleGenerativeAI, VERSION } from "@ai-sdk/google"
import { createOpenAICompatible } from "@ai-sdk/openai-compatible"
import { ProviderTransform } from "./src/provider/transform.ts"

assert.equal(VERSION, "3.0.63")

// Synthetic policy rows exercise the reader without duplicating the registry.
const POLICY = JSON.parse(readFileSync("/tmp/multiverse-model-policy.json", "utf8"))
assert.equal(POLICY.version, 1)
// OpenCode's default ladder for the Gemini 3 family; a model that dropped a
// rung declares the narrower ladder as thinkingEfforts on its registration.
const DEFAULT_GEMINI_3_EFFORTS = ["minimal", "low", "medium", "high"]
const UNDER_TEST = Object.entries(POLICY.models)
  .filter(([, entry]) => entry.provider === "google" && entry.supportsSampling === false)
assert.ok(UNDER_TEST.length > 0, "no synthetic no-sampling Google model in the build policy")
const makeModel = (id) => ({
  id: `google/${id}`,
  providerID: "google",
  api: { id, npm: "@ai-sdk/google" },
  capabilities: { reasoning: true },
  limit: { context: 1048576, output: 65536 },
})
const vllmId = "qwen3-policy-probe"
const vllm = {
  ...makeModel(vllmId),
  id: `vllm/${vllmId}`,
  providerID: "vllm",
  api: { id: vllmId, npm: "@ai-sdk/openai-compatible" },
}
assert.equal(POLICY.models[vllmId].defaultTemperature, 0)
assert.equal(ProviderTransform.temperature(vllm), 0)
const vllmRequests = []
const vllmProvider = createOpenAICompatible({
  baseURL: "http://127.0.0.1:1/v1",
  name: "vllm",
  apiKey: "build-attestation-only",
  fetch: async (_url, options) => {
    vllmRequests.push(JSON.parse(String(options.body)))
    throw new Error("request captured")
  },
})
try {
  await vllmProvider.chatModel(vllmId).doGenerate({
    prompt: [{ role: "user", content: [{ type: "text", text: "build attestation" }] }],
    temperature: ProviderTransform.temperature(vllm),
  })
} catch (error) {
  if (!vllmRequests.length) throw error
}
assert.equal(vllmRequests.length, 1)
assert.equal(vllmRequests[0].temperature, 0)
for (const [modelId, policy] of UNDER_TEST) {
const efforts = policy.thinkingEfforts ?? DEFAULT_GEMINI_3_EFFORTS
const selected = makeModel(modelId)
assert.equal(ProviderTransform.temperature(selected), undefined)
assert.equal(ProviderTransform.topP(selected), undefined)
assert.equal(ProviderTransform.topK(selected), undefined)
assert.equal(ProviderTransform.maxOutputTokens(selected), 32000)
assert.deepEqual(ProviderTransform.smallOptions(selected), {
  thinkingConfig: { thinkingLevel: efforts[0] },
})
assert.deepEqual(Object.keys(ProviderTransform.variants(selected)), efforts)
// A model the policy does not describe keeps OpenCode's own sampling defaults.
const previous = makeModel("gemini-3-flash-default-policy-probe")
assert.equal(POLICY.models["gemini-3-flash-default-policy-probe"], undefined)
assert.equal(ProviderTransform.temperature(previous), 1)
assert.equal(ProviderTransform.topP(previous), 0.95)
assert.equal(ProviderTransform.topK(previous), 64)

console.log(`OpenCode ${modelId}: sampling and effort ladder [${efforts.join(", ")}] passed`)
}

// IDs are a response property, independent of the model catalog/policy. Cover
// known and unknown models, missing IDs, and parallel calls sharing a name.
for (const modelId of [UNDER_TEST[0][0], "gemini-3-flash-default-policy-probe"]) {
for (const ids of [["provider-one", "provider-two"], [undefined, undefined], ["provider-one", undefined]]) {
  const response = {
    candidates: [{
      content: { role: "model", parts: ids.map((id, index) => ({
        functionCall: { ...(id ? { id } : {}), name: "lookup", args: { key: index } },
        ...(index === 0 ? { thoughtSignature: "signed-one" } : {}),
      })) },
      finishReason: "STOP",
    }],
    usageMetadata: { promptTokenCount: 8, candidatesTokenCount: 4, totalTokenCount: 12 },
  }
  const prompt = [{ role: "user", content: [{ type: "text", text: "Look up both values." }] }]
  const replayPrompt = (calls) => [...prompt,
    { role: "assistant", content: calls.map((part) => ({
      type: "tool-call", toolCallId: part.toolCallId, toolName: part.toolName,
      input: JSON.parse(part.input), providerOptions: part.providerMetadata,
    })) },
    { role: "tool", content: calls.map((part, index) => ({
      type: "tool-result", toolCallId: part.toolCallId, toolName: part.toolName,
      output: index === 0 ? { type: "json", value: { found: "A" } }
        : { type: "content", value: [{ type: "text", text: "B found" }] },
    })) },
  ]
  for (const streaming of [false, true]) {
    const requests = []
    const provider = createGoogleGenerativeAI({
      apiKey: "build-attestation-only",
      fetch: async (_url, init) => {
        requests.push(JSON.parse(String(init.body)))
        return streaming
          ? new Response(`data: ${JSON.stringify(response)}\n\n`, { headers: { "Content-Type": "text/event-stream" } })
          : new Response(JSON.stringify(response), { headers: { "Content-Type": "application/json" } })
      },
    })
    const generate = async (prompt) => {
      const selected = makeModel(modelId)
      const request = {
        prompt, maxOutputTokens: ProviderTransform.maxOutputTokens(selected),
        temperature: ProviderTransform.temperature(selected),
        topP: ProviderTransform.topP(selected), topK: ProviderTransform.topK(selected),
        providerOptions: { google: { thinkingConfig: { thinkingLevel: "high", includeThoughts: true } } },
      }
      if (!streaming) return (await provider(modelId).doGenerate(request)).content.filter(p => p.type === "tool-call")
      const result = await provider(modelId).doStream(request)
      const calls = []
      for await (const part of result.stream) {
        if (part.type === "error") throw part.error
        if (part.type === "tool-call") calls.push(part)
      }
      return calls
    }
    const calls = await generate(prompt)
    assert.deepEqual(requests[0].generationConfig, {
      maxOutputTokens: 32000,
      thinkingConfig: { thinkingLevel: "high", includeThoughts: true },
      ...(POLICY.models[modelId]?.supportsSampling === false ? {} : { temperature: 1, topP: 0.95, topK: 64 }),
    })
    assert.equal(calls.length, 2)
    assert.notEqual(calls[0].toolCallId, calls[1].toolCallId)
    assert.deepEqual(calls.map(p => p.providerMetadata?.google?.functionCallId), ids)
    assert.equal(calls[0].providerMetadata.google.thoughtSignature, "signed-one")
    const again = await generate(replayPrompt(calls))
    const parts = requests[1].contents.flatMap(message => message.parts)
    const wireCalls = parts.filter(p => p.functionCall).map(p => p.functionCall)
    const wireResults = parts.filter(p => p.functionResponse).map(p => p.functionResponse)
    assert.deepEqual(wireCalls.map(p => p.id), ids)
    assert.deepEqual(wireResults.map(p => p.id), ids)
    assert.deepEqual(wireResults.map(p => p.name), ["lookup", "lookup"])
    // Absence is preserved: no locally generated fallback ID reaches Google.
    for (const [index, id] of ids.entries()) {
      assert.equal(Object.hasOwn(wireCalls[index], "id"), Boolean(id))
      assert.equal(Object.hasOwn(wireResults[index], "id"), Boolean(id))
    }
    assert.equal(parts.find(p => p.functionCall).thoughtSignature, "signed-one")
    assert.notEqual(again[0].toolCallId, calls[0].toolCallId)
  }
}
console.log(`OpenCode ${modelId}: provider IDs, absent IDs, mixed parallel calls, signatures and replay pass for streaming and non-streaming`)
}
