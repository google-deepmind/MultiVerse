# syntax=docker/dockerfile:1.7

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

# The scored OpenClaw gateway is a small, auditable fork of upstream v2026.4.20.
# Reconstruct it from an immutable public commit and repository-owned patches,
# then assemble the runtime from the pinned Node image the way upstream's own
# Dockerfile does. Never depend on a developer checkout or a prebuilt image.
ARG NODE_IMAGE="node:24-bookworm@sha256:3a09aa6354567619221ef6c45a5051b671f953f0a1924d1f819ffb236e520e6b"
ARG OPENCLAW_UPSTREAM_REVISION="115f05d5952adeaa8043311c24c4b8a3803481ba"
ARG OPENCLAW_UPSTREAM_TREE="fc4fca6ea02c589281dedfdb3d55aca04cd10bb3"
ARG OPENCLAW_RUNTIME_REVISION="ea5c3043ee157e224633c78542d13e447211e641"
ARG OPENCLAW_RUNTIME_BASE_REVISION="9cec6640fe9d5c31f2f66dc7da57444eb2c47228"
ARG OPENCLAW_RUNTIME_BASE_TREE="994c34f3071f420b38eff5b8599dfac2cf15eb89"
ARG OPENCLAW_RUNTIME_TREE="3a267352b82695b7b4cb193c7506172c6e093aa8"
ARG OPENCLAW_BASE_PATCH_SHA256="e9468d771f1ff0279f08424403bddd204740bf22931ee1f2cbdd3536e19ae453"
ARG OPENCLAW_FORCED_SANDBOX_NO_PYTHON_NODE_PATCH_SHA256="e02475680138b01d903420280a0ced1e975ef5ca18e17466bdbb36456d87ea12"
ARG OPENCLAW_TERMINAL_PATCH_SHA256="57ce772f2d7d2bd8349b03da03239f62a90ee65396b2a4a23e56c0d6e775bf8f"
ARG OPENCLAW_GOOGLE_REASONING_PATCH_SHA256="bfab7acd0ce2c74a33344dee717c129ac76ad94064bdbfa85b78a5ba821fb645"
ARG OPENCLAW_TIMEOUT_GUIDANCE_PATCH_SHA256="0ed45598a5e2f8b08fffcebb4bea1a66a54db3855654ec7cd4256eea03a19bb8"
ARG OPENCLAW_COMPACTION_REASONING_PATCH_SHA256="61fe560fe36504c03b3036bde89d952056bbedef7220db6a51ee648b2b905e49"
ARG OPENCLAW_COMPACTION_ROUTING_PATCH_SHA256="c0b169bb264370e714c2d45cc020190dc7b161a1eb538bab43a52e6e17c6a926"
ARG OPENCLAW_MODEL_CALL_ACCOUNTING_PATCH_SHA256="af4f534bce731b9339d2f314ca3c4a21e30cbb574180657ef2934cfd10c8791d"
ARG OPENCLAW_REGIONAL_OPENAI_STRICT_PATCH_SHA256="af35519e8584189363ffb2f37c9e4b6bac6abaf6378aaa58ea37b50b3c832eca"
ARG OPENCLAW_NO_VERTEX_PROVIDERS_PATCH_SHA256="ed2b8f5c46da785a3e8f2fb844d93eb8441c55e767f2adf4279ff166e38f4750"
ARG OPENCLAW_STRUCTURED_TERMINAL_FIX_PATCH_SHA256="9ce6e4a214726003c2e04aaab5a71cfa88f8471125fd2ac42daf83f53033b1b9"
ARG OPENCLAW_FORCED_SANDBOX_TERMINAL_PATCH_SHA256="2a19715e108a17d5cad05b4b5fdd2c8afffbe3a47dece08c819c64a5c1632811"
ARG OPENCLAW_DRAIN_BEFORE_KILL_PATCH_SHA256="d117853252be1f197acfb84cf2128dafa766966f23ca49bd9d9b63119f4da8c7"
ARG OPENCLAW_TOOL_CALL_IDS_PATCH_SHA256="01f56127151641f59b156f8c6de20f39a1e7e5b3b38a1eec7b5146a4a4c9ee30"
ARG OPENCLAW_BOUNDARY_SIDECAR_PATCH_SHA256="ccaa8615838eb19049db3cb1eb20ab65ec391f1ae38c9dca67cd8c6d0aa9fda8"
ARG OPENCLAW_GEMINI_3_8_FLASH_PATCH_SHA256="725c1199986b0706f24d6fd82c0dfdbe01fa134336891e37e4c2a189fafeff90"
ARG OPENCLAW_RETRY_CONTINUATION_PATCH_SHA256="dfbd7bd53317c5a2b1c5e77d555865b48f88e571c96e36940855edd8b19b7520"
ARG OPENCLAW_COMPACTION_EFFORT_PATCH_SHA256="b5238765d3e271ba95b396561aadab0f2f5c01416d4b0cc695185bdf357088f0"
ARG OPENCLAW_TOOL_CALL_TIMEOUT_PATCH_SHA256="e4bfa42ab78e4c9ecc7d5160ea80229cc3eff67eeae66aea921095c86515d875"
ARG OPENCLAW_MALFORMED_FUNCTION_CALL_PATCH_SHA256="ce654806f2ac450b13da26215c79a9385dcc4b2509a98fd878143ae506b3369e"
ARG OPENCLAW_PI_CODING_AGENT_PATCH_SHA256="ea91e9ecbceae59859672fcdaab155b78792262d11fcdfaa04dbef40cfbb7cf4"
ARG OPENCLAW_PI_AI_ANTHROPIC_SHA256="5672fd2e1384afa7b08109a613bacbea65104f3c2f15f6adf16f50994b705f91"
ARG OPENCLAW_PI_AI_OPENAI_COMPLETIONS_SHA256="a4c6185537ba734afe757a00516c4abde93d1b36b687f89a7cf79a18ef1c9c59"
ARG OPENCLAW_PI_AI_TOOL_CALL_IDS_SHA256="d61a73e04b9e3644f6b1e9fa307bba5e5962185ade764b1c815845ffc8ffd927"
ARG OPENCLAW_GOOGLE_REASONING_FIX_REVISION="b1bdc29d332f4ac91f0c448b8fdf44bd6ba941b1"
ARG OPENCLAW_PACKAGE_SHA256="eeeee70bcac758fb625aa0e20da0f68201f11c33cc20a8c6914a1fc52adee51c"
ARG OPENCLAW_LOCK_SHA256="78b5cf991765f821c5ad81a4e6a57e8ebe53639c1c7082fee05f465e8d675ce2"

