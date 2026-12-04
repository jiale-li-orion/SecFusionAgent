import { useEffect, useRef } from 'react'
import createGlobe from 'cobe'

/** Ambient world context only. Evidence stays in the provenance layer, never at invented coordinates. */
export function WorldGlobe({ paused = false }: { paused?: boolean }) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const startRef = useRef<(() => void) | null>(null)
  const pausedRef = useRef(paused)
  useEffect(() => {
    pausedRef.current = paused
    if (!paused) startRef.current?.()
  }, [paused])
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5)
    let globe: ReturnType<typeof createGlobe>
    let frame = 0
    let visible = false
    let last = 0
    let phi = 2.25
    try {
      const size = canvas.clientWidth * dpr
      globe = createGlobe(canvas, { width: size, height: size, devicePixelRatio: dpr, phi, theta: .18, dark: 1, diffuse: 1.65, mapSamples: 32000, mapBrightness: 6, baseColor: [.35, .42, .52], markerColor: [.61, .69, .8], glowColor: [.09, .12, .17], opacity: .87, scale: 1, markers: [] })
    } catch { return }
    function animate(now: number) {
      if (!visible || pausedRef.current || motion.matches || document.hidden) { frame = 0; return }
      if (now - last > 32) { phi += Math.min(now - last, 50) * .000035; globe.update({ phi }); last = now }
      frame = requestAnimationFrame(animate)
    }
    function start() { if (!frame && visible && !pausedRef.current && !motion.matches && !document.hidden) { last = performance.now(); frame = requestAnimationFrame(animate) } }
    startRef.current = start
    const intersection = new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; start() })
    intersection.observe(canvas)
    const resize = new ResizeObserver(() => { const size = canvas.clientWidth * dpr; globe.update({ width: size, height: size }) })
    resize.observe(canvas)
    document.addEventListener('visibilitychange', start)
    motion.addEventListener('change', start)
    return () => { startRef.current = null; cancelAnimationFrame(frame); intersection.disconnect(); resize.disconnect(); document.removeEventListener('visibilitychange', start); motion.removeEventListener('change', start); globe.destroy() }
  }, [])
  return <div className="world-globe" aria-hidden="true"><canvas ref={canvasRef}/></div>
}
