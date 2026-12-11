import { AlertTriangle } from 'lucide-react'

interface BrokerDataStaleBannerProps {
  isStale: boolean
  lastUpdated: string | null
}

const BrokerDataStaleBanner: React.FC<BrokerDataStaleBannerProps> = ({ isStale, lastUpdated }) => {
  if (!isStale) return null

  return (
    <div
      role="alert"
      className="flex items-start gap-3 rounded-md border border-red-500/60 bg-red-500/10 p-3 text-sm text-red-200"
    >
      <AlertTriangle size={18} className="mt-0.5 shrink-0" aria-hidden="true" />
      <p>
        <strong>Broker data is stale.</strong> Positions and orders were last read from Angel One
        {lastUpdated ? ` at ${new Date(lastUpdated).toLocaleTimeString('en-IN')}` : ''}. Prices may
        still update, but the position, order and stop-loss details shown here may be outdated. Verify
        directly with the broker.
      </p>
    </div>
  )
}

export default BrokerDataStaleBanner
