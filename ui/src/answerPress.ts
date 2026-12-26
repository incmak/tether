// Shared press-start identity for answer buttons across every answer surface.
// Lives outside keyed rows/components so a replacement or row shift between
// pointerdown/keydown and click/touchEnd never drops the press that started.
let active: { target: EventTarget; identity: string; payload?: unknown } | null = null

export function beginAnswerPress<T = undefined>(target: EventTarget | null | undefined, identity: string, payload?: T) {
  if (target) active = { target, identity, payload }
}

export function clearAnswerPress(target: EventTarget | null | undefined) {
  if (target && active?.target === target) active = null
}

/** Consume the active press on click. Returns `{ ok: false }` if a press started on a different identity. */
export function takeAnswerPress<T = undefined>(identity: string): { ok: true; payload?: T } | { ok: false } {
  const started = active
  active = null
  if (started && started.identity !== identity) return { ok: false }
  return { ok: true, payload: started?.payload as T | undefined }
}
