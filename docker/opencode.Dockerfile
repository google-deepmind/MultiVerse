# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Build the benchmark's narrowly patched OpenCode 1.14.48 binary from an
# attested upstream revision and digest-pinned base image. The apk and package
# registries remain external inputs that can change independently of these
# source and image attestations.
FROM oven/bun@sha256:4de475389889577f346c636f956b42a5c31501b654664e9ae5726f94d7bb5349 AS builder

RUN apk add --no-cache git python3 make g++
WORKDIR /src/opencode

ENV OPENCODE_SOURCE_REV=4d8ac17c263c0e58fb99c25cc636684dffb45a50 \
    OPENCODE_VERSION=1.14.48 \
    OPENCODE_CHANNEL=latest

RUN git init . \
    && git remote add origin https://github.com/anomalyco/opencode.git \
    && git fetch --depth=1 origin "${OPENCODE_SOURCE_REV}" \
    && git checkout --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${OPENCODE_SOURCE_REV}"

COPY patches/opencode/opencode-stream-http-status.patch /tmp/opencode-stream-http-status.patch
COPY patches/opencode/opencode-exact-build-target.patch /tmp/opencode-exact-build-target.patch
COPY patches/opencode/opencode-mcp-transport-outcome.patch /tmp/opencode-mcp-transport-outcome.patch
COPY patches/opencode/opencode-bounded-retry-terminal.patch /tmp/opencode-bounded-retry-terminal.patch
COPY patches/opencode/opencode-terminal-finish-evidence.patch /tmp/opencode-terminal-finish-evidence.patch
COPY patches/opencode/opencode-raw-finish-evidence.patch /tmp/opencode-raw-finish-evidence.patch
COPY patches/opencode/opencode-gemini-3-8-flash.patch /tmp/opencode-gemini-3-8-flash.patch
COPY patches/opencode/opencode-gpt-6-astra.patch /tmp/opencode-gpt-6-astra.patch
COPY patches/opencode/opencode-openai-mcp-nonstrict.patch /tmp/opencode-openai-mcp-nonstrict.patch
RUN test "$(sha256sum /tmp/opencode-stream-http-status.patch | cut -d ' ' -f 1)" = \
      "20ca5b0995a990bb9346bc24de84e5f3204692e997e0fd5ccd19abbd31675e13" \
    && test "$(sha256sum /tmp/opencode-exact-build-target.patch | cut -d ' ' -f 1)" = \
      "48fb8dcde71bb89eff01ff406154f38aa99529b666da11c711d4a52bd8d6390d" \
    && test "$(sha256sum /tmp/opencode-mcp-transport-outcome.patch | cut -d ' ' -f 1)" = \
      "19fc2c0fd148d480f0ff308dc1a2c9f095207af2e70000c5996815580cb7019f" \
    && test "$(sha256sum /tmp/opencode-bounded-retry-terminal.patch | cut -d ' ' -f 1)" = \
      "9ecd958f35312ec80e7e14c9aa1b23c7470554a566bd97de7a6f037fc5de9ef7" \
    && test "$(sha256sum /tmp/opencode-terminal-finish-evidence.patch | cut -d ' ' -f 1)" = \
      "1bcb2b6b2e534ec0c7e4d63db1ac89773879bed28c3abd6a315507f437af8e61" \
    && test "$(sha256sum /tmp/opencode-raw-finish-evidence.patch | cut -d ' ' -f 1)" = \
      "657c707094ce726510efc0b64d9ce79ab6477286bd02ca78879846837103157e" \
    && test "$(sha256sum /tmp/opencode-gemini-3-8-flash.patch | cut -d ' ' -f 1)" = \
      "3ef75f51f3ec8e630666f9998ca88426f578c1a6a4cb0dd94f9107df0f25c404" \
    && git apply --check --unidiff-zero /tmp/opencode-stream-http-status.patch \
    && git apply --unidiff-zero /tmp/opencode-stream-http-status.patch \
    && git apply --check --unidiff-zero /tmp/opencode-exact-build-target.patch \
    && git apply --unidiff-zero /tmp/opencode-exact-build-target.patch \
    && git apply --check --unidiff-zero /tmp/opencode-mcp-transport-outcome.patch \
    && git apply --unidiff-zero /tmp/opencode-mcp-transport-outcome.patch \
    && git apply --check --unidiff-zero /tmp/opencode-bounded-retry-terminal.patch \
    && git apply --unidiff-zero /tmp/opencode-bounded-retry-terminal.patch \
    && git apply --check --unidiff-zero /tmp/opencode-terminal-finish-evidence.patch \
    && git apply --unidiff-zero /tmp/opencode-terminal-finish-evidence.patch \
    && git apply --check --unidiff-zero /tmp/opencode-raw-finish-evidence.patch \
    && git apply --unidiff-zero /tmp/opencode-raw-finish-evidence.patch \
    && git apply --check /tmp/opencode-gemini-3-8-flash.patch \
    && git apply /tmp/opencode-gemini-3-8-flash.patch \
    && test "$(sha256sum /tmp/opencode-gpt-6-astra.patch | cut -d ' ' -f 1)" = \
      "d205013e7fc9e2d307a61eda51aa8c920a3f56d26ae4b22401648a5ab0fe4240" \
    && git apply --check /tmp/opencode-gpt-6-astra.patch \
    && git apply /tmp/opencode-gpt-6-astra.patch \
    && test "$(sha256sum /tmp/opencode-openai-mcp-nonstrict.patch | cut -d ' ' -f 1)" = \
      "d2b81c0a9a2b22a260637ab9d9fbe94a3a0cf5872b27a2a8a7702a7f13d163a5" \
    && git apply --check /tmp/opencode-openai-mcp-nonstrict.patch \
    && git apply /tmp/opencode-openai-mcp-nonstrict.patch \
    && git diff --check

