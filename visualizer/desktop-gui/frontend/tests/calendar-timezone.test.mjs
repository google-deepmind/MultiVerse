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
import { spawnSync } from 'node:child_process'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const browserTimeZones = ['UTC', 'America/Chicago', 'Asia/Seoul']

if (!process.env.CALENDAR_TIMEZONE_TEST_CHILD) {
  for (const timeZone of browserTimeZones) {
    for (const override of [false, true]) {
      test(`calendar timestamps with browser timezone ${timeZone}, time override ${override}`, () => {
        const result = spawnSync(process.execPath, ['--test', fileURLToPath(import.meta.url)], {
          env: {
            ...process.env, TZ: timeZone, CALENDAR_TIMEZONE_TEST_CHILD: '1',
            CALENDAR_TIME_OVERRIDE_TEST: String(override),
          },
          encoding: 'utf8',
        })
        assert.equal(result.status, 0, result.stdout + result.stderr)
      })
    }
  }
} else {
  // Calendar loads lazily after the desktop's global Date override. Import the
  // actual date class afterward to catch any loss of its prototype in that path.
  if (process.env.CALENDAR_TIME_OVERRIDE_TEST === 'true') {
    const { initTimeOverride } = await import('../src/timeOverride.ts')
    const originalFetch = globalThis.fetch
    globalThis.fetch = async () => new Response(JSON.stringify({
      is_overridden: true, current_time: '2026-03-08T08:30:00Z', timezone_offset: '-06:00',
    }))
    try {
      await initTimeOverride()
    } finally {
      globalThis.fetch = originalFetch
    }
  }
  const { UTCDate } = await import('@date-fns/utc')
  const { calendarDateInTimeZone, parseCalendarDateTime, formatCalendarDateTime } =
    await import('../src/calendarDateTime.ts')
  const chicago = 'America/Chicago'
  const fields = date => [
    date.getFullYear(), date.getMonth() + 1, date.getDate(),
    date.getHours(), date.getMinutes(), date.getSeconds(),
  ]
  const parse = (dateTime, timeZone = chicago) => parseCalendarDateTime({ dateTime }, timeZone)

  test('family dinner stays 6–8 PM; equivalent Z timestamps and metadata do not shift it', () => {
    assert.deepEqual(fields(parse('2026-01-04T18:00:00-06:00')), [2026, 1, 4, 18, 0, 0])
    assert.deepEqual(fields(parse('2026-01-04T20:00:00-06:00')), [2026, 1, 4, 20, 0, 0])
    assert.deepEqual(fields(parse('2026-01-05T00:00:00Z')), [2026, 1, 4, 18, 0, 0])
    assert.deepEqual(fields(parseCalendarDateTime({
      dateTime: '2026-02-21T18:00:00-06:00', timeZone: 'Asia/Tokyo',
    }, chicago)), [2026, 2, 21, 18, 0, 0])
  })

  test('midnight remains hour zero on the right date', () => {
    assert.deepEqual(fields(parse('2026-02-22T06:00:00Z')), [2026, 2, 22, 0, 0, 0])
    assert.deepEqual(fields(parse('2026-02-21T23:30:00-06:00', 'Asia/Kolkata')), [2026, 2, 22, 11, 0, 0])
  })

  test('naive timestamps respect supplied timezone; date-only values are not shifted', () => {
    assert.deepEqual(fields(parse('2026-02-21T18:00:00')), [2026, 2, 21, 18, 0, 0])
    assert.deepEqual(fields(parseCalendarDateTime({
      dateTime: '2026-02-22T09:00:00', timeZone: 'Asia/Seoul',
    }, chicago)), [2026, 2, 21, 18, 0, 0])
    assert.deepEqual(fields(parseCalendarDateTime({ date: '2026-02-21' }, chicago)), [2026, 2, 21, 0, 0, 0])
  })

  test('formatter uses display timezone, including seasonal and half-hour offsets', () => {
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 1, 21, 18), chicago), '2026-02-21T18:00:00-06:00')
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 6, 21, 18), chicago), '2026-07-21T18:00:00-05:00')
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 1, 22, 0), chicago), '2026-02-22T00:00:00-06:00')
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 1, 21, 18, 30), 'Asia/Kolkata'), '2026-02-21T18:30:00+05:30')
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 1, 21, 18, 30), 'Australia/Adelaide'), '2026-02-21T18:30:00+10:30')
  })

  test('editor and recurrence serialization roundtrip display-wall-clock times', () => {
    for (const timeZone of [chicago, 'Etc/GMT+6', 'Asia/Seoul', 'Asia/Kolkata']) {
      const first = parseCalendarDateTime({ dateTime: '2026-02-21T18:00:00-06:00' }, timeZone)
      const next = new UTCDate(first)
      next.setDate(next.getDate() + 7)
      for (const date of [first, next]) {
        const serialized = formatCalendarDateTime(date, timeZone)
        assert.deepEqual(fields(parse(serialized, timeZone)), fields(date))
      }
    }
  })

  test('DST gaps advance and repeated hours choose the earlier occurrence', () => {
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 2, 8, 2, 30), chicago), '2026-03-08T03:30:00-05:00')
    assert.equal(formatCalendarDateTime(new UTCDate(2026, 10, 1, 1, 30), chicago), '2026-11-01T01:30:00-05:00')
  })

  test('fixed-offset event display survives the browser spring-forward gap', () => {
    const displayTimeZone = 'Etc/GMT+6'
    const date = parse('2026-03-08T02:30:00-06:00', displayTimeZone)
    assert.deepEqual(fields(date), [2026, 3, 8, 2, 30, 0])
    assert.equal(formatCalendarDateTime(date, displayTimeZone), '2026-03-08T02:30:00-06:00')
    assert.equal(date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }), '02:30')
    assert.deepEqual(fields(calendarDateInTimeZone(new Date('2026-03-08T08:30:00Z'), displayTimeZone)), fields(date))
    assert.deepEqual(fields(parseCalendarDateTime({ dateTime: '2026-03-08T02:30' }, displayTimeZone)), fields(date))
  })

  test('editor changes and recurrence keep fixed-offset times through browser DST', () => {
    const displayTimeZone = 'Etc/GMT+6'
    const start = parse('2026-03-01T02:30:00-06:00', displayTimeZone)
    const next = new UTCDate(start)
    next.setDate(next.getDate() + 7)
    assert.equal(formatCalendarDateTime(next, displayTimeZone), '2026-03-08T02:30:00-06:00')
    assert.equal(new Date(formatCalendarDateTime(next, displayTimeZone)).toISOString(), '2026-03-08T08:30:00.000Z')
    const end = new UTCDate(next.getTime() + 60 * 60 * 1000)
    assert.equal(formatCalendarDateTime(end, displayTimeZone), '2026-03-08T03:30:00-06:00')
    next.setHours(2, 15)
    assert.equal(formatCalendarDateTime(next, displayTimeZone), '2026-03-08T02:15:00-06:00')
    next.setMonth(next.getMonth() + 1)
    next.setFullYear(next.getFullYear() + 1)
    assert.equal(formatCalendarDateTime(next, displayTimeZone), '2027-04-08T02:15:00-06:00')
  })

  test('day navigation and request bounds have 24 display hours across browser DST', () => {
    const start = parseCalendarDateTime({ date: '2026-03-08' }, 'Etc/GMT+6')
    const end = new UTCDate(start)
    end.setDate(end.getDate() + 1)
    assert.equal(end.getTime() - start.getTime(), 24 * 60 * 60 * 1000)
    assert.equal(formatCalendarDateTime(start, 'Etc/GMT+6'), '2026-03-08T00:00:00-06:00')
    assert.equal(formatCalendarDateTime(end, 'Etc/GMT+6'), '2026-03-09T00:00:00-06:00')
  })

  if (process.env.CALENDAR_TIME_OVERRIDE_TEST === 'true') {
    test('simulated now keeps its display fields after Calendar is loaded lazily', () => {
      const now = calendarDateInTimeZone(new Date(), 'Etc/GMT+6')
      assert.ok(now instanceof UTCDate)
      assert.deepEqual(fields(now).slice(0, 5), [2026, 3, 8, 2, 30])
      const clone = new UTCDate(now)
      clone.setMinutes(0, 0, 0)
      assert.equal(formatCalendarDateTime(clone, 'Etc/GMT+6'), '2026-03-08T02:00:00-06:00')
    })
  }

  test('request bounds encode display midnight and end of day as actual instants', () => {
    const start = formatCalendarDateTime(new UTCDate(2026, 1, 21, 0), chicago)
    const end = formatCalendarDateTime(new UTCDate(2026, 1, 21, 23, 59, 59), chicago)
    assert.equal(new Date(start).toISOString(), '2026-02-21T06:00:00.000Z')
    assert.equal(new Date(end).toISOString(), '2026-02-22T05:59:59.000Z')
  })
}
