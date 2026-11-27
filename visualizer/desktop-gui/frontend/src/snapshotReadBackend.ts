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

/** Native GUI read projections over the selected immutable task snapshot.
 * The server still rejects all service-tool POSTs. Nothing here executes a tool.
 */
import { readSnapshotTool, supportedNativeServices } from './snapshotReadTools.ts'

let readOnly = false
export const isSnapshotReadOnly = () => readOnly
export { supportedNativeServices }

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})

function isolateSnapshotStorage() {
  const persistent = window.localStorage
  const preferences = new Set(['theme', 'gemini_notes_view_mode', 'gemini_notes_sidebar_width'])
  const values = new Map<string, string>()
  const keys = () => [...new Set([...values.keys(), ...[...preferences].filter(k => persistent.getItem(k) !== null)])]
  const isolated: Storage = {
    get length() { return keys().length },
    key(index) { return keys()[index] ?? null },
    getItem(key) { return preferences.has(String(key)) ? persistent.getItem(String(key)) : values.get(String(key)) ?? null },
    setItem(key, value) { if (preferences.has(String(key))) persistent.setItem(String(key), String(value)); else values.set(String(key), String(value)) },
    removeItem(key) { if (preferences.has(String(key))) persistent.removeItem(String(key)); else values.delete(String(key)) },
    clear() { values.clear() },
  }
  Object.defineProperty(window, 'localStorage', { configurable: true, value: isolated })
}

export function createSnapshotFetch(
  originalFetch: typeof fetch, databases: Record<string, any>, baseUrl: string,
): typeof fetch {
  const base = new URL('./api/', baseUrl)
  return async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : String(input), baseUrl)
    if (url.origin !== base.origin || !url.pathname.startsWith(base.pathname)) return originalFetch(input, init)
    const route = url.pathname.slice(base.pathname.length)
    const method = (init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase()
    const match = route.match(/^services\/([^/]+)(?:\/(.*))?$/)
    if (!match) {
      if (method === 'GET' || method === 'HEAD') return originalFetch(input, init)
      return json({ error: 'This desktop displays read-only task snapshots.' }, 403)
    }
    const service = decodeURIComponent(match[1]), action = match[2] || ''
    if (!Object.prototype.hasOwnProperty.call(databases, service)) return json({ error: 'Service is absent from this task snapshot.' }, 404)
    if (method === 'GET' && action === 'state') return json({ state: databases[service] })
    if (method === 'GET' || method === 'HEAD') return originalFetch(input, init)
    if (method !== 'POST' || !(action.startsWith('tools/') || action === 'batch')) {
      return json({ error: 'Snapshot data is read-only. Select Initial or Final to inspect another state.' }, 403)
    }
    let body: Record<string, any>
    try {
      body = JSON.parse(typeof init?.body === 'string' ? init.body : input instanceof Request ? await input.clone().text() : '{}')
      if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error('Invalid body')
    } catch { return json({ error: 'Invalid JSON request.' }, 400) }
    const call = (tool: string, params: Record<string, any>) => {
      try { return { success: true, result: readSnapshotTool(service, tool, params, databases) } }
      catch (error) { return { success: false, error: error instanceof Error ? error.message : 'This read is unavailable in snapshot mode.' } }
    }
    if (action === 'batch') {
      if (!Array.isArray(body.calls)) return json({ error: 'calls must be an array' }, 400)
      return json({ results: body.calls.map((item: any) => call(item?.tool_name, item?.arguments || item?.params || {})) })
    }
    const result = call(decodeURIComponent(action.slice('tools/'.length)), body.params || body.arguments || {})
    return result.success ? json(result) : json(result, 422)
  }
}

export async function installSnapshotReadBackend(): Promise<void> {
  const originalFetch = window.fetch.bind(window)
  const configResponse = await originalFetch('./api/config')
  if (!configResponse.ok) throw new Error(`Cannot load desktop configuration (${configResponse.status}).`)
  const config = await configResponse.json()
  readOnly = config.read_only === true
  if (!readOnly) return
  const servicesResponse = await originalFetch('./api/services')
  if (!servicesResponse.ok) throw new Error(`Cannot load snapshot services (${servicesResponse.status}).`)
  const { services } = await servicesResponse.json()
  if (!Array.isArray(services)) throw new Error('Invalid snapshot service list.')
  const entries = await Promise.all(services.map(async ({ name }: { name: string }) => {
    const response = await originalFetch(`./api/services/${encodeURIComponent(name)}/state`)
    if (!response.ok) throw new Error(`Cannot load ${name} snapshot (${response.status}).`)
    const body = await response.json()
    if (!Object.prototype.hasOwnProperty.call(body, 'state')) throw new Error(`Missing ${name} snapshot.`)
    return [name, body.state] as const
  }))
  isolateSnapshotStorage()
  window.fetch = createSnapshotFetch(originalFetch, Object.fromEntries(entries), location.href)
}
