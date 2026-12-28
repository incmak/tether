import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, Code2, ExternalLink, Maximize2, Minimize2, Monitor, RotateCw, Smartphone, X } from 'lucide-react'
import { errorText } from './api'
import type { Api } from './api'
import { useModal } from './hooks'
import { RetryButton } from './Retry'
import { Spinner } from './Skeleton'
import { DevServerList, DevServerManager } from './DevServers'
import type { DevServerRow } from './DevServers'
import { previewGallery, type PreviewTarget } from './preview'
import { ImageViewer, type Media } from './ImageViewer'
import './PreviewDrawer.css'

// The page runs scripts in an opaque origin: it cannot read Tether's cookies, storage or API (server/previews.py).
const SANDBOX = 'allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads'
// A dev server needs its origin: without allow-same-origin the frame's origin is opaque, so the browser sends no
// preview cookie (every request gets 401), and the app has no storage and no hot reload. That origin is the dev
// server's own (another port), never Tether's, so the page still cannot read Tether's pages, storage or API, and it
// cannot reach this frame element to lift the sandbox. Tether's cookies are HttpOnly (server/dev_previews.py).
const DEV_SANDBOX = `${SANDBOX} allow-same-origin`
// A frame that reports "ended" this soon after it got a fresh link did not keep the preview cookie.
const COOKIE_CHECK_MS = 8000
const HINT_DELAY_MS = 2500

type Link = { key: string; url?: string; outside?: string; pool?: number; at?: number; error?: string; servers?: DevServerRow[]; inUse?: InUseRow[] }
/** A dev port that holds a preview port. running: it listens now. */
type InUseRow = { devPort: number; running: boolean }
type DevState = { servers: DevServerRow[]; previews: { port: number; hint: string | null; worker?: boolean }[]; assigned: { port: number; dev_port: number }[]; free: number }

/** A page an agent made, in a drawer: a Claude artifact's local copy, an HTML file, or a dev server on the agent's
 * machine. Phone: a sheet that leaves the top of the chat in view, with a full-screen switch. Wider screens: a
 * full-screen modal with a phone-width switch. target.manage: the "Dev servers" view (DevServers.tsx) instead of a page;
 * a server picked there opens here, with a way back to the list.
 * onSource: show the page's HTML as text, read from the preview link (it also works for scratchpad pages). */
