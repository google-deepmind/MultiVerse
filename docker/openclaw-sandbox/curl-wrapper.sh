#!/bin/sh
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

set -eu

readonly REAL_CURL="/usr/libexec/multiverse/curl-real"
readonly LEASE_ID_HEADER="X-MultiVerse-OpenClaw-Lease-Id"
readonly LEASE_TOKEN_HEADER="X-MultiVerse-OpenClaw-Lease-Token"

response_file=""

cleanup() {
  if [ -n "${response_file}" ]; then
    rm -f -- "${response_file}"
  fi
}

trap cleanup EXIT HUP INT TERM

fail() {
  printf 'multiverse-curl: %s\n' "$*" >&2
  exit 78
}

lease_id="${MULTIVERSE_OPENCLAW_LEASE_ID:-}"
lease_token="${MULTIVERSE_OPENCLAW_LEASE_TOKEN:-}"

printf '%s' "${lease_id}" | grep -Eq '^[0-9a-f]{32}$' ||
  fail "missing or invalid native-call lease id"
printf '%s' "${lease_token}" | grep -Eq '^[0-9a-f]{64}$' ||
  fail "missing or invalid native-call lease token"

for arg in "$@"; do
  lowered="$(printf '%s' "${arg}" | tr '[:upper:]' '[:lower:]')"
  case "${lowered}" in
    *x-multiverse-openclaw-lease-id*|*x-multiverse-openclaw-lease-token*)
      fail "caller-supplied lease headers are forbidden"
      ;;
  esac
done

response_file="$(mktemp /tmp/multiverse-curl-response.XXXXXX)" ||
  fail "could not allocate response spool"

# Consume the complete trusted-gate response before exposing stdout to a
# model-selected shell pipeline. Commands such as `curl ... | head` may close
# their input deliberately; without this spool that local truncation tears down
# curl's gate socket and makes an otherwise complete MultiVerse request look
# transport-ambiguous. Genuine curl/gate failures retain curl's exit status.
set +e
"${REAL_CURL}" \
  -H "${LEASE_ID_HEADER}: ${lease_id}" \
  -H "${LEASE_TOKEN_HEADER}: ${lease_token}" \
  "$@" >"${response_file}"
curl_status=$?
set -e

# A model-selected consumer may intentionally stop early (for example,
# `head -c 10`). That local SIGPIPE must not replace real curl's trusted gate
# status after curl has already completed and the response is fully spooled.
cat -- "${response_file}" || true
exit "${curl_status}"