# Fixed offline request fixtures apply only during this build stage.
COPY assets/fixtures/model-policy.json /tmp/multiverse-build-policy.json
SHELL ["/bin/sh", "-c", "export MULTIVERSE_MODEL_POLICY=\"$(cat /tmp/multiverse-build-policy.json)\"; exec /bin/sh -c \"$1\"", "sh"]
COPY assets/fixtures/model-policy.json /tmp/multiverse-model-policy.json

# Gemini marks a reply malformed even when it also carries valid tool calls.
# Let those calls proceed as tool use, as in every harness; a malformed reply
# without tool calls keeps its scored terminal error.
COPY patches/opencode/opencode-malformed-tool-calls.patch /tmp/opencode-malformed-tool-calls.patch
RUN test "$(sha256sum /tmp/opencode-malformed-tool-calls.patch | cut -d ' ' -f 1)" = \
      "846208bd62b479b2a4685b2646b5694457ab3ca8805cb44242f542806aa87696" \
    && git apply --check /tmp/opencode-malformed-tool-calls.patch \
    && git apply /tmp/opencode-malformed-tool-calls.patch \
    && git diff --check

# The v1.14.48 lockfile is not accepted by Bun's frozen-mode platform
# normalization even with its declared Bun 1.3.13. --no-save still consumes
# the checked-in exact lock but cannot rewrite it; the digest assertions prove
# dependency setup and the build left that source input untouched.
RUN test "$(sha256sum bun.lock | cut -d ' ' -f 1)" = \
      "b417d6c46dec80c920afa2f8c91e2395a8984a6a7dffd331e5f4dacc6f7bd456" \
    && bun install --no-save \
    && test "$(sha256sum bun.lock | cut -d ' ' -f 1)" = \
      "b417d6c46dec80c920afa2f8c91e2395a8984a6a7dffd331e5f4dacc6f7bd456"

COPY assets/verify-opencode-openai-mcp-nonstrict.mjs /tmp/verify-opencode-openai-mcp-nonstrict.mjs
RUN cd packages/opencode \
    && test "$(bun -p 'require("@ai-sdk/openai/package.json").version')" = "3.0.53" \
    && bun - < /tmp/verify-opencode-openai-mcp-nonstrict.mjs

# The pinned Google SDK drops provider-issued function-call IDs. Keep them in
# metadata whenever the provider supplies one, then restore matching
# call/response IDs when replaying history. Internal OpenCode call IDs remain
# unique.
COPY patches/opencode/opencode-google-function-call-ids.patch /tmp/opencode-google-function-call-ids.patch
COPY assets/verify-opencode-gemini-3-8.mjs /tmp/verify-opencode-gemini-3-8.mjs
RUN cd packages/opencode \
    && test "$(bun -p 'require("@ai-sdk/google/package.json").version')" = "3.0.63" \
    && test "$(sha256sum /tmp/opencode-google-function-call-ids.patch | cut -d ' ' -f 1)" = \
      "b8d345551b9facc72b79cfefd3e261e76b15b142c53e425eebb1dd23007f0217" \
    && opencode_google_sdk="$(bun -p 'require("path").dirname(require.resolve("@ai-sdk/google/package.json"))')" \
    && mkdir /tmp/multiverse-google-sdk \
    && cp -a "${opencode_google_sdk}/." /tmp/multiverse-google-sdk/ \
    && (cd /tmp/multiverse-google-sdk \
      && git apply --check /tmp/opencode-google-function-call-ids.patch \
      && git apply /tmp/opencode-google-function-call-ids.patch \
      && bun build ./src/google-provider.ts --target=node --packages=external \
        --format=esm --define '__PACKAGE_VERSION__="3.0.63"' --outfile=dist/index.mjs \
      && bun build ./src/google-provider.ts --target=node --packages=external \
        --format=cjs --define '__PACKAGE_VERSION__="3.0.63"' --outfile=dist/index.js) \
    && cp /tmp/multiverse-google-sdk/dist/index.mjs /tmp/multiverse-google-sdk/dist/index.js \
      "${opencode_google_sdk}/dist/" \
    && env -u MULTIVERSE_MODEL_POLICY bun -e 'import { VERSION } from "@ai-sdk/google"; if (VERSION !== "3.0.63") throw new Error("SDK version mismatch")' \
    && bun - < /tmp/verify-opencode-gemini-3-8.mjs \
    && rm /tmp/multiverse-model-policy.json

