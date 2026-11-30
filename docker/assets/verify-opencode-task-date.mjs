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
import { Effect, Layer } from "effect"
import { InstanceRef } from "./src/effect/instance-ref.ts"
import { SystemPrompt } from "./src/session/system.ts"
import { Skill } from "./src/skill/index.ts"

// Exercise the native environment prompt, not a second implementation of it.
const layer = SystemPrompt.layer.pipe(Layer.provide(Layer.succeed(
  Skill.Service,
  Skill.Service.of({
    get: () => Effect.succeed(undefined),
    all: () => Effect.succeed([]),
    dirs: () => Effect.succeed([]),
    available: () => Effect.succeed([]),
  }),
)))
const model = { providerID: "openai", api: { id: "gpt-6-astra" } }
const context = { directory: "/workspace", worktree: "/workspace", project: { vcs: "git" } }
async function environment() {
  return Effect.runPromise(Effect.gen(function* () {
    const prompt = yield* SystemPrompt.Service
    return (yield* prompt.environment(model)).join("\n")
  }).pipe(Effect.provide(layer), Effect.provideService(InstanceRef, context)))
}

const previous = process.env.MULTIVERSE_OPENCODE_TASK_DATE
try {
  delete process.env.MULTIVERSE_OPENCODE_TASK_DATE
  const before = await environment()
  const currentDate = new Date().toDateString()
  assert.ok(before.includes(`Today's date: ${currentDate}`))
  const realNow = Date.now()
  process.env.MULTIVERSE_OPENCODE_TASK_DATE = "Thu Mar 19 2026"
  const patched = await environment()
  assert.equal(patched, before.replace(`Today's date: ${currentDate}`, "Today's date: Thu Mar 19 2026"))
  assert.ok(Date.now() >= realNow && Date.now() - realNow < 10000)
  assert.equal(new Date().toDateString(), currentDate)
  process.env.MULTIVERSE_OPENCODE_TASK_DATE = "Fri Dec 31 2027"
  assert.ok((await environment()).includes("Today's date: Fri Dec 31 2027"))
  process.env.MULTIVERSE_OPENCODE_TASK_DATE = ""
  assert.equal(await environment(), before)
} finally {
  if (previous === undefined) delete process.env.MULTIVERSE_OPENCODE_TASK_DATE
  else process.env.MULTIVERSE_OPENCODE_TASK_DATE = previous
}
console.log("OpenCode task date: native prompt override, isolation, empty fallback, and real operational clock passed")
