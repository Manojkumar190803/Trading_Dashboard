import assert from 'node:assert/strict'
import { test } from 'node:test'

import { brokerSectionTime, isBrokerDataStale, isBrokerSectionStale, isSnapshotFromToday } from '../src/utils/snapshot-freshness.js'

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

test('flags positions and orders that were not re-read from the broker recently', () => {
  const afternoon = new Date(2026, 11, 10, 14, 0)
  // A websocket tick refreshed `timestamp`, but the broker data is 09:00.
  const tickRefreshed = {
    timestamp: '2026-12-10T13:59:55',
    broker_snapshot_at: '2026-12-10T09:00:00',
  }
  assert.equal(isBrokerDataStale(tickRefreshed, afternoon), true)
  assert.equal(isBrokerDataStale({ broker_snapshot_at: '2026-12-10T13:59:30' }, afternoon), false)
})

test('falls back to the snapshot timestamp and treats unreadable times as stale', () => {
  const afternoon = new Date(2026, 11, 10, 14, 0)
  assert.equal(isBrokerDataStale({ timestamp: '2026-12-10T13:59:30' }, afternoon), false)
  assert.equal(isBrokerDataStale({ timestamp: '2026-12-10T09:00:00' }, afternoon), true)
  assert.equal(isBrokerDataStale({}, afternoon), true)
  assert.equal(isBrokerDataStale(null, afternoon), true)
})

test('uses independent section times and flags failures immediately', () => {
  const afternoon = new Date(2026, 11, 10, 14, 0)
  const snapshot = {
    broker_snapshot_at: '2026-12-10T13:50:00',
    positions_snapshot_at: '2026-12-10T13:58:00',
    orders_snapshot_at: '2026-12-10T13:59:55',
    account_snapshot_at: '2026-12-10T13:59:55',
    broker_sections_ok: { positions: false, orders: true, account: true },
  }
  assert.equal(brokerSectionTime(snapshot, 'orders'), snapshot.orders_snapshot_at)
  assert.equal(isBrokerSectionStale(snapshot, 'positions', afternoon), true)
  assert.equal(isBrokerSectionStale(snapshot, 'orders', afternoon), false)
  assert.equal(isBrokerDataStale(snapshot, afternoon), true)
  assert.equal(isBrokerSectionStale({ ...snapshot, positions_snapshot_at: null }, 'positions', afternoon), true)
})
