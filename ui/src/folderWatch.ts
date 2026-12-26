import { useEffect } from 'react'
import type { RefObject } from 'react'
import { ApiError } from './api'
import type { Api } from './api'
import { filesUrl } from './files'
import type { FileStat } from './files'

/** Agents and terminals change folders too. Looks at the folder's time every 5 seconds while the screen shows. onChange must be stable. */
export function useFolderWatch(api: Api, path: string, on: boolean, screen: RefObject<HTMLElement | null>, onChange: () => void) {
  useEffect(() => {
    if (!on) return
    const controller = new AbortController()
    let last: number | null | undefined
    const look = async () => {
      if (document.visibilityState !== 'visible' || !screen.current?.offsetParent) return
      try {
        const stat = await api<FileStat>(filesUrl.stat(path), undefined, controller.signal)
        if (last !== undefined && stat.modified !== last) onChange()
        last = stat.modified
      } catch (failure) { if (!controller.signal.aborted && failure instanceof ApiError && failure.status === 404) onChange() }
    }
    void look()
    const timer = setInterval(() => void look(), 5000)
    const again = () => { if (document.visibilityState === 'visible' && screen.current?.offsetParent) onChange() }
    document.addEventListener('visibilitychange', again)
    return () => { clearInterval(timer); controller.abort(); document.removeEventListener('visibilitychange', again) }
  }, [api, path, on, screen, onChange])
}