FROM ${NODE_IMAGE} AS source
ARG OPENCLAW_UPSTREAM_REVISION
ARG OPENCLAW_UPSTREAM_TREE
ARG OPENCLAW_RUNTIME_REVISION
ARG OPENCLAW_RUNTIME_BASE_TREE
ARG OPENCLAW_RUNTIME_TREE
ARG OPENCLAW_BASE_PATCH_SHA256
ARG OPENCLAW_FORCED_SANDBOX_NO_PYTHON_NODE_PATCH_SHA256
ARG OPENCLAW_TERMINAL_PATCH_SHA256
ARG OPENCLAW_GOOGLE_REASONING_PATCH_SHA256
ARG OPENCLAW_TIMEOUT_GUIDANCE_PATCH_SHA256
ARG OPENCLAW_COMPACTION_REASONING_PATCH_SHA256
ARG OPENCLAW_COMPACTION_ROUTING_PATCH_SHA256
ARG OPENCLAW_MODEL_CALL_ACCOUNTING_PATCH_SHA256
ARG OPENCLAW_REGIONAL_OPENAI_STRICT_PATCH_SHA256
ARG OPENCLAW_NO_VERTEX_PROVIDERS_PATCH_SHA256
ARG OPENCLAW_STRUCTURED_TERMINAL_FIX_PATCH_SHA256
ARG OPENCLAW_FORCED_SANDBOX_TERMINAL_PATCH_SHA256
ARG OPENCLAW_DRAIN_BEFORE_KILL_PATCH_SHA256
ARG OPENCLAW_TOOL_CALL_IDS_PATCH_SHA256
ARG OPENCLAW_BOUNDARY_SIDECAR_PATCH_SHA256
ARG OPENCLAW_GEMINI_3_8_FLASH_PATCH_SHA256
ARG OPENCLAW_RETRY_CONTINUATION_PATCH_SHA256
ARG OPENCLAW_COMPACTION_EFFORT_PATCH_SHA256
ARG OPENCLAW_TOOL_CALL_TIMEOUT_PATCH_SHA256
ARG OPENCLAW_MALFORMED_FUNCTION_CALL_PATCH_SHA256
ARG OPENCLAW_PI_CODING_AGENT_PATCH_SHA256
ARG OPENCLAW_PACKAGE_SHA256
ARG OPENCLAW_LOCK_SHA256
WORKDIR /src
RUN git init \
    && git remote add origin https://github.com/openclaw/openclaw.git \
    && git fetch --depth=1 origin "${OPENCLAW_UPSTREAM_REVISION}" \
    && git checkout --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${OPENCLAW_UPSTREAM_REVISION}" \
    && test "$(git rev-parse HEAD^{tree})" = "${OPENCLAW_UPSTREAM_TREE}"
