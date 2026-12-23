type Value = number | null | undefined

const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

export function formatCurrency(value: Value, showSign = false) {
  if (value == null || !Number.isFinite(value)) return '—'
  return (showSign && value > 0 ? '+' : '') + money.format(value)
}

export function formatPercent(value: Value) {
  if (value == null || !Number.isFinite(value)) return '—'
  return (value * 100).toFixed(1) + '%'
}

export function cents(value: Value, signed = false) {
  if (value == null || !Number.isFinite(value)) return '—'
  return (signed && value > 0 ? '+' : '') + Number((value * 100).toFixed(2)) + '¢'
}

export function getPnlColorClass(value: Value) {
  if (value == null || !value) return 'text-neutral-300'
  return value > 0 ? 'text-green-400' : 'text-red-400'
}

export function temperatureRange(low: Value, high: Value) {
  if (low == null && high == null) return '—'
  if (low == null) return '≤ ' + high + '°F'
  if (high == null) return '≥ ' + low + '°F'
  if (low === high) return low + '°F'
  return low + '–' + high + '°F'
}

export function utcTime(timestamp?: string | null) {
  if (!timestamp) return '—'
  // Server timestamps without offsets are UTC. Do not shift the contract's date.
  const stamp = /(?:Z|[+-]\d\d:\d\d)$/i.test(timestamp) ? timestamp : timestamp + 'Z'
  const value = new Date(stamp)
  return Number.isFinite(value.getTime()) ? value.toISOString().slice(5, 16).replace('T', ' ') : '—'
}

export function venue(platform: string) {
  if (platform === 'kalshi') return 'Kalshi'
  if (platform === 'polymarket') return 'Polymarket'
  return platform || '—'
}
