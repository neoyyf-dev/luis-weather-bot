import type { WeatherSignal } from '../types'

const buckets = ['< 0', '0 to < 2', '2 to < 5', '5 to < 10', '10 to < 20', '≥ 20']

export function EdgeDistribution({ signals }: { signals: WeatherSignal[] }) {
  const counts = buckets.map(() => 0)
  for (const signal of signals) {
    if (!Number.isFinite(signal.edge) || !(signal.entry_price > 0)) continue
    const value = signal.edge * 100
    const index = [0, 2, 5, 10, 20, Infinity].findIndex(boundary => value < boundary)
    counts[index] += 1
  }
  const peak = Math.max(...counts)
  if (peak === 0) return <p className="empty">No priced signals to compare.</p>
  return (
    <ul className="space-y-2 p-3 text-[11px] tabular-nums">
      {buckets.map((label, i) => (
        <li key={label} className="grid grid-cols-[5rem_1fr_2rem] items-center gap-2">
          <span>{label}</span>
          <div className="h-2 bg-neutral-900">
            <div className={i === 0 ? 'h-full bg-red-400' : 'h-full bg-cyan-500'}
              style={{ width: 100 * counts[i] / peak + '%' }} />
          </div>
          <span className="text-right">{counts[i]}</span>
        </li>
      ))}
    </ul>
  )
}
