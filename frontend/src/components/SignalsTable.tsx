import { Fragment, useState } from 'react'
import { ChevronDown } from 'lucide-react'
import type { WeatherSignal } from '../types'
import { cents, formatCurrency, formatPercent, getPnlColorClass, temperatureRange, venue } from '../utils'

type Order = 'edge' | 'model_probability' | 'suggested_size'

export function SignalsTable({ signals }: { signals: WeatherSignal[] }) {
  const [sortBy, setSortBy] = useState<Order>('edge')
  const [expanded, setExpanded] = useState<string | null>(null)
  const [onlyEligible, setOnlyEligible] = useState(false)
  if (!signals.length) return <p className="empty">No current signal. Local entry windows last five minutes. Noon runs at 12:00. The Denver and Miami intraday trial also checks 14:00, 15:00 and 16:00.</p>
  const rows = signals.filter(s => !onlyEligible || s.actionable)
    .sort((a, b) => Number(b.actionable) - Number(a.actionable) || b[sortBy] - a[sortBy])
  return <>
    <div className="flex flex-wrap justify-between gap-2 border-b border-neutral-800 px-3 py-2 text-xs">
      <label className="inline-flex items-center gap-2">
        <input type="checkbox" checked={onlyEligible} onChange={e => setOnlyEligible(e.target.checked)} />
        Eligible only
      </label>
      <select aria-label="Sort signals" className="bg-neutral-950 text-neutral-300" value={sortBy}
        onChange={e => setSortBy(e.target.value as Order)}>
        <option value="edge">Highest net edge</option>
        <option value="model_probability">Highest YES probability</option>
        <option value="suggested_size">Largest budget</option>
      </select>
    </div>
    <div className="table-scroll">
      {!rows.length ? <p className="empty">No signals meet the entry criteria.</p> :
        <table className="ledger" aria-label="Weather signals">
          <thead>
            <tr>
              <th>Daily high</th><th>Side</th><th>Model YES</th><th>Fill</th><th>Net edge</th><th>Budget</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(signal => {
              const key = signal.platform + '/' + signal.market_id
              const open = expanded === key
              return <Fragment key={key}>
                <tr>
                  <td>
                    <button className="text-left" aria-expanded={open} onClick={() => setExpanded(open ? null : key)}>
                      <span className="flex items-center gap-1">
                        <ChevronDown className={open ? 'rotate-180' : ''} size={12} />
                        {signal.station || signal.city_name} {temperatureRange(signal.low_f, signal.high_f)}
                      </span>
                      <span className="block pl-4 text-[10px] text-neutral-400">
                        {signal.target_date} · {venue(signal.platform)}
                      </span>
                    </button>
                  </td>
                  <td className="uppercase">
                    {signal.direction}
                    <span className={'block text-[10px] ' + (signal.actionable ? 'text-green-400' : 'text-neutral-400')}>
                      {signal.actionable ? 'Eligible' : 'Skip'}
                    </span>
                  </td>
                  <td>{formatPercent(signal.model_probability)}</td>
                  <td>{signal.entry_price > 0 ? cents(signal.entry_price) : '—'}</td>
                  <td className={getPnlColorClass(signal.edge)}>{cents(signal.edge, true)}</td>
                  <td>{signal.actionable && signal.contracts > 0 ? formatCurrency(signal.suggested_size) : '—'}</td>
                </tr>
                {open && <tr><td colSpan={6}>
                  <div className="max-w-sm space-y-1 whitespace-normal text-left leading-relaxed [overflow-wrap:anywhere]">
                    <p>{signal.city_name} · {signal.market_id}</p>
                    <p>Model NO {formatPercent(Number.isFinite(signal.model_probability) ? 1 - signal.model_probability : null)}
                      {' · '}YES ask {signal.market_probability > 0 ? cents(signal.market_probability) : '—'}</p>
                    {signal.actionable && signal.contracts > 0 &&
                      <p>{signal.contracts} contracts · Fee {formatCurrency(signal.fee)}</p>}
                    <p className="text-neutral-400">{signal.reasoning}</p>
                  </div>
                </td></tr>}
              </Fragment>
            })}
          </tbody>
        </table>}
    </div>
    <p className="border-t border-neutral-800 px-3 py-2 text-[11px] text-neutral-400">
      Fill and estimated net edge are per contract for the selected side. Expand a row for details.
    </p>
  </>
}
