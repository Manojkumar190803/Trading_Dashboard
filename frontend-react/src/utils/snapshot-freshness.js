export function isSnapshotFromToday(timestamp, now = new Date()) {
  if (!timestamp) return false

  const snapshotTime = new Date(timestamp)
  if (Number.isNaN(snapshotTime.getTime())) return false

  return (
    snapshotTime.getFullYear() === now.getFullYear()
    && snapshotTime.getMonth() === now.getMonth()
    && snapshotTime.getDate() === now.getDate()
  )
}

export const BROKER_DATA_MAX_AGE_MS = 60 * 1000

export function brokerSectionTime(snapshot, section) {
  if (snapshot?.broker_sections_ok && section in snapshot.broker_sections_ok) {
    return snapshot[`${section}_snapshot_at`] ?? null
  }
  return snapshot?.broker_snapshot_at ?? snapshot?.timestamp ?? null
}

export function isBrokerSectionStale(snapshot, section, now = new Date(), maxAgeMs = BROKER_DATA_MAX_AGE_MS) {
  if (snapshot?.broker_sections_ok?.[section] === false) return true
  const timestamp = brokerSectionTime(snapshot, section)
  if (!timestamp) return true
  const time = new Date(timestamp).getTime()
  return !Number.isFinite(time) || Math.max(0, now.getTime() - time) > maxAgeMs
}

// Websocket price ticks rewrite `timestamp`, so only `broker_snapshot_at`
// proves that positions and orders were actually re-read from the broker.
export function brokerDataAgeMs(snapshot, now = new Date()) {
  const brokerTime = new Date(snapshot?.broker_snapshot_at ?? snapshot?.timestamp)
  if (Number.isNaN(brokerTime.getTime())) return Number.POSITIVE_INFINITY
  return Math.max(0, now.getTime() - brokerTime.getTime())
}

export function isBrokerDataStale(snapshot, now = new Date(), maxAgeMs = BROKER_DATA_MAX_AGE_MS) {
  return ['positions', 'orders', 'account'].some((section) => isBrokerSectionStale(snapshot, section, now, maxAgeMs))
}
