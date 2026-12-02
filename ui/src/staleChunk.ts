// A deploy replaces the hashed files in dist/. A page loaded before the deploy then asks for a file that is gone, and the
// lazy import fails. Vite reports this as `vite:preloadError` (https://vite.dev/guide/build#load-error-handling).
// Reload once to get the new files. A second failure within a minute is a real fault: let it reach CrashScreen.

import { reloadPage } from './backNav'

const KEY = 'tether.stale-chunk-reload'
const WINDOW_MS = 60_000
let reloadStarted = false

export async function loadLazyModule<T>(load: Promise<T | undefined>): Promise<T> {
  const module = await load
  if (module !== undefined) return module
  if (!reloadStarted) throw new Error('Lazy import returned no module without a stale-chunk reload.')
  // Vite's preload helper resolves a failed import with undefined when vite:preloadError is canceled.
  return new Promise<T>(() => {})
}

export function shouldReload(last: string | null, now: number) {
  const at = Number(last)
  return !Number.isFinite(at) || at <= 0 || now - at > WINDOW_MS
}

export function reloadOnStaleChunk() {
  window.addEventListener('vite:preloadError', event => {
    // Without storage a reload could loop, so the error goes to CrashScreen, which offers Reload.
    try {
      if (!shouldReload(sessionStorage.getItem(KEY), Date.now())) return
      sessionStorage.setItem(KEY, String(Date.now()))
    } catch { return }
    event.preventDefault()
    reloadStarted = true
    reloadPage()
  })
}
