import assert from 'node:assert/strict'
import { test } from 'node:test'

import { isSnapshotFromToday } from '../src/utils/snapshot-freshness.js'

const now = new Date(2026, 11, 10, 14, 30)

test('accepts a snapshot taken earlier today', () => {
  assert.equal(isSnapshotFromToday('2026-12-10T09:15:00', now), true)
  assert.equal(isSnapshotFromToday(new Date(2026, 11, 10, 0, 1).toISOString(), now), true)
})

test('rejects a snapshot from a previous day', () => {
  assert.equal(isSnapshotFromToday('2026-12-09T17:44:50.521798', now), false)
  assert.equal(isSnapshotFromToday('2025-12-10T10:00:00', now), false)
})

test('rejects missing or unreadable timestamps', () => {
  assert.equal(isSnapshotFromToday(undefined, now), false)
  assert.equal(isSnapshotFromToday('', now), false)
  assert.equal(isSnapshotFromToday('not a date', now), false)
})

test('uses the current time when none is given', () => {
  assert.equal(isSnapshotFromToday(new Date().toISOString()), true)
})
