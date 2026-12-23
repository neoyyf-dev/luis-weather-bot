import type { CalibrationSummary } from '../types'
import { formatPercent } from '../utils'

export function CalibrationPanel({ calibration }: { calibration: CalibrationSummary | null }) {
  if (!calibration?.total_with_outcome) return <p className="empty">No settled signals yet.</p>
  return (
    <dl className="grid grid-cols-2 gap-2 p-3 text-xs">
      <dt className="text-neutral-400">Samples</dt>
      <dd className="text-right tabular-nums">{calibration.total_with_outcome}</dd>
      <dt className="text-neutral-400">Correct side</dt>
      <dd className="text-right tabular-nums">{formatPercent(calibration.accuracy)}</dd>
      <dt className="text-neutral-400" title="Mean squared error of YES probabilities. Lower is better.">Brier score</dt>
      <dd className="text-right tabular-nums">{calibration.brier_score?.toFixed(3) ?? '—'}</dd>
    </dl>
  )
}
