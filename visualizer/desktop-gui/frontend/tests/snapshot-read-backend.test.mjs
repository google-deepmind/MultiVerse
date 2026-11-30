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

import assert from 'node:assert/strict'
import test from 'node:test'
import { readSnapshotTool, supportedNativeServices } from '../src/snapshotReadTools.ts'
import { createSnapshotFetch, installSnapshotReadBackend, isSnapshotReadOnly } from '../src/snapshotReadBackend.ts'

const fixture = () => ({
  gridwell_mail: { users: { me: {
    profile: { emailAddress: 'viewer@example.test' }, labels: {},
    messages: { m1: { id: 'm1', threadId: 't1', subject: 'Saved message', labelIds: ['INBOX', 'UNREAD'] } },
    threads: { t1: { id: 't1', messageIds: ['m1'] } },
  } } },
  gridwell_calendar: { calendars: { primary: { id: 'primary', primary: true } },
    events: { e1: { id: 'e1', calendarId: 'primary',
      start: { dateTime: '2026-02-22T00:00:00', offset: '-06:00' },
      end: { dateTime: '2026-02-22T02:00:00', offset: '-06:00' },
    } } },
})

test('mail responses are detached and calendar runtime UTC converts once', () => {
  const data = fixture(), original = structuredClone(data)
  const thread = readSnapshotTool('gridwell_mail', 'get_thread', { userId: 'me', id: 't1' }, data)
  thread.messages[0].labelIds.length = 0
  assert.deepEqual(data, original)
  const event = readSnapshotTool('gridwell_calendar', 'get_event', { calendarId: 'primary', eventId: 'e1' }, data)
  assert.equal(event.start.dateTime, '2026-02-21T18:00:00-06:00')
  assert.deepEqual(data, original)
})

test('read tool names are explicit; unknown reads and edits never execute', () => {
  const data = fixture(), original = structuredClone(data)
  for (const tool of ['send_message', 'get_unreviewed_tool', 'delete_message']) {
    assert.throws(() => readSnapshotTool('gridwell_mail', tool, { id: 'm1' }, data), /not available/)
  }
  assert.deepEqual(data, original)
  assert.equal(new Set(supportedNativeServices).size, 35)
})

test('snapshot adapter uses no network tool calls or database writes', async () => {
  const network = [], data = fixture(), original = structuredClone(data)
  const fetcher = createSnapshotFetch(async (...args) => { network.push(args); return new Response('{}') }, data, 'http://viewer.test/pg/example/')
  const request = (path, body, method = 'POST') => fetcher(`./api/services/gridwell_mail/${path}`, { method, body: JSON.stringify(body) })
  const response = await request('tools/get_thread', { params: { id: 't1' } })
  assert.equal(response.status, 200)
  assert.equal((await response.json()).result.messages[0].subject, 'Saved message')
  assert.equal((await request('state', { state: {} }, 'PUT')).status, 403)
  assert.equal((await request('tools/send_message', { params: {} })).status, 422)
  const batch = await request('batch', { calls: [
    { tool_name: 'get_message', arguments: { id: 'm1' } },
    { tool_name: 'delete_message', arguments: { id: 'm1' } },
  ] })
  assert.deepEqual((await batch.json()).results.map(r => r.success), [true, false])
  assert.deepEqual(network, [])
  assert.deepEqual(data, original)
})

test('editable desktop keeps the original fetch behavior', async () => {
  const previous = globalThis.window
  const originalFetch = async () => new Response(JSON.stringify({ read_only: false }))
  globalThis.window = { fetch: originalFetch }
  try {
    await installSnapshotReadBackend()
    assert.equal(isSnapshotReadOnly(), false)
    assert.equal(globalThis.window.fetch, originalFetch)
  } finally { globalThis.window = previous }
})

test('read-only bootstrap loads only selected snapshots and isolates cached task records', async () => {
  const previousWindow = globalThis.window, previousLocation = globalThis.location
  const data = fixture(), requests = [], storage = new Map([
    ['theme', 'dark'], ['message-cache', 'from a different task'],
  ])
  const originalFetch = async path => {
    requests.push(path)
    if (path === './api/config') return Response.json({ read_only: true })
    if (path === './api/services') return Response.json({ services: Object.keys(data).map(name => ({ name })) })
    const service = path.match(/services\/([^/]+)\/state$/)?.[1]
    if (service) return Response.json({ state: data[service] })
    if (path === './api/time') return Response.json({ current_time: '2026-02-22T00:00:00Z' })
    throw new Error(`Unexpected network request: ${path}`)
  }
  globalThis.window = { fetch: originalFetch, localStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  } }
  globalThis.location = { href: 'http://viewer.test/pg/example/' }
  try {
    await installSnapshotReadBackend()
    assert.equal(isSnapshotReadOnly(), true)
    assert.equal(window.localStorage.getItem('theme'), 'dark')
    assert.equal(window.localStorage.getItem('message-cache'), null)
    const result = await window.fetch('./api/services/gridwell_mail/tools/get_message', {
      method: 'POST', body: JSON.stringify({ params: { id: 'm1' } }),
    })
    assert.equal((await result.json()).result.subject, 'Saved message')
    await window.fetch('./api/time')
    assert.deepEqual(requests, [
      './api/config', './api/services', './api/services/gridwell_mail/state',
      './api/services/gridwell_calendar/state', './api/time',
    ])
    assert.equal(storage.get('message-cache'), 'from a different task')
  } finally {
    globalThis.window = previousWindow
    globalThis.location = previousLocation
  }
})