export function PreviewDrawer({ api, session, target, close, onSource }: { api: Api; session: string; target: PreviewTarget | null; close: () => void; onSource?: (path: string, url: string) => void }) {
  const modal = useModal(!!target, close)
  // The person may pick another dev server from the list in the error state, or one in the "Dev servers" view. The
  // choice ends with the target.
  const [picked, setPicked] = useState<{ target: PreviewTarget; port: number } | null>(null)
  const dev = target && picked?.target === target ? { port: picked.port, path: '/' } : target?.dev ?? null
  const manager = !!target?.manage && !dev
  const devPort = dev?.port, devPath = dev?.path
  const key = target ? `${session}\n${target.path}\n${devPort ?? ''}` : ''
  const [link, setLink] = useState<Link | null>(null)
  const [round, setRound] = useState(0)
  const [loaded, setLoaded] = useState<{ frame: string; target: PreviewTarget } | null>(null)
  const [full, setFull] = useState(false)
  const [narrow, setNarrow] = useState(false)
  const [hint, setHint] = useState<{ key: string; next: boolean; worker: boolean } | null>(null)
  const frameRef = useRef<HTMLIFrameElement>(null)
  useEffect(() => {
    if (!target || manager) return
    const abort = new AbortController()
    const fail = (failure: unknown, servers?: DevServerRow[], inUse?: InUseRow[]) => { if (!abort.signal.aborted) setLink({ key, error: errorText(failure), servers, inUse }) }
    if (devPort === undefined) {
      api<{ url: string }>('preview', { session, path: target.path }, abort.signal).then(result => setLink({ key, url: result.url }), fail)
    } else {
      // Each preview port is its own origin on this host (server/dev_previews.py). Both links hold a one-time token.
      const origin = `${location.protocol}//${location.hostname}:`
      api<{ port: number; frame: string; browser: string }>('dev-preview', { port: devPort, path: devPath }, abort.signal)
        .then(result => setLink({ key, url: `${origin}${result.port}${result.frame}`, outside: `${origin}${result.port}${result.browser}`, pool: result.port, at: Date.now() }),
          // The agent's link may name a port that changed (Vite takes 5174 when 5173 is busy): offer what runs now.
          // Every preview port may be in use: Tether never takes one back by itself, so offer the ports to release.
          failure => api<DevState>('dev-preview', undefined, abort.signal).then(state => {
            const full = state.free === 0 && state.assigned.length > 0 && !state.assigned.some(row => row.dev_port === devPort)
            if (full) fail(failure, undefined, state.assigned.map(row => ({ devPort: row.dev_port, running: state.servers.some(server => server.port === row.dev_port) })))
            else fail(failure, state.servers.filter(row => row.port !== devPort))
          }, () => fail(failure)))
    }
    return () => abort.abort()
  }, [api, session, target, manager, key, round, devPort, devPath])
  const current = link?.key === key ? link : null
  const frame = !current?.url ? '' : dev ? current.url : `${current.url}#${round}`
  const [gallery, setGallery] = useState<{ frame: string; target: PreviewTarget; items: Media[]; image: Media } | null>(null)
  // Reopening the same path may reuse the server's token. A load belongs to this particular open.
  const shown = !!frame && loaded?.frame === frame && loaded.target === target
  const staticFrame = !dev && shown ? frame : ''
  useEffect(() => {
    if (!staticFrame || !target) return
    const onMessage = (event: MessageEvent) => {
      const source = frameRef.current?.contentWindow
      if (!source || event.source !== source || event.origin !== 'null') return
      switch (event.data?.tetherPreview) {
        case 'request-gallery':
          source.postMessage({ tetherPreview: 'gallery-ready' }, '*')
          break
        case 'open-gallery': {
          const selection = previewGallery(event.data, staticFrame)
          if (selection) setGallery({ frame: staticFrame, target, items: selection.items, image: selection.items[selection.index] })
        }
      }
    }
    window.addEventListener('message', onMessage)
    frameRef.current?.contentWindow?.postMessage({ tetherPreview: 'gallery-ready' }, '*')
    return () => window.removeEventListener('message', onMessage)
  }, [staticFrame, target])
  const selectedGallery = gallery?.frame === staticFrame && gallery.target === target ? gallery : null
  const returnFocus = useRef<{ frame: string; source: Window } | null>(null)
  const closeGallery = () => {
    const source = frameRef.current?.contentWindow
    returnFocus.current = source ? { frame: staticFrame, source } : null
    setGallery(null)
  }
  useEffect(() => {
    const restore = returnFocus.current
    if (!restore || selectedGallery) return
    returnFocus.current = null
    // The frame is inert until ImageViewer closes its modal. Let it restore the thumbnail afterward.
    if (restore.frame !== staticFrame) return
    const paint = requestAnimationFrame(() => {
      if (frameRef.current?.contentWindow === restore.source) restore.source.postMessage({ tetherPreview: 'gallery-closed' }, '*')
    })
    return () => cancelAnimationFrame(paint)
  }, [selectedGallery, staticFrame])
  const pool = current?.pool, issued = current?.at ?? 0
  useEffect(() => {
    if (!pool || !frame) return
    // The preview port answers 401 with a page that posts this message when the link or its cookie is no longer good.
    const onMessage = (event: MessageEvent) => {
      if (event.source !== frameRef.current?.contentWindow || (event.data as { tetherPreview?: string } | null)?.tetherPreview !== 'expired') return
      setLink(old => old?.key !== key || old.error ? old : { ...old, url: undefined, error: Date.now() - issued < COOKIE_CHECK_MS
        ? 'This browser did not keep the preview’s cookie, so the page cannot load here. Use Open in browser.'
        : 'This preview has ended. Open it again.' })
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [pool, frame, key, issued])
  useEffect(() => {
    if (!pool || !shown) return
    // Next.js may refuse dev requests from an origin it does not know, and the proxy refuses service workers
    // (server/dev_previews.py). The proxy sees both; ask once the page has run.
    const abort = new AbortController()
    const timer = window.setTimeout(() => {
      api<DevState>('dev-preview', undefined, abort.signal).then(state => {
        const row = state.previews.find(item => item.port === pool)
        if (row?.hint === 'next' || row?.worker) setHint({ key, next: row.hint === 'next', worker: !!row.worker })
      }, () => { /* the hint is optional */ })
    }, HINT_DELAY_MS)
    return () => { window.clearTimeout(timer); abort.abort() }
  }, [api, pool, shown, key])
  const remote = target?.remote
  const outside = remote ?? (current?.outside || (current?.url ? new URL(current.url, location.href).href : ''))
  const name = target?.path.split('/').pop() || target?.path || ''
  const reload = () => { setLoaded(null); setRound(value => value + 1) }
  const retry = () => { setLink(null); setRound(value => value + 1) }
  const pick = (port: number) => { if (target) { setLink(null); setLoaded(null); setHint(null); setPicked({ target, port }) } }
  const back = () => { setLink(null); setLoaded(null); setHint(null); setPicked(null); requestAnimationFrame(() => document.getElementById('preview-title')?.focus()) }
  const [releasing, setReleasing] = useState(0)
  const release = (port: number) => {
    setReleasing(port)
    api('dev-preview/release', { port }).then(retry, failure => setLink(old => old?.key === key ? { ...old, error: errorText(failure) } : old)).finally(() => setReleasing(0))
  }
  return <><dialog {...modal} className={['sheet', 'preview-drawer', full && 'full'].filter(Boolean).join(' ')} aria-labelledby="preview-title">{target && <>
    <div className="preview-grip" aria-hidden="true" />
    <div className="preview-head">
      {target.manage && dev && <button type="button" className="icon-button preview-back" aria-label="Back to dev servers" title="Back to dev servers" onClick={back}><ArrowLeft size={20} /></button>}
      <h2 id="preview-title" className="preview-name" tabIndex={-1}>{dev ? `localhost:${dev.port}` : target.title}</h2>
      <p className="preview-sub" title={manager ? undefined : target.path}>{manager ? 'On this machine' : remote ? 'Claude artifact · local copy' : dev ? 'Dev server · live' : <bdi>{name}</bdi>}</p>
      {!manager && <div className="preview-actions">
        <button type="button" className="icon-button preview-wide-only" aria-pressed={narrow} aria-label="Phone width" title="Phone width" onClick={() => setNarrow(!narrow)}>{narrow ? <Monitor size={18} /> : <Smartphone size={18} />}</button>
        {onSource && !dev && <button type="button" className="icon-button" aria-label="View source" title="View source" disabled={!current?.url} onClick={() => current?.url && onSource(target.path, current.url)}><Code2 size={18} /></button>}
        <button type="button" className="icon-button" aria-label="Reload" title="Reload" disabled={!current?.url} onClick={reload}><RotateCw size={18} /></button>
        <button type="button" className="icon-button preview-phone-only" aria-pressed={full} aria-label="Full screen" title={full ? 'Leave full screen' : 'Full screen'} onClick={() => setFull(!full)}>{full ? <Minimize2 size={18} /> : <Maximize2 size={18} />}</button>
        {outside && <a className="icon-button" href={outside} target="_blank" rel="noreferrer" aria-label={remote ? 'Open on claude.ai' : 'Open in browser'} title={remote ? 'Open on claude.ai' : 'Open in browser'}><ExternalLink size={18} /></a>}
      </div>}
      <button type="button" className="icon-button preview-close" aria-label="Close" onClick={close}><X size={20} /></button>
    </div>
    {hint?.key === key && hint.next && !current?.error && <p className="preview-hint" role="status">Next.js refused a dev request. Add <code>allowedDevOrigins: ['{location.hostname}']</code> to next.config.js, then restart the dev server.</p>}
    {hint?.key === key && hint.worker && !current?.error && <p className="preview-hint" role="status">Service workers are off in previews. The page runs without its worker.</p>}
    {manager ? <div className="preview-body manage"><DevServerManager api={api} onPick={pick} /></div>
    : <div className={`preview-body${narrow ? ' narrow' : ''}${current?.error ? ' failed' : ''}`}>
      {current?.error ? <div className="preview-error" role="alert">
        <p>{current.error}</p>
        {remote && <p>The published page is still on claude.ai.</p>}
        <div className="preview-error-actions">
          <RetryButton label={dev && current.outside ? 'Open again' : 'Try again'} onRetry={retry} />
          {remote && <a className="secondary" href={remote} target="_blank" rel="noreferrer"><ExternalLink size={16} aria-hidden="true" />Open on claude.ai</a>}
          {dev && current.outside && <a className="secondary" href={current.outside} target="_blank" rel="noreferrer"><ExternalLink size={16} aria-hidden="true" />Open in browser</a>}
        </div>
        {!!current.inUse?.length && dev && <div className="preview-servers">
          <h3 id="preview-in-use-title">Preview ports in use</h3>
          <p className="preview-servers-note">Release one to preview localhost:{dev.port}. First close every tab and preview of that dev server: a page that stays open could reach the next app on its port.</p>
          <ul aria-labelledby="preview-in-use-title">{current.inUse.map(row => <li key={row.devPort}>
            <button type="button" className="secondary" disabled={!!releasing} aria-busy={releasing === row.devPort} onClick={() => release(row.devPort)}>
              <span>Release localhost:{row.devPort}</span>
              <small>{row.running ? 'running' : 'not running'}</small>
            </button>
          </li>)}</ul>
        </div>}
        {!!current.servers?.length && <div className="preview-servers">
          <DevServerList api={api} rows={current.servers} onPick={pick} onChanged={() => { /* the list hides the servers that stopped */ }} titleId="preview-servers-title" title="Dev servers that run now" />
        </div>}
      </div> : <>
        {frame && <iframe ref={frameRef} key={frame} src={frame} title={dev ? `localhost:${dev.port}` : target.title} sandbox={dev ? DEV_SANDBOX : SANDBOX} referrerPolicy="no-referrer" onLoad={() => {
          setLoaded({ frame, target })
          setGallery(null)
        }} />}
        {!shown && <div className="preview-loading" role="status"><Spinner />{dev ? 'Connecting to the dev server…' : 'Loading the page…'}</div>}
      </>}
    </div>}
  </>}</dialog>
    <ImageViewer image={selectedGallery?.image ?? null} items={selectedGallery?.items} close={closeGallery}
      onSelect={image => setGallery(old => old ? { ...old, image } : old)} />
  </>
}
