import type { WeatherForecast } from '../types'

export function WeatherPanel({ forecasts }: { forecasts: WeatherForecast[] }) {
  if (!forecasts.length) return <p className="empty">Station forecasts update at the scheduled local hours once observations are available.</p>
  return (
    <div className="max-h-80 overflow-auto">
      <table className="ledger" aria-label="Daily high forecasts in Fahrenheit">
        <thead>
          <tr>
            <th>Location</th><th>Mean °F</th><th title="Standard deviation in Fahrenheit">SD °F</th><th>Members</th>
          </tr>
        </thead>
        <tbody>
          {forecasts.map(f => (
            <tr key={[f.city_key, f.station, f.target_date].join('/')}>
              <td>
                <p>{f.city_name}</p>
                <span className="text-[10px] text-neutral-400">{f.station} {f.target_date}</span>
              </td>
              <td className="text-cyan-300">{f.mean_high?.toFixed(1) ?? '—'}</td>
              <td>{f.std_high?.toFixed(1) ?? '—'}</td>
              <td>{f.num_members ?? '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
