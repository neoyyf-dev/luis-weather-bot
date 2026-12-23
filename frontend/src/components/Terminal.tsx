import { useQuery } from '@tanstack/react-query'
import { fetchEvents } from '../api'
import { utcTime } from '../utils'

const colors: Record<string, string> = {
  success: 'text-green-400',
  error: 'text-red-400',
  warning: 'text-amber-400',
  trade: 'text-cyan-400',
}

export function Terminal() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['events'],
    queryFn: fetchEvents,
    refetchInterval: 10000,
  })
  if (error) return <p className="empty">Activity log unavailable.</p>
  if (!data?.length) return <p className="empty">{isLoading ? 'Loading activity…' : 'No activity yet.'}</p>
  return (
    <ol className="h-72 overflow-y-auto px-3 font-mono text-[11px] xl:h-[clamp(290px,42vh,600px)]">
      {[...data].reverse().map((log, index) => (
        <li key={index} className="space-y-1 border-b border-neutral-800 py-2">
          <time className="mr-2 text-neutral-400">{utcTime(log.timestamp)}</time>
          <span className={'uppercase ' + (colors[log.type] || 'text-neutral-400')}>{log.type}</span>
          <p className="[overflow-wrap:anywhere]">{log.message}</p>
        </li>
      ))}
    </ol>
  )
}
