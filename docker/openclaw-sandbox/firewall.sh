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

usage() {
  printf '%s\n' \
    'usage: openclaw-sandbox-firewall <gate-ip> <gate-port> <ssh-forwarder-ip> <ssh-port> <cleanup-forwarder-ip> <cleanup-port>' \
    >&2
  exit 64
}

fail() {
  printf 'openclaw-sandbox-firewall: %s\n' "$*" >&2
  exit 78
}

is_ipv4() {
  candidate="$1"
  case "${candidate}" in
    '' | *[!0-9.]* | .* | *. | *..*) return 1 ;;
  esac
  old_ifs="${IFS}"
  IFS=.
  # shellcheck disable=SC2086
  set -- ${candidate}
  IFS="${old_ifs}"
  [ "$#" -eq 4 ] || return 1
  for octet in "$@"; do
    case "${octet}" in
      0 | [1-9] | [1-9][0-9] | [1-9][0-9][0-9]) ;;
      *) return 1 ;;
    esac
    [ "${octet}" -le 255 ] || return 1
  done
}

is_port() {
  candidate="$1"
  case "${candidate}" in
    '' | *[!0-9]*) return 1 ;;
  esac
  [ "${candidate}" -ge 1 ] && [ "${candidate}" -le 65535 ]
}

[ "$#" -eq 6 ] || usage
[ "$(id -u)" -eq 0 ] || fail "must run as root"

gate_ip="$1"
gate_port="$2"
ssh_forwarder_ip="$3"
ssh_port="$4"
cleanup_forwarder_ip="$5"
cleanup_port="$6"

is_ipv4 "${gate_ip}" || fail "gate IP must be canonical IPv4"
is_port "${gate_port}" || fail "gate port is invalid"
is_ipv4 "${ssh_forwarder_ip}" || fail "SSH forwarder IP must be canonical IPv4"
is_port "${ssh_port}" || fail "SSH port is invalid"
is_ipv4 "${cleanup_forwarder_ip}" || fail "cleanup forwarder IP must be canonical IPv4"
is_port "${cleanup_port}" || fail "cleanup port is invalid"

ipt() {
  /usr/sbin/iptables --wait 5 "$@"
}

ip6t() {
  /usr/sbin/ip6tables --wait 5 "$@"
}

ipt -P INPUT DROP
ipt -P OUTPUT DROP
ipt -P FORWARD DROP
ipt -F
ipt -X

ipt -A INPUT -i lo -j ACCEPT
ipt -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -A INPUT -s "${ssh_forwarder_ip}" -p tcp --dport "${ssh_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -A INPUT -s "${cleanup_forwarder_ip}" -p tcp --dport "${cleanup_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -A OUTPUT -o lo -j ACCEPT
ipt -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -A OUTPUT -d "${gate_ip}" -p tcp --dport "${gate_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -A INPUT -j REJECT --reject-with icmp-port-unreachable
ipt -A OUTPUT -j REJECT --reject-with icmp-port-unreachable

if [ -e /proc/net/if_inet6 ]; then
  ip6t -P INPUT DROP
  ip6t -P OUTPUT DROP
  ip6t -P FORWARD DROP
  ip6t -F
  ip6t -X
  ip6t -A INPUT -i lo -j ACCEPT
  ip6t -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  ip6t -A OUTPUT -o lo -j ACCEPT
  ip6t -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  ip6t -A INPUT -j REJECT --reject-with icmp6-port-unreachable
  ip6t -A OUTPUT -j REJECT --reject-with icmp6-port-unreachable
fi

[ "$(ipt -S INPUT | sed -n '1p')" = "-P INPUT DROP" ] || fail \
  "IPv4 INPUT policy verification failed"
[ "$(ipt -S OUTPUT | sed -n '1p')" = "-P OUTPUT DROP" ] || fail \
  "IPv4 OUTPUT policy verification failed"
[ "$(ipt -S FORWARD | sed -n '1p')" = "-P FORWARD DROP" ] || fail \
  "IPv4 FORWARD policy verification failed"
ipt -C INPUT -i lo -j ACCEPT
ipt -C INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -C INPUT -s "${ssh_forwarder_ip}" -p tcp --dport "${ssh_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -C INPUT -s "${cleanup_forwarder_ip}" -p tcp --dport "${cleanup_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -C OUTPUT -o lo -j ACCEPT
ipt -C OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -C OUTPUT -d "${gate_ip}" -p tcp --dport "${gate_port}" \
  -m conntrack --ctstate NEW -j ACCEPT
ipt -C INPUT -j REJECT --reject-with icmp-port-unreachable
ipt -C OUTPUT -j REJECT --reject-with icmp-port-unreachable

if [ -e /proc/net/if_inet6 ]; then
  [ "$(ip6t -S INPUT | sed -n '1p')" = "-P INPUT DROP" ] || fail \
    "IPv6 INPUT policy verification failed"
  [ "$(ip6t -S OUTPUT | sed -n '1p')" = "-P OUTPUT DROP" ] || fail \
    "IPv6 OUTPUT policy verification failed"
  [ "$(ip6t -S FORWARD | sed -n '1p')" = "-P FORWARD DROP" ] || fail \
    "IPv6 FORWARD policy verification failed"
  ip6t -C INPUT -i lo -j ACCEPT
  ip6t -C INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  ip6t -C OUTPUT -o lo -j ACCEPT
  ip6t -C OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  ip6t -C INPUT -j REJECT --reject-with icmp6-port-unreachable
  ip6t -C OUTPUT -j REJECT --reject-with icmp6-port-unreachable
fi
