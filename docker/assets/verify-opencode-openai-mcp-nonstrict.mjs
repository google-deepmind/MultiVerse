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

// The source anchor proves the provider-specific MCP path survived upstream
// changes; the SDK capture below proves its strict:false reaches Responses.
const source = await Bun.file("src/session/prompt.ts").text()
const anchor = 'tools[key] = input.model.api.npm === "@ai-sdk/openai" ? { ...item, strict: false } : item'
assert.equal(source.split(anchor).length, 2, "OpenCode MCP strictness patch drifted")

async function capture(strict) {
  let request
  const provider = createOpenAI({
    apiKey: "offline-build-only",
    fetch: async (url, init) => {
      assert.ok(String(url).endsWith("/responses"))
      request = JSON.parse(String(init.body))
      throw new Error("request captured")
    },
  })
  const mcp = {
    type: "function",
    name: "multiverse_fixture",
    description: "MCP build fixture",
    inputSchema: { type: "object", properties: { value: { type: "string" } } },
    ...(strict === undefined ? {} : { strict }),
  }
  try {
    await provider.responses("gpt-policy-probe").doGenerate({
      prompt: [{ role: "user", content: [{ type: "text", text: "Build fixture" }] }],
      tools: [mcp],
      maxOutputTokens: 1000,
    })
  } catch (error) {
    if (!request) throw error
  }
  assert.ok(request)
  return request.tools.find((tool) => tool.name === "multiverse_fixture")
}

const omitted = await capture(undefined)
const nonstrict = await capture(false)
assert.ok(omitted)
assert.ok(nonstrict)
assert.ok(!Object.hasOwn(omitted, "strict"))
assert.equal(nonstrict.strict, false)
assert.deepEqual(nonstrict.parameters, omitted.parameters)
console.log("[anchor] OpenAI MCP function tools send strict:false without changing parameters")
