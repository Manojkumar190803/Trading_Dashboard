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

export const BROKER_DATA_MAX_AGE_MS = 5 * 60 * 1000

// Websocket price ticks rewrite `timestamp`, so only `broker_snapshot_at`
// proves that positions and orders were actually re-read from the broker.
export function brokerDataAgeMs(snapshot, now = new Date()) {
  const brokerTime = new Date(snapshot?.broker_snapshot_at ?? snapshot?.timestamp)
  if (Number.isNaN(brokerTime.getTime())) return Number.POSITIVE_INFINITY
  return Math.max(0, now.getTime() - brokerTime.getTime())
}

export function isBrokerDataStale(snapshot, now = new Date(), maxAgeMs = BROKER_DATA_MAX_AGE_MS) {
  return brokerDataAgeMs(snapshot, now) > maxAgeMs
}
