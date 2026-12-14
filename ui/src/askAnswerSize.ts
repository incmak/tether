import type { StructuredAnswer } from './api'

// Match server/ask_bridge.py MAX_ANSWER and answer_input (Python json.dumps defaults).
export const MAX_ANSWER = 16384

export function pythonJsonLength(answers: Record<string, string | string[] | StructuredAnswer>) {
  const stringLength = (value: string) => {
    const quoted = JSON.stringify(value)
    // Each remaining non-ASCII UTF-16 code unit becomes a six-byte escape.
    return quoted.length + 5 * (quoted.match(/[^\x20-\x7e]/g)?.length ?? 0)
  }
  const valueLength = (value: string | string[] | StructuredAnswer): number => {
    if (typeof value === 'string') return stringLength(value)
    if (Array.isArray(value)) {
      return 2 + 2 * Math.max(0, value.length - 1) + value.reduce((sum, item) => sum + stringLength(item), 0)
    }
    const fields: [string, string | string[]][] = []
    if (value.selected !== undefined) fields.push(['selected', value.selected])
    if (value.other !== undefined) fields.push(['other', value.other])
    let size = 2 + 2 * Math.max(0, fields.length - 1)
    for (const [k, v] of fields) size += stringLength(k) + 2 + valueLength(v)
    return size
  }
  const entries = Object.entries(answers)
  let length = 2 + 2 * Math.max(0, entries.length - 1) // braces and comma-space separators
  for (const [question, value] of entries) {
    length += stringLength(question) + 2 // colon-space
    length += valueLength(value)
  }
  return length
}