COPY assets/verify-opencode-gpt-6-astra.mjs /tmp/verify-opencode-gpt-6-astra.mjs
RUN cd packages/opencode && bun - < /tmp/verify-opencode-gpt-6-astra.mjs

# Only the model-visible calendar date is simulated. Native timers and
# bookkeeping continue to use the real clock.
COPY patches/opencode/opencode-task-date.patch /tmp/opencode-task-date.patch
COPY assets/verify-opencode-task-date.mjs /tmp/verify-opencode-task-date.mjs
RUN test "$(sha256sum /tmp/opencode-task-date.patch | cut -d ' ' -f 1)" = \
      "b39adc58697042dbcfc3df4a5df87b01dfc286a3ef3f89610a9b92ab40cccf6f" \
    && git apply --check /tmp/opencode-task-date.patch \
    && git apply /tmp/opencode-task-date.patch \
    && cd packages/opencode && bun - < /tmp/verify-opencode-task-date.mjs

# MultiVerse writes this pinned OpenCode provider's options verbatim. Anchor
# that source contract, then capture the exact @ai-sdk/anthropic 3.0.71 request
# bodies so camelCase config drift cannot silently disable thinking or summaries.
RUN cd packages/opencode && bun - <<'JSEOF'
import { createAnthropic, VERSION } from "@ai-sdk/anthropic"

const transformSource = await Bun.file("src/provider/transform.ts").text()
for (const anchor of [
  'model.api.npm === "@ai-sdk/anthropic"',
  "const key = sdkKey(model.api.npm)",
  "return { [key]: options }",
]) {
  if (!transformSource.includes(anchor)) throw new Error(`OpenCode provider-options drift: ${anchor}`)
}
if (VERSION !== "3.0.71") throw new Error(`unexpected @ai-sdk/anthropic ${VERSION}`)

async function capture(modelID, options) {
  let body
  const provider = createAnthropic({
    apiKey: "build-attestation-only",
    fetch: async (_url, init) => {
      body = JSON.parse(String(init?.body))
      throw new Error("request captured")
    },
  })
  try {
    await provider(modelID).doGenerate({
      prompt: [{ role: "user", content: [{ type: "text", text: "build attestation" }] }],
      providerOptions: { anthropic: options },
      maxOutputTokens: 64000,
    })
  } catch (error) {
    if (!body) throw error
  }
  return body
}

for (const family of ["sonnet", "haiku", "opus"]) {
  const options = { thinking: { type: "enabled", budgetTokens: 48000 } }
  if (family === "opus") options.effort = "high"
  const body = await capture(`claude-${family}-4-5-build-attestation`, options)
  const expected = { type: "enabled", budget_tokens: 48000 }
  if (JSON.stringify(body.thinking) !== JSON.stringify(expected)) throw new Error(JSON.stringify(body))
  if (body.max_tokens !== 64000) throw new Error(JSON.stringify(body))
  if (family === "opus") {
    if (body.output_config?.effort !== "high") throw new Error(JSON.stringify(body))
  } else if ("output_config" in body) {
    throw new Error(JSON.stringify(body))
  }
}

const adaptive = await capture("claude-sonnet-4-6", {
  thinking: { type: "adaptive", display: "summarized" },
  effort: "high",
})
if (JSON.stringify(adaptive.thinking) !== JSON.stringify({
  type: "adaptive",
  display: "summarized",
})) throw new Error(JSON.stringify(adaptive))
if (adaptive.output_config?.effort !== "high") throw new Error(JSON.stringify(adaptive))
console.log("[anchor] OpenCode Claude thinking options reach generation-valid provider requests")
JSEOF