COPY patches/openclaw/openclaw-runtime-base.patch /tmp/openclaw-runtime-base.patch
COPY patches/openclaw/openclaw-forced-sandbox-no-python-node.patch /tmp/openclaw-forced-sandbox-no-python-node.patch
COPY patches/openclaw/openclaw-terminal-outcomes.patch /tmp/openclaw-terminal.patch
COPY patches/openclaw/openclaw-google-native-reasoning.patch /tmp/openclaw-google-native-reasoning.patch
COPY patches/openclaw/openclaw-timeout-guidance.patch /tmp/openclaw-timeout-guidance.patch
COPY patches/openclaw/openclaw-compaction-reasoning.patch /tmp/openclaw-compaction-reasoning.patch
COPY patches/openclaw/openclaw-compaction-routing.patch /tmp/openclaw-compaction-routing.patch
COPY patches/openclaw/openclaw-model-call-accounting.patch /tmp/openclaw-model-call-accounting.patch
COPY patches/openclaw/openclaw-regional-openai-strict.patch /tmp/openclaw-regional-openai-strict.patch
COPY patches/openclaw/openclaw-no-vertex-providers.patch /tmp/openclaw-no-vertex-providers.patch
COPY patches/openclaw/openclaw-structured-terminal-fix.patch /tmp/openclaw-structured-terminal-fix.patch
COPY patches/openclaw/openclaw-forced-sandbox-terminal.patch /tmp/openclaw-forced-sandbox-terminal.patch
COPY patches/openclaw/openclaw-drain-before-kill.patch /tmp/openclaw-drain-before-kill.patch
COPY patches/openclaw/openclaw-tool-call-ids.patch /tmp/openclaw-tool-call-ids.patch
COPY patches/openclaw/openclaw-boundary-sidecar.patch /tmp/openclaw-boundary-sidecar.patch
COPY patches/openclaw/openclaw-gemini-3-8-flash.patch /tmp/openclaw-gemini-3-8-flash.patch
COPY patches/openclaw/openclaw-retry-continuation.patch /tmp/openclaw-retry-continuation.patch
COPY patches/openclaw/openclaw-compaction-effort.patch /tmp/openclaw-compaction-effort.patch
COPY patches/openclaw/openclaw-tool-call-timeout.patch /tmp/openclaw-tool-call-timeout.patch
COPY patches/openclaw/openclaw-malformed-function-call.patch /tmp/openclaw-malformed-function-call.patch
RUN test "$(sha256sum /tmp/openclaw-runtime-base.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_BASE_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-forced-sandbox-no-python-node.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_FORCED_SANDBOX_NO_PYTHON_NODE_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-terminal.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_TERMINAL_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-google-native-reasoning.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_GOOGLE_REASONING_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-timeout-guidance.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_TIMEOUT_GUIDANCE_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-compaction-reasoning.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_COMPACTION_REASONING_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-compaction-routing.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_COMPACTION_ROUTING_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-model-call-accounting.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_MODEL_CALL_ACCOUNTING_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-regional-openai-strict.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_REGIONAL_OPENAI_STRICT_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-no-vertex-providers.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_NO_VERTEX_PROVIDERS_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-structured-terminal-fix.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_STRUCTURED_TERMINAL_FIX_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-forced-sandbox-terminal.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_FORCED_SANDBOX_TERMINAL_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-drain-before-kill.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_DRAIN_BEFORE_KILL_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-tool-call-ids.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_TOOL_CALL_IDS_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-boundary-sidecar.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_BOUNDARY_SIDECAR_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-gemini-3-8-flash.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_GEMINI_3_8_FLASH_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-retry-continuation.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_RETRY_CONTINUATION_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-compaction-effort.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_COMPACTION_EFFORT_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-tool-call-timeout.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_TOOL_CALL_TIMEOUT_PATCH_SHA256}" \
    && test "$(sha256sum /tmp/openclaw-malformed-function-call.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_MALFORMED_FUNCTION_CALL_PATCH_SHA256}" \
    && git apply --check /tmp/openclaw-runtime-base.patch \
    && git apply /tmp/openclaw-runtime-base.patch \
    && git add -A \
    && test "$(git write-tree)" = "${OPENCLAW_RUNTIME_BASE_TREE}" \
    && git apply --check /tmp/openclaw-forced-sandbox-no-python-node.patch \
    && git apply /tmp/openclaw-forced-sandbox-no-python-node.patch \
    && git apply --check /tmp/openclaw-terminal.patch \
    && git apply /tmp/openclaw-terminal.patch \
    && git apply --check /tmp/openclaw-google-native-reasoning.patch \
    && git apply /tmp/openclaw-google-native-reasoning.patch \
    && git apply --check /tmp/openclaw-timeout-guidance.patch \
    && git apply /tmp/openclaw-timeout-guidance.patch \
    && git apply --check /tmp/openclaw-compaction-reasoning.patch \
    && git apply /tmp/openclaw-compaction-reasoning.patch \
    && git apply --check /tmp/openclaw-model-call-accounting.patch \
    && git apply /tmp/openclaw-model-call-accounting.patch \
    && git apply --unidiff-zero --check /tmp/openclaw-regional-openai-strict.patch \
    && git apply --unidiff-zero /tmp/openclaw-regional-openai-strict.patch \
    && git apply --check /tmp/openclaw-no-vertex-providers.patch \
    && git apply /tmp/openclaw-no-vertex-providers.patch \
    && git apply --check /tmp/openclaw-structured-terminal-fix.patch \
    && git apply /tmp/openclaw-structured-terminal-fix.patch \
    && git apply --check /tmp/openclaw-forced-sandbox-terminal.patch \
    && git apply /tmp/openclaw-forced-sandbox-terminal.patch \
    && git apply --check /tmp/openclaw-drain-before-kill.patch \
    && git apply /tmp/openclaw-drain-before-kill.patch \
    && git apply --check /tmp/openclaw-tool-call-ids.patch \
    && git apply /tmp/openclaw-tool-call-ids.patch \
    && git apply --check /tmp/openclaw-boundary-sidecar.patch \
    && git apply /tmp/openclaw-boundary-sidecar.patch \
    && git apply --check /tmp/openclaw-gemini-3-8-flash.patch \
    && git apply /tmp/openclaw-gemini-3-8-flash.patch \
    && git apply --check /tmp/openclaw-compaction-routing.patch \
    && git apply /tmp/openclaw-compaction-routing.patch \
    && git apply --check /tmp/openclaw-retry-continuation.patch \
    && git apply /tmp/openclaw-retry-continuation.patch \
    && git apply --check /tmp/openclaw-compaction-effort.patch \
    && git apply /tmp/openclaw-compaction-effort.patch \
    && git apply --check /tmp/openclaw-tool-call-timeout.patch \
    && git apply /tmp/openclaw-tool-call-timeout.patch \
    && git apply --check /tmp/openclaw-malformed-function-call.patch \
    && git apply /tmp/openclaw-malformed-function-call.patch \
    && test "$(sha256sum package.json | cut -d' ' -f1)" = \
      "${OPENCLAW_PACKAGE_SHA256}" \
    && test "$(sha256sum pnpm-lock.yaml | cut -d' ' -f1)" = \
      "${OPENCLAW_LOCK_SHA256}" \
    && test "$(sha256sum patches/@mariozechner__pi-coding-agent@0.67.68.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_PI_CODING_AGENT_PATCH_SHA256}" \
    && git add -A \
    && test "$(git write-tree)" = "${OPENCLAW_RUNTIME_TREE}" \
    && test "$(printf '%s\n' \
      'MultiVerse OpenClaw runtime that scores a Gemini malformed function call' \
      | GIT_AUTHOR_NAME=MultiVerse \
        GIT_AUTHOR_EMAIL=multiverse@localhost \
        GIT_AUTHOR_DATE='2026-10-26T00:00:00Z' \
        GIT_COMMITTER_NAME=MultiVerse \
        GIT_COMMITTER_EMAIL=multiverse@localhost \
        GIT_COMMITTER_DATE='2026-10-26T00:00:00Z' \
        git commit-tree "${OPENCLAW_RUNTIME_TREE}" \
          -p "${OPENCLAW_UPSTREAM_REVISION}")" = \
      "${OPENCLAW_RUNTIME_REVISION}" \
    && git checkout --detach "${OPENCLAW_RUNTIME_REVISION}" \
    && test "$(git rev-parse HEAD)" = "${OPENCLAW_RUNTIME_REVISION}" \
    && test "$(git rev-parse HEAD^{tree})" = "${OPENCLAW_RUNTIME_TREE}" \
    && git diff --quiet \
    && ! grep -rq "__MULTIVERSE_MODEL_POLICY__" extensions src/plugin-sdk


