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
