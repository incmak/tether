import { useEffect, useRef, useState } from 'react'
import { ImageOff, RotateCw } from 'lucide-react'
import { Spinner } from './Skeleton'
import type { Media } from './ImageViewer'

export type Shot = { name: string; url: string }

// The server keeps a small WebP of each chat picture (file_thumbs.CHAT_SIDE), so a box never waits for the full file.
const SMALL_SIDE = 512
const smallUrl = (url: string) => `${url}&size=small`

/** The same picture for the viewer: the small copy shows at once, until the full file loads. */
export function shotMedia(shot: Shot): Media {
  return { ...shot, thumbnailUrl: smallUrl(shot.url), standInUrl: smallUrl(shot.url), standInSide: SMALL_SIDE }
}

/** One picture in a chat. It says when it loads, when it did not load (a tap tries again) and when it no longer exists. */
export function ChatPicture({ shot, open }: { shot: Shot; open: () => void }) {
  const [state, setState] = useState<'loading' | 'ready' | 'failed' | 'gone'>('loading')
  const [attempt, setAttempt] = useState(0)
  const check = useRef<AbortController>(undefined)
  useEffect(() => () => check.current?.abort(), [])
  const again = () => { setState('loading'); setAttempt(value => value + 1) }
  // An image error does not say why. Ask once: a deleted picture is gone for good, and a short drop in the connection is over.
  const ask = () => {
    const control = check.current = new AbortController()
    fetch(smallUrl(shot.url), { signal: control.signal }).then(answer => {
      void answer.body?.cancel()
      if (control.signal.aborted) return
      if (answer.ok && !attempt) again()
      else setState(answer.status === 404 ? 'gone' : 'failed')
    }).catch(() => { if (!control.signal.aborted) setState('failed') })
  }
  // Uploads are deleted after a week, so an old message can name a file that no longer exists.
  if (state === 'gone') return <li className="chat-picture-off"><ImageOff size={16} aria-hidden="true" /><span>{shot.name}</span><span>No longer available</span></li>
  if (state === 'failed') return <li><button type="button" className="chat-picture-off" aria-label={`${shot.name} did not load. Try again`} onClick={again}>
    <RotateCw size={16} aria-hidden="true" /><span>{shot.name}</span><span>Tap to try again</span></button></li>
  return <li><button type="button" aria-label={`View ${shot.name}`} aria-busy={state === 'loading'} onClick={open}>
    <span className="chat-picture">
      <img key={attempt} src={smallUrl(shot.url)} alt="" loading="lazy" decoding="async" onLoad={() => setState('ready')} onError={ask} />
      {state === 'loading' && <span className="chat-picture-wait"><Spinner size={18} /></span>}
    </span>
    <span>{shot.name}</span>
  </button></li>
}