FROM ${NODE_IMAGE} AS build
COPY assets/fixtures/model-policy.json /tmp/multiverse-build-policy.json
SHELL ["/bin/sh", "-c", "export MULTIVERSE_MODEL_POLICY=\"$(cat /tmp/multiverse-build-policy.json)\"; exec /bin/sh -c \"$1\"", "sh"]
ARG OPENCLAW_RUNTIME_REVISION
ARG OPENCLAW_PACKAGE_SHA256
ARG OPENCLAW_LOCK_SHA256
ENV SOURCE_DATE_EPOCH=1789084800 \
    GIT_SHA=${OPENCLAW_RUNTIME_REVISION} \
    OPENCLAW_PREFER_PNPM=1
RUN corepack enable \
    && corepack prepare pnpm@10.33.0 --activate \
    && test "$(pnpm --version)" = "10.33.0"
WORKDIR /app
COPY --from=source /src/ ./

# The pnpm store is a cache mount. node_modules stays in this stage so that
# runtime-assets below can prune it to the production dependencies.
RUN --mount=type=cache,id=multiverse-openclaw-pnpm,target=/root/.local/share/pnpm/store,sharing=locked \
    test "$(sha256sum package.json | cut -d' ' -f1)" = \
      "${OPENCLAW_PACKAGE_SHA256}" \
    && test "$(sha256sum pnpm-lock.yaml | cut -d' ' -f1)" = \
      "${OPENCLAW_LOCK_SHA256}" \
    && NODE_OPTIONS=--max-old-space-size=2048 pnpm install --frozen-lockfile \
    && pnpm exec vitest run --config test/vitest/vitest.agents.config.ts \
      src/agents/system-prompt.test.ts \
      src/agents/provider-attribution.test.ts \
      src/agents/bash-tools.exec.script-preflight.test.ts \
      src/agents/exec-sandbox-lockdown.test.ts \
      src/agents/pi-embedded-runner/compact.hooks.test.ts \
      src/agents/pi-embedded-runner/compaction-reasoning.test.ts \
      src/agents/pi-embedded-runner/compaction-routing.test.ts \
      src/agents/pi-embedded-runner/run.overflow-compaction.loop.test.ts \
      src/agents/pi-embedded-runner/run.timeout-triggered-compaction.test.ts \
      src/agents/pi-embedded-runner/run/retry-limit.terminal.test.ts \
      src/agents/pi-embedded-runner/terminal-signal.test.ts \
      src/agents/pi-ai-anthropic-terminal.test.ts \
      src/agents/provider-stream.test.ts \
      src/agents/simple-completion-transport.test.ts \
      src/agents/pi-retry-settings.test.ts \
      src/agents/pi-embedded-runner/run.retry-continuation.test.ts \
      src/agents/pi-embedded-runner/run.malformed-function-call.test.ts \
      src/agents/models-config.no-vertex-providers.test.ts \
      src/agents/pi-embedded-runner/model.test.ts \
      src/agents/tools/media-tool-shared.model-resolution.test.ts \
      src/agents/simple-completion-runtime.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.unit-fast.config.ts \
      src/agents/pi-ai-tool-call-ids.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.process.config.ts \
      src/process/supervisor/supervisor.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.gateway.config.ts \
      src/gateway/openai-http.multiverse-terminal.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.media-understanding.config.ts \
      src/media-understanding/image.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.extension-providers.config.ts \
      extensions/google/index.test.ts \
      extensions/google/provider-models.test.ts \
      extensions/google/thinking.test.ts \
      extensions/google/transport-stream.test.ts \
      extensions/anthropic/multiverse-model-policy.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.extension-provider-openai.config.ts \
      extensions/openai/multiverse-model-policy.test.ts --reporter=dot \
    && pnpm exec vitest run --config test/vitest/vitest.extensions.config.ts \
      extensions/anthropic-vertex/index.test.ts --reporter=dot \
    && find /app/node_modules -name 'matrix-sdk-crypto*.node' -print -quit \
      | grep -q . \
    && pnpm canvas:a2ui:bundle \
    && pnpm build:docker \
    && pnpm ui:build \
    && pnpm qa:lab:build \
    && find dist -type f \( -name '*.d.ts' -o -name '*.d.mts' \
      -o -name '*.d.cts' -o -name '*.map' \) -delete \
    && printf '{"builtAt":1789084800000,"head":"%s"}\n' \
      "${OPENCLAW_RUNTIME_REVISION}" > dist/.buildstamp \
    && node -e 'const fs=require("fs"); const p="dist/build-info.json"; const v=JSON.parse(fs.readFileSync(p)); v.commit=process.env.GIT_SHA; v.builtAt="2026-09-11T00:00:00.000Z"; fs.writeFileSync(p, JSON.stringify(v,null,2)+"\n")'