# Execute the upstream source-level contracts against the exact patched tree.
# The retry tests prove ten total attempts, exact terminal APIError retention,
# and the 30-second backoff ceiling, including missing and unrelated response
# headers. The processor tests prove both terminal backoff observability and
# stale-error clearing before an active retry.
RUN cd packages/opencode \
    && bun test test/session/retry.test.ts \
      --test-name-pattern="(policy (stops|permits|uses|honors|returns)|caps empty and unrelated response headers)" \
    && bun test test/session/processor-effect.test.ts \
      --test-name-pattern="(persists MultiVerse MCP transport diagnostics|record aborts during retry backoff|do not retain stale errors during an active retry|terminal error finish reasons|raw finish evidence)" \
    && bun test test/mcp/multiverse-transport-error.test.ts \
    && bun test test/provider/transform.test.ts \
      --test-name-pattern="google thinking controls"

# The build-only target flag is anchored to this pinned build script. Build the
# musl artifact that matches Docker's target architecture, then normalize its
# location so the final stage is architecture-independent.
RUN echo '{}' > /tmp/models-dev-api.json
ENV MODELS_DEV_API_JSON=/tmp/models-dev-api.json
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
      amd64) opencode_target="opencode-linux-x64-baseline-musl" ;; \
      arm64) opencode_target="opencode-linux-arm64-musl" ;; \
      *) echo "unsupported OpenCode TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && bun run packages/opencode/script/build.ts \
      --target="${opencode_target}" --skip-install \
    && cp "packages/opencode/dist/${opencode_target}/bin/opencode" \
      /tmp/multiverse-opencode \
    && test "$(sha256sum bun.lock | cut -d ' ' -f 1)" = \
      "b417d6c46dec80c920afa2f8c91e2395a8984a6a7dffd331e5f4dacc6f7bd456"

# Inherit the exact official v1.14.48 runtime rather than recreating it. This
# preserves Alpine, ripgrep, libgcc, libstdc++, environment, workdir, and the
# `opencode` entrypoint; only the executable is replaced.
FROM ghcr.io/anomalyco/opencode@sha256:27dbced5ab6a815631a620e55c49e74d826b399da37f044385453e28df1852ed

COPY --from=builder \
  /tmp/multiverse-opencode \
  /usr/local/bin/opencode

# The launcher supplies a run-owned local catalog. Never refresh it online.
ENV OPENCODE_DISABLE_MODELS_FETCH=true

LABEL multiverse.opencode.upstream-revision="4d8ac17c263c0e58fb99c25cc636684dffb45a50"
LABEL multiverse.opencode.runtime-patch-sha256="20ca5b0995a990bb9346bc24de84e5f3204692e997e0fd5ccd19abbd31675e13"
LABEL multiverse.opencode.build-patch-sha256="48fb8dcde71bb89eff01ff406154f38aa99529b666da11c711d4a52bd8d6390d"
LABEL multiverse.opencode.mcp-transport-patch-sha256="19fc2c0fd148d480f0ff308dc1a2c9f095207af2e70000c5996815580cb7019f"
LABEL multiverse.opencode.retry-terminal-patch-sha256="9ecd958f35312ec80e7e14c9aa1b23c7470554a566bd97de7a6f037fc5de9ef7"
LABEL multiverse.opencode.terminal-finish-evidence-patch-sha256="1bcb2b6b2e534ec0c7e4d63db1ac89773879bed28c3abd6a315507f437af8e61"
LABEL multiverse.opencode.raw-finish-evidence-patch-sha256="657c707094ce726510efc0b64d9ce79ab6477286bd02ca78879846837103157e"
LABEL multiverse.opencode.gemini-3-8-flash-patch-sha256="3ef75f51f3ec8e630666f9998ca88426f578c1a6a4cb0dd94f9107df0f25c404"
LABEL multiverse.opencode.gpt-6-astra-patch-sha256="d205013e7fc9e2d307a61eda51aa8c920a3f56d26ae4b22401648a5ab0fe4240"
LABEL multiverse.opencode.openai-mcp-nonstrict-patch-sha256="d2b81c0a9a2b22a260637ab9d9fbe94a3a0cf5872b27a2a8a7702a7f13d163a5"
LABEL multiverse.opencode.google-function-call-ids-patch-sha256="b8d345551b9facc72b79cfefd3e261e76b15b142c53e425eebb1dd23007f0217"
LABEL multiverse.opencode.malformed-tool-calls-patch-sha256="846208bd62b479b2a4685b2646b5694457ab3ca8805cb44242f542806aa87696"
LABEL multiverse.opencode.task-date-patch-sha256="b39adc58697042dbcfc3df4a5df87b01dfc286a3ef3f89610a9b92ab40cccf6f"

RUN test "$(MULTIVERSE_MODEL_POLICY='{"version":1,"models":{}}' opencode --version)" = "1.14.48" \
    && command -v rg \
    && apk info -e libgcc \
    && apk info -e libstdc++
