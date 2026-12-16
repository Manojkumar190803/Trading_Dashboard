export declare function isSnapshotFromToday(
  timestamp: string | null | undefined,
  now?: Date,
): boolean

export declare const BROKER_DATA_MAX_AGE_MS: number

interface BrokerSnapshotTimes {
  timestamp?: string | null
  broker_snapshot_at?: string | null
  positions_snapshot_at?: string | null
  orders_snapshot_at?: string | null
  account_snapshot_at?: string | null
  broker_sections_ok?: Partial<Record<'positions' | 'orders' | 'account', boolean>>
}

export declare function brokerSectionTime(snapshot: BrokerSnapshotTimes | null | undefined, section: 'positions' | 'orders' | 'account'): string | null
export declare function isBrokerSectionStale(snapshot: BrokerSnapshotTimes | null | undefined, section: 'positions' | 'orders' | 'account', now?: Date, maxAgeMs?: number): boolean

export declare function brokerDataAgeMs(
  snapshot: BrokerSnapshotTimes | null | undefined,
  now?: Date,
): number

export declare function isBrokerDataStale(
  snapshot: BrokerSnapshotTimes | null | undefined,
  now?: Date,
  maxAgeMs?: number,
): boolean