# Prepare the runtime dependencies the way upstream OpenClaw's Dockerfile does
# in its runtime-assets stage: prune to the root and ui production dependencies,
# rerun the bundled-plugin postinstall (which also drops extension-local
# node_modules in a source checkout), and normalize extension file modes.
FROM build AS runtime-assets
RUN printf 'packages:\n  - .\n  - ui\n' > pnpm-workspace.yaml \
    && CI=true NPM_CONFIG_FROZEN_LOCKFILE=false pnpm prune --prod \
    && node scripts/postinstall-bundled-plugins.mjs \
    && find /app/extensions -type d -exec chmod 755 {} + \
    && find /app/extensions -type f -exec chmod 644 {} +

# The gateway runtime is assembled from the pinned Node image, following the
# runtime stage of upstream OpenClaw's Dockerfile; no prebuilt image is used.
FROM ${NODE_IMAGE}
ARG OPENCLAW_UPSTREAM_REVISION
ARG OPENCLAW_RUNTIME_REVISION
ARG OPENCLAW_RUNTIME_BASE_REVISION
ARG OPENCLAW_RUNTIME_TREE
ARG OPENCLAW_BASE_PATCH_SHA256
ARG OPENCLAW_FORCED_SANDBOX_NO_PYTHON_NODE_PATCH_SHA256
ARG OPENCLAW_TERMINAL_PATCH_SHA256
ARG OPENCLAW_GOOGLE_REASONING_PATCH_SHA256
ARG OPENCLAW_TIMEOUT_GUIDANCE_PATCH_SHA256
ARG OPENCLAW_COMPACTION_REASONING_PATCH_SHA256
ARG OPENCLAW_COMPACTION_ROUTING_PATCH_SHA256
ARG OPENCLAW_MODEL_CALL_ACCOUNTING_PATCH_SHA256
ARG OPENCLAW_REGIONAL_OPENAI_STRICT_PATCH_SHA256
ARG OPENCLAW_NO_VERTEX_PROVIDERS_PATCH_SHA256
ARG OPENCLAW_STRUCTURED_TERMINAL_FIX_PATCH_SHA256
ARG OPENCLAW_FORCED_SANDBOX_TERMINAL_PATCH_SHA256
ARG OPENCLAW_PI_CODING_AGENT_PATCH_SHA256
ARG OPENCLAW_PI_AI_ANTHROPIC_SHA256
ARG OPENCLAW_PI_AI_OPENAI_COMPLETIONS_SHA256
ARG OPENCLAW_PI_AI_TOOL_CALL_IDS_SHA256
ARG OPENCLAW_TOOL_CALL_IDS_PATCH_SHA256
ARG OPENCLAW_BOUNDARY_SIDECAR_PATCH_SHA256
ARG OPENCLAW_GEMINI_3_8_FLASH_PATCH_SHA256
ARG OPENCLAW_RETRY_CONTINUATION_PATCH_SHA256
ARG OPENCLAW_COMPACTION_EFFORT_PATCH_SHA256
ARG OPENCLAW_TOOL_CALL_TIMEOUT_PATCH_SHA256
ARG OPENCLAW_MALFORMED_FUNCTION_CALL_PATCH_SHA256
ARG OPENCLAW_GOOGLE_REASONING_FIX_REVISION
ARG OPENCLAW_PACKAGE_SHA256
ARG OPENCLAW_LOCK_SHA256

