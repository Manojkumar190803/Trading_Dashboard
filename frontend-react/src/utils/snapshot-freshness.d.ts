export declare function isSnapshotFromToday(
  timestamp: string | null | undefined,
  now?: Date,
): boolean

export declare const BROKER_DATA_MAX_AGE_MS: number

interface BrokerSnapshotTimes {
  timestamp?: string | null
  broker_snapshot_at?: string | null
}

export declare function brokerDataAgeMs(
  snapshot: BrokerSnapshotTimes | null | undefined,
  now?: Date,
): number

export declare function isBrokerDataStale(
  snapshot: BrokerSnapshotTimes | null | undefined,
  now?: Date,
  maxAgeMs?: number,
): boolean
