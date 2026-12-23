import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Globe from 'react-globe.gl'
import type { WeatherForecast, WeatherSignal } from '../types'

// City centers are only map markers. Forecasts and signals carry exact station IDs.
const CITIES = [
  { lat: 40.7128, lng: -74.006, key: 'nyc', name: 'NYC' },
  { lat: 41.8781, lng: -87.6298, key: 'chicago', name: 'CHI' },
  { lat: 25.7617, lng: -80.1918, key: 'miami', name: 'MIA' },
  { lat: 34.0522, lng: -118.2437, key: 'los_angeles', name: 'LA' },
  { lat: 39.7392, lng: -104.9903, key: 'denver', name: 'DEN' },
]

interface Props {
  forecasts: WeatherForecast[]
  signals: WeatherSignal[]
}

export function GlobeView({ forecasts, signals }: Props) {
  const container = useRef<HTMLDivElement>(null)
  const globe = useRef<any>(null)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const [supported] = useState(() => !!document.createElement('canvas').getContext('webgl2'))
  const [texture, setTexture] = useState<string>()
  const markers = useMemo(() => CITIES.map(city => ({
    ...city,
    available: forecasts.some(f => f.city_key === city.key),
    eligible: signals.some(s => s.city_key === city.key && s.actionable),
  })), [forecasts, signals])

  useEffect(() => {
    if (!supported) return
    // Keep the labeled grid visible even when the optional earth texture is unavailable.
    const image = new Image()
    image.crossOrigin = 'anonymous'
    image.onload = () => setTexture(image.src)
    image.src = 'https://unpkg.com/three-globe/example/img/earth-night.jpg'
    return () => { image.onload = null }
  }, [supported])

  useEffect(() => {
    if (!container.current) return
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect
      setSize({ width, height })
    })
    observer.observe(container.current)
    return () => observer.disconnect()
  }, [])

  const center = useCallback(() => {
    if (!globe.current) return
    globe.current.pointOfView({ lat: 37, lng: -96, altitude: 0.9 }, 0)
    globe.current.controls().enableZoom = false
  }, [])

  const markerElement = useCallback((item: object) => {
    const marker = item as typeof markers[number]
    const label = document.createElement('div')
    label.className = 'marker-label marker-name'
    label.style.color = marker.eligible ? '#86efac' : marker.available ? '#67e8f9' : '#a3a3a3'
    label.textContent = marker.name
    return label
  }, [])

  if (!supported) {
    return (
      <div className="grid h-full content-center gap-2 p-4 text-xs">
        {markers.map(marker => (
          <div key={marker.key} className="flex justify-between">
            <span>{marker.name}</span>
            <span>{marker.eligible ? 'Eligible' : marker.available ? 'Forecast' : 'No data'}</span>
          </div>
        ))}
      </div>
    )
  }

  return (
    <div ref={container} className="globe-container h-full w-full">
      {size.width > 0 && size.height > 0 && (
        <Globe ref={globe} width={size.width} height={size.height}
          globeImageUrl={texture} showGraticules={!texture}
          backgroundColor="#000000" atmosphereColor="#1a1a2e" atmosphereAltitude={0.15}
          htmlElementsData={markers} htmlElement={markerElement} htmlAltitude={0.01}
          onGlobeReady={center} animateIn={false} />
      )}
      <div className="absolute bottom-0 left-0 flex items-center gap-3 bg-black/90 px-3 py-2 text-[11px]">
        <span className="text-green-300">Eligible</span>
        <span className="text-cyan-300">Forecast</span>
        <span className="text-neutral-400">No data</span>
        <button className="underline" onClick={center}>Recenter</button>
      </div>
    </div>
  )
}