LABEL org.opencontainers.image.source="https://github.com/openclaw/openclaw" \
      org.opencontainers.image.revision="${OPENCLAW_RUNTIME_REVISION}" \
      org.opencontainers.image.title="MultiVerse OpenClaw gateway" \
      org.opencontainers.image.licenses="MIT" \
      io.multiverse.openclaw.source-base-revision="${OPENCLAW_UPSTREAM_REVISION}" \
      io.multiverse.openclaw.runtime-base-revision="${OPENCLAW_RUNTIME_BASE_REVISION}" \
      io.multiverse.openclaw.runtime-tree="${OPENCLAW_RUNTIME_TREE}" \
      io.multiverse.openclaw.runtime-base-patch-sha256="${OPENCLAW_BASE_PATCH_SHA256}" \
      io.multiverse.openclaw.forced-sandbox-no-python-node-patch-sha256="${OPENCLAW_FORCED_SANDBOX_NO_PYTHON_NODE_PATCH_SHA256}" \
      io.multiverse.openclaw.terminal-patch-sha256="${OPENCLAW_TERMINAL_PATCH_SHA256}" \
      io.multiverse.openclaw.google-reasoning-patch-sha256="${OPENCLAW_GOOGLE_REASONING_PATCH_SHA256}" \
      io.multiverse.openclaw.timeout-guidance-patch-sha256="${OPENCLAW_TIMEOUT_GUIDANCE_PATCH_SHA256}" \
      io.multiverse.openclaw.compaction-reasoning-patch-sha256="${OPENCLAW_COMPACTION_REASONING_PATCH_SHA256}" \
      io.multiverse.openclaw.compaction-routing-patch-sha256="${OPENCLAW_COMPACTION_ROUTING_PATCH_SHA256}" \
      io.multiverse.openclaw.model-call-accounting-patch-sha256="${OPENCLAW_MODEL_CALL_ACCOUNTING_PATCH_SHA256}" \
      io.multiverse.openclaw.regional-openai-strict-patch-sha256="${OPENCLAW_REGIONAL_OPENAI_STRICT_PATCH_SHA256}" \
      io.multiverse.openclaw.no-vertex-providers-patch-sha256="${OPENCLAW_NO_VERTEX_PROVIDERS_PATCH_SHA256}" \
      io.multiverse.openclaw.structured-terminal-fix-patch-sha256="${OPENCLAW_STRUCTURED_TERMINAL_FIX_PATCH_SHA256}" \
      io.multiverse.openclaw.forced-sandbox-terminal-patch-sha256="${OPENCLAW_FORCED_SANDBOX_TERMINAL_PATCH_SHA256}" \
      io.multiverse.openclaw.tool-call-ids-patch-sha256="${OPENCLAW_TOOL_CALL_IDS_PATCH_SHA256}" \
      io.multiverse.openclaw.boundary-sidecar-patch-sha256="${OPENCLAW_BOUNDARY_SIDECAR_PATCH_SHA256}" \
      io.multiverse.openclaw.gemini-3-8-flash-patch-sha256="${OPENCLAW_GEMINI_3_8_FLASH_PATCH_SHA256}" \
      io.multiverse.openclaw.retry-continuation-patch-sha256="${OPENCLAW_RETRY_CONTINUATION_PATCH_SHA256}" \
      io.multiverse.openclaw.compaction-effort-patch-sha256="${OPENCLAW_COMPACTION_EFFORT_PATCH_SHA256}" \
      io.multiverse.openclaw.tool-call-timeout-patch-sha256="${OPENCLAW_TOOL_CALL_TIMEOUT_PATCH_SHA256}" \
      io.multiverse.openclaw.malformed-function-call-patch-sha256="${OPENCLAW_MALFORMED_FUNCTION_CALL_PATCH_SHA256}" \
      io.multiverse.openclaw.pi-coding-agent-patch-sha256="${OPENCLAW_PI_CODING_AGENT_PATCH_SHA256}" \
      io.multiverse.openclaw.pi-ai-anthropic-sha256="${OPENCLAW_PI_AI_ANTHROPIC_SHA256}" \
      io.multiverse.openclaw.pi-ai-openai-completions-sha256="${OPENCLAW_PI_AI_OPENAI_COMPLETIONS_SHA256}" \
      io.multiverse.openclaw.pi-ai-tool-call-ids-sha256="${OPENCLAW_PI_AI_TOOL_CALL_IDS_SHA256}" \
      io.multiverse.openclaw.compaction-reasoning-capability="1" \
      io.multiverse.openclaw.google-reasoning-upstream-revision="${OPENCLAW_GOOGLE_REASONING_FIX_REVISION}" \
      io.multiverse.openclaw.exec-force-sandbox="1" \
      io.multiverse.openclaw.forced-sandbox-no-python-node="1" \
      io.multiverse.openclaw.exec-call-correlation="1" \
      io.multiverse.openclaw.exec-call-leases="1" \
      io.multiverse.openclaw.structured-terminal="1"

