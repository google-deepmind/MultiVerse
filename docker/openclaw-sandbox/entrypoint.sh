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

readonly AUTHORIZED_KEY_SOURCE="/opt/openclaw-sandbox/input/authorized_key"
readonly RUNTIME_DIR="/run/openclaw"
readonly HOME_DIR="/tmp/openclaw-home"
readonly WORKSPACE_ROOT="/tmp/openclaw-sandboxes"
readonly FIREWALL_WAITING="${RUNTIME_DIR}/waiting-for-firewall"
readonly FIREWALL_READY="${RUNTIME_DIR}/firewall-ready"
readonly SSHD_READY="${RUNTIME_DIR}/sshd-ready"
readonly HOST_KEY="${RUNTIME_DIR}/ssh_host_ed25519_key"
readonly HOST_PUBLIC_KEY="${HOST_KEY}.pub"
readonly FIREWALL_WAIT_SECONDS=60

fail() {
  printf 'openclaw-sandbox: %s\n' "$*" >&2
  exit 78
}

[ "$#" -eq 0 ] || fail "this image does not accept entrypoint arguments"
[ "$(id -u)" -eq 0 ] || fail "sandbox supervisor must start as root"
[ -r "${AUTHORIZED_KEY_SOURCE}" ] || fail \
  "mount one ephemeral public key at ${AUTHORIZED_KEY_SOURCE}"

key_lines="$(awk 'END { print NR + 0 }' "${AUTHORIZED_KEY_SOURCE}")"
[ "${key_lines}" -eq 1 ] || fail "authorized key must contain exactly one line"
key_bytes="$(wc -c <"${AUTHORIZED_KEY_SOURCE}")"
[ "${key_bytes}" -gt 0 ] && [ "${key_bytes}" -le 16384 ] || fail \
  "authorized key has an invalid size"
key_type="$(awk '{ print $1 }' "${AUTHORIZED_KEY_SOURCE}")"
key_blob="$(awk '{ print $2 }' "${AUTHORIZED_KEY_SOURCE}")"
[ "${key_type}" = "ssh-ed25519" ] || fail \
  "authorized key must be a plain ssh-ed25519 public key"
printf '%s' "${key_blob}" | grep -Eq '^[A-Za-z0-9+/]+={0,2}$' || fail \
  "authorized key payload is malformed"
printf '%s' "${key_blob}" | base64 --decode >/dev/null 2>&1 || fail \
  "authorized key payload is not valid base64"

cleanup_secret="${MULTIVERSE_SANDBOX_CLEANUP_SECRET:-}"
printf '%s' "${cleanup_secret}" | grep -Eq '^[0-9a-f]{64}$' || fail \
  "MULTIVERSE_SANDBOX_CLEANUP_SECRET must contain 32 bytes encoded as hex"

umask 077
mkdir -p "${RUNTIME_DIR}" "${HOME_DIR}/.ssh" "${WORKSPACE_ROOT}"
chmod 0700 "${RUNTIME_DIR}" "${HOME_DIR}" "${HOME_DIR}/.ssh" \
  "${WORKSPACE_ROOT}"
printf '%s %s\n' "${key_type}" "${key_blob}" \
  >"${HOME_DIR}/.ssh/authorized_keys"
chmod 0600 "${HOME_DIR}/.ssh/authorized_keys"
chown -R 10001:10001 "${HOME_DIR}" "${WORKSPACE_ROOT}"

dropbearkey -t ed25519 -f "${HOST_KEY}" >/dev/null 2>&1 || fail \
  "could not generate the ephemeral SSH host key"
dropbearkey -y -f "${HOST_KEY}" \
  | awk '/^ssh-ed25519 / { print; found = 1 } END { exit !found }' \
  >"${HOST_PUBLIC_KEY}" || fail "could not export the SSH host public key"
chmod 0600 "${HOST_KEY}"
chmod 0644 "${HOST_PUBLIC_KEY}"

rm -f "${FIREWALL_READY}" "${SSHD_READY}"
printf 'waiting\n' >"${FIREWALL_WAITING}"
waited=0
while [ ! -f "${FIREWALL_READY}" ]; do
  if [ "${waited}" -ge "${FIREWALL_WAIT_SECONDS}" ]; then
    fail "firewall-ready sentinel not received within ${FIREWALL_WAIT_SECONDS}s"
  fi
  sleep 1
  waited=$((waited + 1))
done

rm -f "${FIREWALL_WAITING}"
printf 'ready\n' >"${SSHD_READY}"

exec /usr/local/bin/openclaw-sandbox-supervisor
