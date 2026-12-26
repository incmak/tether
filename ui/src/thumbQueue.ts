// Grid thumbnails load a few at a time, so a big folder never takes every connection to the server.
// While a full picture is open the grid holds: running thumbnail loads stop and start again after it closes.

export interface ThumbJob { start: () => void; stop: () => void }
export const THUMB_LIMIT = 4
const waiting: ThumbJob[] = []
const running = new Set<ThumbJob>()
let holds = 0

function pump() {
  while (!holds && running.size < THUMB_LIMIT && waiting.length) {
    const job = waiting.shift()!
    running.add(job)
    job.start()
  }
}

/** Ask for a turn. Call the result when the load ends or the thumbnail goes away: it frees the turn. */
export function queueThumb(job: ThumbJob): () => void {
  waiting.push(job)
  pump()
  return () => {
    const at = waiting.indexOf(job)
    if (at >= 0) waiting.splice(at, 1)
    if (running.delete(job)) pump()
  }
}

/** Stop thumbnail loads until the result is called. */
export function holdThumbs(): () => void {
  holds++
  const stopped = [...running]
  running.clear()
  waiting.unshift(...stopped)
  stopped.forEach(job => job.stop())
  let held = true
  return () => { if (held) { held = false; holds--; pump() } }
}
