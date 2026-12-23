// Retained for the inactive chart component. The weather dashboard never requests this feed.
export interface Microstructure {
  rsi: number
  momentum_1m: number
  momentum_5m: number
  momentum_15m: number
  vwap_deviation: number
  sma_crossover: number
  volatility: number
  price: number
  source: string
}

export interface Trade {
  id: number
  market_ticker: string
  platform: string
  event_slug?: string | null
  direction: 'yes' | 'no'
  entry_price: number
  contracts: number
  fee: number
  size: number
  timestamp: string
  settled: boolean
  result: string
  pnl: number | null
}

export interface BotStats {
  bankroll: number
  available_cash?: number
  total_trades: number
  settled_trades: number
  winning_trades: number
  win_rate: number | null
  total_pnl: number
  is_running: boolean
  last_run: string | null
}

export interface EquityPoint {
  timestamp: string
  pnl: number
  bankroll: number
}

export interface CalibrationSummary {
  total_signals: number
  total_with_outcome: number
  accuracy: number
  avg_predicted_edge: number
  avg_actual_edge: number
  brier_score: number
}

export interface WeatherForecast {
  city_key: string
  city_name: string
  station?: string
  target_date: string
  mean_high: number
  std_high: number
  num_members: number
}

export interface WeatherSignal {
  market_id: string
  platform: string
  city_key: string
  city_name: string
  station?: string
  target_date: string
  low_f: number | null
  high_f: number | null
  direction: 'yes' | 'no'
  model_probability: number  // Always the probability of YES
  market_probability: number // Always the YES ask
  entry_price: number       // Selected side, including slippage
  contracts: number
  fee: number
  edge: number              // Net dollars per contract
  suggested_size: number    // Total dollars including fee
  reasoning: string
  actionable: boolean
}

export interface DashboardData {
  stats: BotStats
  recent_trades: Trade[]
  equity_curve: EquityPoint[]
  calibration: CalibrationSummary | null
  weather_signals: WeatherSignal[]
  weather_forecasts: WeatherForecast[]
}