WORKDIR /app
RUN --mount=type=cache,id=multiverse-openclaw-apt-cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=multiverse-openclaw-apt-lists,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      procps hostname curl git lsof openssl \
    && chown node:node /app

COPY --from=runtime-assets --chown=node:node /app/node_modules ./node_modules
COPY --from=runtime-assets --chown=node:node /app/extensions ./extensions
COPY --from=build --chown=node:node /app/dist ./dist
COPY --from=build --chown=node:node /app/package.json /app/pnpm-lock.yaml /app/openclaw.mjs ./
COPY --from=build --chown=node:node /app/patches ./patches
COPY --from=build --chown=node:node /app/skills ./skills
COPY --from=build --chown=node:node /app/docs ./docs
COPY --from=build --chown=node:node /app/qa ./qa

# Keep pnpm available for container-local workflows. A shared Corepack home
# means the non-root node user needs no first-run download.
ENV COREPACK_HOME=/usr/local/share/corepack
RUN install -d -m 0755 "$COREPACK_HOME" \
    && corepack enable \
    && for attempt in 1 2 3 4 5; do \
      if corepack prepare "$(node -p "require('./package.json').packageManager")" --activate; then \
        break; \
      fi; \
      if [ "$attempt" -eq 5 ]; then \
        exit 1; \
      fi; \
      sleep $((attempt * 2)); \
    done \
    && chmod -R a+rX "$COREPACK_HOME" \
    && ln -sf /app/openclaw.mjs /usr/local/bin/openclaw \
    && chmod 755 /app/openclaw.mjs \
    && test "$(sha256sum /app/package.json | cut -d' ' -f1)" = \
      "${OPENCLAW_PACKAGE_SHA256}" \
    && test "$(sha256sum /app/pnpm-lock.yaml | cut -d' ' -f1)" = \
      "${OPENCLAW_LOCK_SHA256}" \
    && test "$(sha256sum /app/patches/@mariozechner__pi-coding-agent@0.67.68.patch | cut -d' ' -f1)" = \
      "${OPENCLAW_PI_CODING_AGENT_PATCH_SHA256}" \
    && test "$(sha256sum /app/node_modules/@mariozechner/pi-ai/dist/providers/anthropic.js | cut -d' ' -f1)" = \
      "${OPENCLAW_PI_AI_ANTHROPIC_SHA256}" \
    && test "$(sha256sum /app/node_modules/@mariozechner/pi-ai/dist/providers/openai-completions.js | cut -d' ' -f1)" = \
      "${OPENCLAW_PI_AI_OPENAI_COMPLETIONS_SHA256}" \
    && test "$(sha256sum /app/node_modules/@mariozechner/pi-ai/dist/utils/tool-call-ids.js | cut -d' ' -f1)" = \
      "${OPENCLAW_PI_AI_TOOL_CALL_IDS_SHA256}"

ENV NODE_ENV=production
USER node
HEALTHCHECK --interval=3m --timeout=10s --start-period=15s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:18789/healthz').then((r)=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "openclaw.mjs", "gateway", "--allow-unconfigured"]
