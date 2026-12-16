import { AlertTriangle } from 'lucide-react'

interface BrokerDataStaleBannerProps {
  isStale: boolean
  lastUpdated: string | null
  sections?: { section: string; lastUpdated: string | null; isStale: boolean }[]
}

const BrokerDataStaleBanner: React.FC<BrokerDataStaleBannerProps> = ({ isStale, lastUpdated, sections = [] }) => {
  if (!isStale) return null
  const staleSections = sections.filter((section) => section.isStale)

  return (
    <div
      role="alert"
      className="flex items-start gap-3 rounded-md border border-red-500/60 bg-red-500/10 p-3 text-sm text-red-200"
    >
      <AlertTriangle size={18} className="mt-0.5 shrink-0" aria-hidden="true" />
      <p>
        <strong>Broker data is stale.</strong>{' '}
        {staleSections.length
          ? staleSections.map((section) => `${section.section}: ${section.lastUpdated ? new Date(section.lastUpdated).toLocaleTimeString('en-IN') : 'unavailable'}`).join('; ')
          : `Last confirmed${lastUpdated ? ` at ${new Date(lastUpdated).toLocaleTimeString('en-IN')}` : ' time unavailable'}`}.
        Prices may still update while position, order or stop-loss details are outdated. Verify directly with the broker.
      </p>
    </div>
  )
}

export default BrokerDataStaleBanner
