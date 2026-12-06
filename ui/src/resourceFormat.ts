// Number and name formats for Settings › Resources.
const GIB = 1024 ** 3
export const bytes = (value: number | null | undefined) => value == null ? '—' : value >= GIB ? `${(value / GIB).toFixed(1)} GB` : `${Math.round(value / 1024 ** 2)} MB`
export const age = (startedAt: number | null) => {
  if (startedAt == null) return null
  const seconds = Math.max(0, Date.now() / 1000 - startedAt)
  return seconds < 90 ? `${Math.round(seconds)} s` : seconds < 5400 ? `${Math.round(seconds / 60)} min` : seconds < 172800 ? `${Math.round(seconds / 3600)} h` : `${Math.round(seconds / 86400)} d`
}
/** A short program name for a command line: the first word without its folder, plus the script for node and python. */
export function program(cmd: string, comm = '') {
  const words = cmd.split(' ').filter(Boolean)
  const base = (word = '') => word.split('/').pop() || word
  const first = base(words[0]) || comm
  if (/^(node|python[\d.]*|bun|deno|ruby|perl)$/.test(first)) {
    // Inline code (python3 -c "...", node -e "...") has no script name: its first word would mislead.
    const inline = words.slice(1).find(word => /^-[ce]$/.test(word) || !word.startsWith('-'))
    if (inline === '-c' || inline === '-e') return `${first} ${inline}`
    const script = words.slice(1).find(word => !word.startsWith('-'))
    if (script) return `${first} ${base(script)}`
  }
  return first
}

