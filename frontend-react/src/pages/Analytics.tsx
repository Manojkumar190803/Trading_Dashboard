import { useMemo, useState, useCallback, useEffect } from 'react'
import {
  AreaChart,
  Area,
  BarChart,
  Bar,
  LineChart,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
  ResponsiveContainer,
  PieChart,
  Pie,
  Cell,
} from 'recharts'
import { AlertTriangle, ChevronLeft, ChevronRight, TrendingUp, Target, Trophy, Zap, Download, RotateCcw, BarChart3, Activity } from 'lucide-react'
import {
  Card,
  MetricCard,
  SectionTitle,
  EmptyState,
} from '@/components/UI'
import DailyPnLCalendar from '@/components/DailyPnLCalendar'
import MonthlySummary from '@/components/MonthlySummary'
import ExecutionModeBadge from '@/components/ExecutionModeBadge'
import { useAnalyticsTrades, useAnalyticsSummary, useAnalyticsSummaryFromAPI, useDailyPnL, useTestTradingActivity } from '@/hooks'
import { formatCurrency, formatPercent, getValueColor, formatNumber } from '@/utils/format'
import { exportAnalyticsCSV, resetAnalytics } from '@/utils/csv-export'
import { clsx } from 'clsx'

interface HistoricalTrade {
  id: number
  strategy: string
  symbol: string
  entry_time: string | null
  exit_time: string | null
  entry_qty: number
  exit_qty: number | null
  entry_price: number
  exit_price: number | null
  pnl: number | null
  status: string | null
}

const HISTORY_PAGE_SIZE = 25

