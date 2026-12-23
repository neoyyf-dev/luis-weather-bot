import { useState } from 'react'
import type { Trade } from '../types'
import { cents, formatCurrency, getPnlColorClass, utcTime, venue } from '../utils'

type SortKey = 'timestamp' | 'size' | 'pnl' | 'result'

export function TradesTable({ trades }: { trades: Trade[] }) {
  const [key, setKey] = useState<SortKey>('timestamp')
  const [ascending, setAscending] = useState(false)
  const sortButton = (field: SortKey, label: string) => (
    <button onClick={() => {
      setKey(field)
      setAscending(key === field && !ascending)
    }}>{label}{field === key && (ascending ? ' ↑' : ' ↓')}</button>
  )

  if (!trades.length) return <p className="empty">No simulated weather trades yet.</p>
  const rows = [...trades].sort((a, b) => {
    const x = a[key], y = b[key]
    if (x == null || y == null) return Number(x == null) - Number(y == null)
    const order = typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y))
    return ascending ? order : -order
  })

  return (
    <div className="table-scroll">
      <table className="ledger" aria-label="Recent simulated weather trades">
        <thead>
          <tr>
            <th>{sortButton('timestamp', 'Market / time')}</th><th>{sortButton('result', 'Side / status')}</th>
            <th>Qty × fill</th><th>Fee</th><th>{sortButton('size', 'Total cost')}</th><th>{sortButton('pnl', 'Net P&L')}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(trade => (
            <tr key={trade.id}>
              <td>
                <span className="block max-w-[155px] whitespace-normal [overflow-wrap:anywhere]">{trade.market_ticker}</span>
                <span className="text-[10px] text-neutral-400">{venue(trade.platform)} · {utcTime(trade.timestamp)}</span>
              </td>
              <td className="uppercase">
                {trade.direction}
                <span className="block text-[10px] text-neutral-400">{trade.settled ? trade.result : 'Pending'}</span>
              </td>
              <td>{trade.contracts ?? '—'} × {cents(trade.entry_price)}</td>
              <td>{formatCurrency(trade.fee)}</td>
              <td>{formatCurrency(trade.size)}</td>
              <td className={getPnlColorClass(trade.settled ? trade.pnl : null)}>
                {trade.settled ? formatCurrency(trade.pnl, true) : '—'}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
