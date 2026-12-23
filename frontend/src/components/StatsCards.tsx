import type { BotStats } from '../types'
import { formatCurrency, formatPercent, getPnlColorClass } from '../utils'

export function StatsCards({ stats }: { stats: BotStats }) {
  const settled = stats.settled_trades
  const rows = [
    ['Paper balance', formatCurrency(stats.bankroll)],
    ['Available cash', formatCurrency(stats.available_cash)],
    ['Realized net P&L', formatCurrency(stats.total_pnl, true), getPnlColorClass(stats.total_pnl)],
    ['Open trades', Number.isFinite(settled) ? stats.total_trades - settled : '—'],
    ['Settled trades', settled ?? '—'],
    ['Win rate', settled > 0 ? formatPercent(stats.winning_trades / settled) : '—'],
  ] as const
  return (
    <dl className="grid grid-cols-2 border-b border-neutral-800 sm:grid-cols-3 lg:grid-cols-6">
      {rows.map(([label, value, color]) => (
        <div key={label} className="min-w-0 border-r border-neutral-800 px-4 py-3">
          <dt className="mb-1 text-[11px] text-neutral-400">{label}</dt>
          <dd className={'break-words text-base font-semibold tabular-nums ' + (color || 'text-neutral-100')}>{value}</dd>
        </div>
      ))}
    </dl>
  )
}