const Analytics: React.FC = () => {
  const { trades, refetch } = useAnalyticsTrades()
  const { data: testActivity } = useTestTradingActivity()
  const tradesSummary = useAnalyticsSummary(trades)
  const { summary: apiSummary } = useAnalyticsSummaryFromAPI()
  const [selectedPeriod, setSelectedPeriod] = useState(() => {
    const now = new Date()
    return { year: now.getFullYear(), month: now.getMonth() + 1 }
  })
  const { dailyData, error: dailyError, reset: resetDaily } = useDailyPnL(selectedPeriod.year, selectedPeriod.month)
  const selectedDailyData = dailyData?.year === selectedPeriod.year
    && dailyData.month_num === selectedPeriod.month
    ? dailyData
    : null
  const historyWarning = dailyError || selectedDailyData?.history_warning
  const [historyPage, setHistoryPage] = useState(0)
  const [historyTrades, setHistoryTrades] = useState<HistoricalTrade[]>([])
  const [historyHasMore, setHistoryHasMore] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(true)
  const [historyError, setHistoryError] = useState<string | null>(null)
  const [backupStatus, setBackupStatus] = useState<{ state: string; last_success: string | null; interval_seconds: number } | null>(null)

  useEffect(() => {
    let active = true
    const loadBackupStatus = async () => {
      try {
        const response = await fetch(`/logs/sqlite_backup_status.json?t=${Date.now()}`, { cache: 'no-store' })
        if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw new Error('Backup status unavailable')
        const payload = await response.json()
        if (typeof payload.state !== 'string') throw new Error('Invalid backup status')
        if (active) setBackupStatus(payload)
      } catch {
        if (active) setBackupStatus(null)
      }
    }
    void loadBackupStatus()
    const interval = window.setInterval(() => void loadBackupStatus(), 30000)
    return () => { active = false; window.clearInterval(interval) }
  }, [])

  const backupTime = backupStatus?.last_success ? new Date(backupStatus.last_success).getTime() : NaN
  const backupHealthy = backupStatus?.state === 'ok' && Number.isFinite(backupTime)
    && Date.now() - backupTime < Math.max(backupStatus.interval_seconds || 3600, 60) * 2000

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    setHistoryLoading(true)
    const loadHistory = async () => {
      try {
        const response = await fetch(`/api/db/trades?days=0&limit=${HISTORY_PAGE_SIZE}&offset=${historyPage * HISTORY_PAGE_SIZE}`, {
          signal: controller.signal,
          cache: 'no-store',
        })
        const payload = await response.json().catch(() => ({}))
        if (!response.ok) throw new Error(payload.error || `Trade history request failed (${response.status})`)
        if (!Array.isArray(payload.trades)) throw new Error('Trade history response is invalid')
        if (!active) return
        setHistoryTrades(payload.trades)
        setHistoryHasMore(Boolean(payload.has_more))
        setHistoryError(null)
      } catch (error) {
        if (!active || controller.signal.aborted) return
        setHistoryError(error instanceof Error ? error.message : 'Trade history is unavailable')
      } finally {
        if (active) setHistoryLoading(false)
      }
    }
    void loadHistory()
    const interval = window.setInterval(() => void loadHistory(), 30000)
    return () => {
      active = false
      controller.abort()
      window.clearInterval(interval)
    }
  }, [historyPage])
  
  // Use API summary if available, otherwise fall back to trades-based summary
  const summary = apiSummary.trades_completed > 0 ? {
    completed_trades: apiSummary.trades_completed,
    gross_profit: apiSummary.gross_profit,
    gross_loss: apiSummary.gross_loss,
    winning_trades: apiSummary.winning_trades,
    expectancy: apiSummary.expectancy,
    win_rate: apiSummary.win_rate,
    profit_factor: apiSummary.profit_factor,
  } : tradesSummary
  
  const [isResetting, setIsResetting] = useState(false)
  const [equityChartType, setEquityChartType] = useState<'area' | 'bar' | 'line'>('area')
  const [performanceChartType, setPerformanceChartType] = useState<'bar' | 'line'>('bar')

  const handleExportAnalytics = useCallback(() => {
    exportAnalyticsCSV(summary, trades)
  }, [summary, trades])

  const handleResetAnalytics = useCallback(async () => {
    setIsResetting(true)
    try {
      const success = await resetAnalytics()
      if (success) {
        // Perform multiple refetches with increasing delays
        // to ensure fresh data after reset
        setTimeout(() => {
          refetch()
          console.log('First refetch after reset (500ms)')
        }, 500)
        
        setTimeout(() => {
          refetch()
          console.log('Second refetch after reset (1500ms)')
        }, 1500)
        
        setTimeout(() => {
          refetch()
          console.log('Third refetch after reset (2500ms)')
        }, 2500)
      }
    } finally {
      setIsResetting(false)
    }
  }, [refetch])

  const dailyPnlPoints = useMemo(() => {
    if (!selectedDailyData) return []

    return Object.entries(selectedDailyData.days)
      .map(([day, data]) => ({ day: Number(day), pnl: data.pnl, trades: data.trades }))
      .filter((day) => day.trades > 0)
      .sort((left, right) => left.day - right.day)
      .map((day) => ({
        ...day,
        date: new Date(selectedPeriod.year, selectedPeriod.month - 1, day.day)
          .toLocaleDateString('en-IN', { day: 'numeric', month: 'short' }),
      }))
  }, [selectedDailyData, selectedPeriod.month, selectedPeriod.year])

  const equityCurveData = useMemo(() => {
    let cumulativePnl = 0
    return dailyPnlPoints.map((day) => {
      cumulativePnl += day.pnl
      return { datetime: day.date, total_pnl: cumulativePnl }
    })
  }, [dailyPnlPoints])

  // Trade distribution by result
  const tradeDistribution = [
    { name: 'Winning', value: summary.winning_trades, fill: '#27d48a' },
    {
      name: 'Losing',
      value: summary.completed_trades - summary.winning_trades,
      fill: '#ff5f6d',
    },
  ]

  // Daily gains and losses come from the same persisted values as the calendar.
  const performanceData = useMemo(() => {
    return dailyPnlPoints.map(({ date, pnl }) => ({
      date,
      pnl,
      gain: Math.max(pnl, 0),
      loss: Math.max(-pnl, 0),
    }))
  }, [dailyPnlPoints])

  const CustomTooltip = ({ active, payload }: any) => {
    if (active && payload && payload.length) {
      return (
        <div className="bg-bg-surface border border-bg-tertiary rounded p-2 text-xs">
          <p className="font-semibold text-text-primary">{payload[0].payload.datetime}</p>
          <p className={clsx('font-mono', getValueColor(payload[0].value))}>
            ₹{formatNumber(payload[0].value, 0)}
          </p>
        </div>
      )
    }
    return null
  }

  return (
    <div className="space-y-8">
      {historyWarning && (
        <div role="alert" className="flex items-start gap-2 rounded border border-amber-500/50 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
          <AlertTriangle size={18} className="shrink-0" />
          <span>{historyWarning}</span>
        </div>
      )}
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <SectionTitle subtitle="Performance intelligence and trade metrics">
            Analytics Dashboard
          </SectionTitle>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={handleExportAnalytics}
            disabled={trades.length === 0}
            className="flex items-center gap-2 px-4 py-2 text-sm font-semibold text-emerald-400 hover:text-emerald-300 bg-emerald-500/10 hover:bg-emerald-500/20 rounded transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            title="Download analytics report as CSV"
          >
            <Download size={16} />
            Export CSV
          </button>
          <button
            onClick={handleResetAnalytics}
            disabled={isResetting || trades.length === 0}
            className="flex items-center gap-2 px-4 py-2 text-sm font-semibold text-red-400 hover:text-red-300 bg-red-500/10 hover:bg-red-500/20 rounded transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            title="Reset all analytics data"
          >
            <RotateCcw size={16} className={isResetting ? 'animate-spin' : ''} />
            Reset
          </button>
        </div>
      </div>

      <div role="status" className={clsx('text-sm', backupHealthy ? 'text-emerald-400' : 'text-amber-400')}>
        PostgreSQL backup: {backupHealthy ? `last saved ${new Date(backupTime).toLocaleString('en-IN')}` : 'unavailable or overdue'}
      </div>

      <section className="space-y-4 border-t border-bg-tertiary pt-6">
        <div className="flex items-center gap-3">
          <ExecutionModeBadge mode="TEST" />
          <h2 className="text-lg font-semibold text-text-primary">Test Performance</h2>
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
          <MetricCard
            label="Test Net P&L"
            value={formatCurrency(testActivity.summary.net_pnl)}
            sublabel="Realized + unrealized"
            icon={<TrendingUp size={16} />}
            color={testActivity.summary.net_pnl >= 0 ? 'green' : 'red'}
          />
          <MetricCard
            label="Test Open P&L"
            value={formatCurrency(testActivity.summary.open_pnl)}
            sublabel="Open virtual positions"
            icon={<Activity size={16} />}
            color={testActivity.summary.open_pnl >= 0 ? 'green' : 'red'}
          />
          <MetricCard
            label="Test Realized P&L"
            value={formatCurrency(testActivity.summary.realized_pnl)}
            sublabel="Closed virtual positions"
            icon={<BarChart3 size={16} />}
            color={testActivity.summary.realized_pnl >= 0 ? 'green' : 'red'}
          />
          <MetricCard
            label="Test Trades"
            value={testActivity.summary.completed_trades}
            sublabel="Virtual exits"
            icon={<Target size={16} />}
            color="yellow"
          />
        </div>
        {testActivity.trades.length > 0 && (
          <div className="overflow-x-auto rounded-lg border border-amber-500/40">
            <table className="w-full">
              <thead>
                <tr className="border-b border-amber-500/30 bg-amber-500/10">
                  <th className="px-4 py-3 text-left text-xs font-semibold text-amber-200">Exit Time</th>
                  <th className="px-4 py-3 text-left text-xs font-semibold text-amber-200">Instrument / Symbol</th>
                  <th className="px-4 py-3 text-right text-xs font-semibold text-amber-200">Qty</th>
                  <th className="px-4 py-3 text-right text-xs font-semibold text-amber-200">Entry</th>
                  <th className="px-4 py-3 text-right text-xs font-semibold text-amber-200">Exit</th>
                  <th className="px-4 py-3 text-right text-xs font-semibold text-amber-200">P&amp;L</th>
                </tr>
              </thead>
              <tbody>
                {testActivity.trades.slice(0, 20).map((trade) => (
                  <tr key={trade.id} className="border-b border-bg-tertiary">
                    <td className="px-4 py-3 font-mono text-xs text-text-secondary">{new Date(trade.exit_time).toLocaleString()}</td>
                    <td className="px-4 py-3 text-sm text-text-primary">{trade.instrument_name}<span className="ml-2 font-mono text-xs text-text-secondary">{trade.symbol}</span></td>
                    <td className="px-4 py-3 text-right font-mono text-sm text-text-primary">{trade.quantity}</td>
                    <td className="px-4 py-3 text-right font-mono text-sm text-text-primary">{formatCurrency(trade.entry_price)}</td>
                    <td className="px-4 py-3 text-right font-mono text-sm text-text-primary">{formatCurrency(trade.exit_price)}</td>
                    <td className={clsx('px-4 py-3 text-right font-mono text-sm font-bold', getValueColor(trade.pnl))}>{formatCurrency(trade.pnl)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="space-y-6 border-t border-bg-tertiary pt-6">
        <div className="flex items-center gap-3">
          <ExecutionModeBadge mode="LIVE" />
          <h2 className="text-lg font-semibold text-text-primary">Live Performance</h2>
        </div>

      {/* Key Metrics */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
        <MetricCard
          label="Net Profit/Loss"
          value={formatCurrency(summary.gross_profit - summary.gross_loss)}
          sublabel="Total P&L today"
          icon={<TrendingUp size={16} />}
          color={summary.gross_profit >= summary.gross_loss ? 'green' : 'red'}
          trend={
            summary.gross_profit >= summary.gross_loss ? 'up' : 'down'
          }
        />
        <MetricCard
          label="Win Rate"
          value={formatPercent(summary.win_rate)}
          sublabel="Winning trades"
          icon={<Trophy size={16} />}
          color={summary.win_rate > 50 ? 'green' : 'yellow'}
        />
        <MetricCard
          label="Profit Factor"
          value={formatNumber(summary.profit_factor, 2)}
          sublabel="Gross Profit / Loss"
          icon={<Zap size={16} />}
          color={summary.profit_factor > 1 ? 'green' : 'yellow'}
        />
        <MetricCard
          label="Trades Completed"
          value={summary.completed_trades}
          sublabel="Closed positions"
          icon={<Target size={16} />}
          color="cyan"
        />
      </div>

      {/* Charts Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {/* Equity Curve */}
        <div className="lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <div>
              <h3 className="text-lg font-semibold text-text-primary">Equity Curve</h3>
              <p className="text-xs text-text-secondary mt-1">
                Cumulative daily P&amp;L for selected month
              </p>
            </div>
            <div className="flex items-center gap-2">
              <button
                onClick={() => setEquityChartType('area')}
                className={clsx(
                  'p-2 rounded transition-colors',
                  equityChartType === 'area'
                    ? 'bg-cyan-500/20 text-cyan-400'
                    : 'bg-bg-secondary text-text-secondary hover:bg-bg-tertiary'
                )}
                title="Area Chart"
              >
                <Activity size={16} />
              </button>
              <button
                onClick={() => setEquityChartType('bar')}
                className={clsx(
                  'p-2 rounded transition-colors',
                  equityChartType === 'bar'
                    ? 'bg-cyan-500/20 text-cyan-400'
                    : 'bg-bg-secondary text-text-secondary hover:bg-bg-tertiary'
                )}
                title="Bar Chart"
              >
                <BarChart3 size={16} />
              </button>
              <button
                onClick={() => setEquityChartType('line')}
                className={clsx(
                  'p-2 rounded transition-colors',
                  equityChartType === 'line'
                    ? 'bg-cyan-500/20 text-cyan-400'
                    : 'bg-bg-secondary text-text-secondary hover:bg-bg-tertiary'
                )}
                title="Line Chart"
              >
                <TrendingUp size={16} />
              </button>
            </div>
          </div>

          <Card>
            <div className="w-full h-48">
              {equityCurveData.length === 0 ? (
                <div className="flex h-full items-center justify-center">
                  <EmptyState title={selectedDailyData ? 'No P&L history for this month' : 'Loading monthly P&L...'} />
                </div>
              ) : equityChartType === 'area' ? (
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={equityCurveData}>
                    <defs>
                      <linearGradient id="colorPnl" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#59d0ff" stopOpacity={0.8} />
                        <stop offset="95%" stopColor="#59d0ff" stopOpacity={0} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="rgba(255,255,255,0.1)"
                    />
                    <XAxis
                      dataKey="datetime"
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                    />
                    <YAxis
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                      tickFormatter={(value) => `₹${(value / 1000).toFixed(0)}k`}
                    />
                    <Tooltip content={<CustomTooltip />} />
                    <Area
                      type="monotone"
                      dataKey="total_pnl"
                      stroke="#59d0ff"
                      fillOpacity={1}
                      fill="url(#colorPnl)"
                      dot={{ r: 4, fill: '#59d0ff' }}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              ) : equityChartType === 'bar' ? (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={equityCurveData}>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="rgba(255,255,255,0.1)"
                    />
                    <XAxis
                      dataKey="datetime"
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                    />
                    <YAxis
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                      tickFormatter={(value) => `₹${(value / 1000).toFixed(0)}k`}
                    />
                    <Tooltip content={<CustomTooltip />} />
                    <Bar dataKey="total_pnl" fill="#59d0ff" />
                  </BarChart>
                </ResponsiveContainer>
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={equityCurveData}>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="rgba(255,255,255,0.1)"
                    />
                    <XAxis
                      dataKey="datetime"
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                    />
                    <YAxis
                      stroke="rgba(255,255,255,0.3)"
                      style={{ fontSize: '12px' }}
                      tickFormatter={(value) => `₹${(value / 1000).toFixed(0)}k`}
                    />
                    <Tooltip content={<CustomTooltip />} />
                    <Line
                      type="monotone"
                      dataKey="total_pnl"
                      stroke="#59d0ff"
                      strokeWidth={2}
                      dot={{ r: 4, fill: '#59d0ff' }}
                    />
                  </LineChart>
                </ResponsiveContainer>
              )}
            </div>
          </Card>
        </div>

        {/* Trade Distribution */}
        <div>
          <div className="mb-3">
            <h3 className="text-lg font-semibold text-text-primary">Trade Distribution</h3>
            <p className="text-xs text-text-secondary mt-1">Wins vs Losses</p>
          </div>

          <Card className="h-48 flex items-center justify-center">
            {summary.completed_trades === 0 ? (
              <EmptyState title="No trades yet" />
            ) : (
              <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                  <Pie
                    data={tradeDistribution}
                    cx="50%"
                    cy="50%"
                    innerRadius={40}
                    outerRadius={80}
                    paddingAngle={2}
                    dataKey="value"
                    label={false}
                    isAnimationActive={false}
                  >
                    {tradeDistribution.map((entry, index) => (
                      <Cell key={`cell-${index}`} fill={entry.fill} />
                    ))}
                  </Pie>
                  <Tooltip
                    cursor={{ fill: 'rgba(255,255,255,0.1)' }}
                    contentStyle={{
                      backgroundColor: '#0a0e27',
                      border: '1px solid rgba(255,255,255,0.2)',
                      borderRadius: '6px',
                      padding: '8px 12px',
                      boxShadow: '0 4px 12px rgba(0,0,0,0.3)',
                    }}
                    formatter={(value: any) => [
                      <span key="value" style={{ color: '#ffffff', fontWeight: 'bold' }}>
                        {value} trades
                      </span>,
                    ]}
                  />
                </PieChart>
              </ResponsiveContainer>
            )}
          </Card>
        </div>
      </div>

      {/* Daily Performance */}
      {selectedDailyData && (
        <div className="w-full">
          <div className="mb-3 flex items-center justify-between">
            <div>
              <h3 className="text-lg font-semibold text-text-primary">Daily Performance</h3>
            </div>
            <div className="flex items-center gap-2">
              <button
                onClick={() => setPerformanceChartType('bar')}
                className={clsx(
                  'p-2 rounded transition-colors',
                  performanceChartType === 'bar'
                    ? 'bg-cyan-500/20 text-cyan-400'
                    : 'bg-bg-secondary text-text-secondary hover:bg-bg-tertiary'
                )}
                title="Bar Chart"
              >
                <BarChart3 size={16} />
              </button>
              <button
                onClick={() => setPerformanceChartType('line')}
                className={clsx(
                  'p-2 rounded transition-colors',
                  performanceChartType === 'line'
                    ? 'bg-cyan-500/20 text-cyan-400'
                    : 'bg-bg-secondary text-text-secondary hover:bg-bg-tertiary'
                )}
                title="Line Chart"
              >
                <TrendingUp size={16} />
              </button>
            </div>
          </div>

          <Card>
            <div className="w-full h-48">
              {performanceData.length === 0 ? (
                <div className="flex h-full items-center justify-center">
                  <EmptyState title="No trading days recorded this month" />
                </div>
              ) : performanceChartType === 'bar' ? (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={performanceData}>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="rgba(255,255,255,0.1)"
                    />
                    <XAxis dataKey="date" stroke="rgba(255,255,255,0.3)" />
                    <YAxis stroke="rgba(255,255,255,0.3)" />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: '#0a0e27',
                        border: '1px solid rgba(255,255,255,0.1)',
                      }}
                    />
                    <Legend />
                    <Bar dataKey="gain" stackId="a" fill="#27d48a" name="Gains" />
                    <Bar dataKey="loss" stackId="a" fill="#ff5f6d" name="Losses" />
                  </BarChart>
                </ResponsiveContainer>
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={performanceData}>
                    <CartesianGrid
                      strokeDasharray="3 3"
                      stroke="rgba(255,255,255,0.1)"
                    />
                    <XAxis dataKey="date" stroke="rgba(255,255,255,0.3)" />
                    <YAxis stroke="rgba(255,255,255,0.3)" />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: '#0a0e27',
                        border: '1px solid rgba(255,255,255,0.1)',
                      }}
                    />
                    <Legend />
                    <Line type="monotone" dataKey="gain" stroke="#27d48a" strokeWidth={2} name="Gains" />
                    <Line type="monotone" dataKey="loss" stroke="#ff5f6d" strokeWidth={2} name="Losses" />
                  </LineChart>
                </ResponsiveContainer>
              )}
            </div>
          </Card>
        </div>
      )}

      {/* Summary Stats */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <Card>
          <h4 className="text-sm font-semibold text-text-primary mb-3">Profitability</h4>
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Gross Profit</span>
              <span className="font-bold text-accent-green">
                ₹{formatNumber(summary.gross_profit)}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Gross Loss</span>
              <span className="font-bold text-accent-red">
                -₹{formatNumber(summary.gross_loss)}
              </span>
            </div>
            <div className="border-t border-bg-tertiary/50 pt-3 flex items-center justify-between">
              <span className="text-sm font-semibold text-text-primary">Net P&L</span>
              <span
                className={clsx(
                  'font-bold text-lg',
                  summary.gross_profit >= summary.gross_loss
                    ? 'text-accent-green'
                    : 'text-accent-red'
                )}
              >
                ₹{formatNumber(summary.gross_profit - summary.gross_loss)}
              </span>
            </div>
          </div>
        </Card>

        <Card>
          <h4 className="text-sm font-semibold text-text-primary mb-3">Risk Metrics</h4>
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Total Trades</span>
              <span className="font-bold">{summary.completed_trades}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Expectancy</span>
              <span className="font-bold text-accent-cyan">
                ₹{formatNumber(summary.expectancy)}
              </span>
            </div>
            <div className="border-t border-bg-tertiary/50 pt-3 flex items-center justify-between">
              <span className="text-sm font-semibold text-text-primary">Avg P&L/Trade</span>
              <span
                className={clsx(
                  'font-bold',
                  summary.expectancy >= 0 ? 'text-accent-green' : 'text-accent-red'
                )}
              >
                ₹{formatNumber(summary.expectancy)}
              </span>
            </div>
          </div>
        </Card>
      </div>

      {/* Daily P&L Calendar & Monthly Summary */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <DailyPnLCalendar
          dailyData={selectedDailyData}
          selectedYear={selectedPeriod.year}
          selectedMonth={selectedPeriod.month}
          onSelectMonth={(year, month) => setSelectedPeriod({ year, month })}
          onExport={() => {
            // Export daily P&L data
            if (selectedDailyData) {
              const csvContent = [
                'Day,P&L,Trades',
                ...Object.entries(selectedDailyData.days).map(
                  ([day, data]) => `${day},${data.pnl},${data.trades}`
                ),
              ].join('\n')

              const blob = new Blob([csvContent], { type: 'text/csv' })
              const url = window.URL.createObjectURL(blob)
              const a = document.createElement('a')
              a.href = url
              a.download = `daily_pnl_${selectedDailyData.month.replace(' ', '_')}.csv`
              a.click()
              window.URL.revokeObjectURL(url)
            }
          }}
          onReset={() => {
            if (window.confirm(`Clear saved P&L history for ${selectedDailyData?.month || 'this month'}?`)) {
              void resetDaily()
            }
          }}
        />

        <MonthlySummary
          month={selectedDailyData?.month || `${selectedPeriod.year}-${String(selectedPeriod.month).padStart(2, '0')}`}
          monthSummary={selectedDailyData?.month_summary || null}
        />
      </div>
      </section>

      <section className="space-y-4 border-t border-bg-tertiary pt-6">
        <div className="flex items-center justify-between gap-3">
          <h2 className="text-lg font-semibold text-text-primary">Stored Trade History</h2>
          <div className="flex items-center gap-2">
            <button type="button" title="Previous page" aria-label="Previous trade history page" disabled={historyPage === 0 || historyLoading} onClick={() => setHistoryPage((page) => page - 1)} className="rounded p-1 text-text-secondary hover:bg-bg-tertiary disabled:opacity-40"><ChevronLeft size={18} /></button>
            <span className="text-xs text-text-secondary">{historyPage + 1}</span>
            <button type="button" title="Next page" aria-label="Next trade history page" disabled={!historyHasMore || historyLoading} onClick={() => setHistoryPage((page) => page + 1)} className="rounded p-1 text-text-secondary hover:bg-bg-tertiary disabled:opacity-40"><ChevronRight size={18} /></button>
          </div>
        </div>
        {historyError ? (
          <p role="alert" className="text-sm text-accent-red">Trade history unavailable: {historyError}</p>
        ) : historyLoading ? (
          <p className="text-sm text-text-secondary">Loading trade history...</p>
        ) : historyTrades.length === 0 ? (
          <p className="text-sm text-text-secondary">No stored trades.</p>
        ) : (
          <div className="overflow-x-auto rounded border border-bg-tertiary">
            <table className="w-full text-sm">
              <thead className="bg-bg-secondary text-xs text-text-secondary">
                <tr>{['Time', 'Strategy', 'Symbol', 'Qty', 'Entry', 'Exit', 'P&L'].map((label) => <th key={label} className="px-4 py-3 text-left">{label}</th>)}</tr>
              </thead>
              <tbody>
                {historyTrades.map((trade) => (
                  <tr key={trade.id} className="border-t border-bg-tertiary">
                    <td className="whitespace-nowrap px-4 py-3 text-xs text-text-secondary">{trade.exit_time || trade.entry_time ? new Date(trade.exit_time || trade.entry_time || '').toLocaleString('en-IN') : '—'}</td>
                    <td className="px-4 py-3">{trade.strategy}</td>
                    <td className="whitespace-nowrap px-4 py-3 font-mono text-xs">{trade.symbol}</td>
                    <td className="px-4 py-3 font-mono">{trade.exit_qty ?? trade.entry_qty}</td>
                    <td className="px-4 py-3 font-mono">{formatCurrency(trade.entry_price, 2)}</td>
                    <td className="px-4 py-3 font-mono">{trade.exit_price === null ? '—' : formatCurrency(trade.exit_price, 2)}</td>
                    <td className={clsx('px-4 py-3 font-mono font-semibold', trade.pnl === null ? 'text-text-secondary' : getValueColor(trade.pnl))}>{trade.pnl === null ? '—' : formatCurrency(trade.pnl, 2)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  )
}

export default Analytics
