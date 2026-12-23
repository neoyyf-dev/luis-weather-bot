import { Suspense, lazy, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CloudSun, Pause, Play, RefreshCw } from 'lucide-react'
import { fetchDashboard, runScan, startBot, stopBot } from './api'
import { StatsCards } from './components/StatsCards'
import { SignalsTable } from './components/SignalsTable'
import { TradesTable } from './components/TradesTable'
import { EquityChart } from './components/EquityChart'
import { Terminal } from './components/Terminal'
import { CalibrationPanel } from './components/CalibrationPanel'
import { WeatherPanel } from './components/WeatherPanel'
import { EdgeDistribution } from './components/EdgeDistribution'
import { utcTime } from './utils'

const GlobeView = lazy(() => import('./components/GlobeView').then(m => ({ default: m.GlobeView })))

function Panel({ title, note, children }: { title: string; note?: ReactNode; children: ReactNode }) {
  return (
    <section className="min-w-0 border-b border-neutral-800 bg-neutral-950">
      <header className="flex items-center justify-between border-b border-neutral-800 px-3 py-2.5">
        <h2 className="text-xs font-semibold text-neutral-200">{title}</h2>
        <span className="text-[11px] tabular-nums text-neutral-400">{note}</span>
      </header>
      {children}
    </section>
  )
}

const actions = { scan: runScan, start: startBot, pause: stopBot }

export default function App() {
  const client = useQueryClient()
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ['dashboard'],
    queryFn: fetchDashboard,
    refetchInterval: 30000,
  })
  const action = useMutation({
    mutationFn: (name: keyof typeof actions) => actions[name](),
    onSettled: () => client.invalidateQueries(),
  })

  if (!data?.stats) {
    return (
      <main className="grid min-h-screen place-items-center bg-black text-sm">
        <div className="space-y-3 text-center" role="status">
          <CloudSun className="mx-auto h-8 w-8 text-cyan-400" />
          {isLoading ? <p>Loading weather dashboard…</p> : <>
            <p>Weather dashboard unavailable</p>
            <button className="btn" onClick={() => refetch()}>Retry</button>
          </>}
        </div>
      </main>
    )
  }

  const { stats, calibration } = data
  const forecasts = data.weather_forecasts ?? []
  const signals = data.weather_signals ?? []
  const trades = (data.recent_trades ?? []).filter(t => t.direction === 'yes' || t.direction === 'no')
  const running = stats.is_running
  const controlsDisabled = action.isPending || !!error

  return (
    <div className="min-h-screen bg-black text-neutral-200">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-3 border-b border-neutral-800 px-4 py-3">
        <h1 className="flex items-center gap-2 font-mono text-sm font-bold uppercase tracking-wider">
          <CloudSun className="h-5 w-5 text-cyan-300" /> Weather terminal
        </h1>
        <span className="text-[11px] font-semibold text-amber-400">Kalshi · Simulation only</span>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <span className={running ? 'text-green-400 text-xs' : 'text-neutral-400 text-xs'}>
            {error ? 'Status unavailable' : running ? 'Running' : 'Paused'}
          </span>
          <button className="btn inline-flex items-center gap-2" disabled={controlsDisabled}
            onClick={() => action.mutate(running ? 'pause' : 'start')}>
            {running ? <Pause size={13} /> : <Play size={13} />}
            {running ? 'Pause' : 'Start'} simulation
          </button>
          <button className="btn inline-flex items-center gap-2" disabled={controlsDisabled}
            title="Scan weather markets. Eligible trades enter the paper ledger only when running."
            onClick={() => action.mutate('scan')}>
            <RefreshCw size={13} className={action.isPending ? 'animate-spin' : ''} />
            {action.isPending && action.variables === 'scan' ? 'Scanning…' : 'Scan'}
          </button>
        </div>
      </header>
      {(error || action.isError) && (
        <div role="alert" className="flex items-center gap-3 bg-amber-950 px-4 py-2 text-xs text-amber-200">
          {error ? 'Dashboard offline. Showing the last available data.' : 'Request failed. Check the activity log.'}
          <button className="underline" onClick={() => { action.reset(); refetch() }}>Refresh</button>
        </div>
      )}
      <StatsCards stats={stats} />
      <main className="grid min-w-0 gap-px bg-neutral-800 xl:grid-cols-[minmax(300px,1fr)_minmax(510px,1.9fr)_minmax(300px,1fr)]">
        <div className="grid min-w-0 content-start bg-neutral-950 md:grid-cols-2 xl:grid-cols-1">
          <Panel title="Daily high forecasts" note="Local date">
            <WeatherPanel forecasts={forecasts} />
          </Panel>
          <div className="relative h-60 overflow-hidden bg-black md:h-72 xl:h-[clamp(235px,32vh,420px)]">
            <Suspense fallback={<div className="empty">Loading globe…</div>}>
              <GlobeView forecasts={forecasts} signals={signals} />
            </Suspense>
          </div>
          <div className="hidden xl:block">
            <Panel title="Estimated net edge" note="¢ per contract">
              <EdgeDistribution signals={signals} />
            </Panel>
          </div>
        </div>
        <div className="grid min-w-0 content-start bg-neutral-950">
          <Panel title="Weather signals" note={signals.filter(s => s.actionable).length + ' eligible / ' + signals.length}>
            <SignalsTable signals={signals} />
          </Panel>
          <Panel title="Recent simulated trades" note="UTC">
            <TradesTable trades={trades} />
          </Panel>
        </div>
        <div className="grid min-w-0 content-start bg-neutral-950 md:grid-cols-2 xl:grid-cols-1">
          <div>
            <Panel title="Realized net P&L" note="USD">
              <div className="h-48 p-2">
                <EquityChart data={data.equity_curve ?? []} initialBankroll={stats.bankroll - stats.total_pnl} />
              </div>
            </Panel>
            <Panel title="Forecast calibration" note="Settled signals">
              <CalibrationPanel calibration={calibration} />
            </Panel>
          </div>
          <Panel title="Activity log" note="UTC">
            <Terminal />
          </Panel>
        </div>
      </main>
      <footer className="flex flex-wrap justify-between gap-2 border-t border-neutral-800 px-4 py-3 text-xs text-neutral-400">
        <span>Prices include simulated slippage. Total costs include fees.</span>
        <span>Last scan {stats.last_run ? utcTime(stats.last_run) + ' UTC' : '—'}</span>
      </footer>
    </div>
  )
}
