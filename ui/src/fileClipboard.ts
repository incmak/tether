import { useSyncExternalStore } from 'react'

/** Files that wait for a paste. The Files screen and the panel beside a chat share them. */
export interface FileClip { paths: string[]; move: boolean }
let clip: FileClip | null = null
const watchers = new Set<() => void>()
export function setFileClip(next: FileClip | null) { clip = next; for (const tell of watchers) tell() }
const subscribe = (tell: () => void) => { watchers.add(tell); return () => { watchers.delete(tell) } }
export const useFileClip = () => useSyncExternalStore(subscribe, () => clip)
/** What the system clipboard holds after a copy of files. When it holds something else, that copy is out of date. */
export const clipText = (paths: string[]) => paths.join('\n')

/** Items dragged inside Tether. */
export const DRAG_FILES = 'application/x-tether-files'
export const plural = (count: number) => `${count} ${count === 1 ? 'item' : 'items'}`
