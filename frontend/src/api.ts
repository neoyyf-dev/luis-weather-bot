import axios from 'axios'
import type { DashboardData } from './types'

const api = axios.create({
  baseURL: (import.meta.env.VITE_API_URL || 'http://localhost:8000').replace(/\/$/, '') + '/api',
})

export async function fetchDashboard(): Promise<DashboardData> {
  const { data } = await api.get<DashboardData>('/dashboard')
  return data
}

export async function runScan() {
  await api.post('/run-scan')
}

export async function startBot() {
  await api.post('/bot/start')
}

export async function stopBot() {
  await api.post('/bot/stop')
}

export interface LogEntry {
  timestamp: string
  type: string
  message: string
}

export async function fetchEvents() {
  const { data } = await api.get<LogEntry[]>('/events', { params: { limit: 50 } })
  return data.filter(event => event.type !== 'heartbeat')
}
