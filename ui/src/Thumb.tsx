import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { queueThumb } from './thumbQueue'

/** One grid thumbnail. It loads when it comes near the visible part of the list and the queue gives it a turn. Key it by its sources. */
export function Thumb({ sources, fallback }: { sources: string[]; fallback: ReactNode }) {
  const ref = useRef<HTMLImageElement>(null)
  const [near, setNear] = useState(false)
  const [turn, setTurn] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [at, setAt] = useState(0)
  const failed = at >= sources.length
  useEffect(() => {
    const image = ref.current
    if (!image) return
    const watch = new IntersectionObserver(seen => setNear(seen[seen.length - 1].isIntersecting), { root: image.closest('.fx-content, .xp-list'), rootMargin: '200px' })
    watch.observe(image)
    // An image that leaves the page keeps loading until its src goes.
    return () => { watch.disconnect(); image.removeAttribute('src') }
  }, [])
  const wanted = near && !loaded && !failed
  useEffect(() => {
    if (!wanted) return
    const leave = queueThumb({ start: () => setTurn(true), stop: () => setTurn(false) })
    return () => { leave(); setTurn(false) }
  }, [wanted])
  if (failed) return fallback
  // No src while it waits: the browser then drops a running request and frees the connection.
  return <span className="fx-thumb"><img ref={ref} src={loaded || turn ? sources[at] : undefined} alt="" draggable={false} decoding="async"
    onLoad={() => setLoaded(true)} onError={() => { if (turn) setAt(at + 1) }} /></span>
}

/** A picture that falls back to its next source when one does not load. Key it by its sources. */
export function SourceImage({ sources, alt }: { sources: string[]; alt: string }) {
  const [at, setAt] = useState(0)
  return <img src={sources[Math.min(at, sources.length - 1)]} alt={alt} decoding="async" onError={() => setAt(value => Math.min(value + 1, sources.length - 1))} />
}
