// Match server/ask_bridge.py MAX_ANSWER and answer_input (Python json.dumps defaults).
export const MAX_ANSWER = 16384

export function pythonJsonLength(answers: Record<string, string | string[]>) {
  const stringLength = (value: string) => {
    const quoted = JSON.stringify(value)
    // Each remaining non-ASCII UTF-16 code unit becomes a six-byte escape.
    return quoted.length + 5 * (quoted.match(/[^\x20-\x7e]/g)?.length ?? 0)
  }
  const entries = Object.entries(answers)
  let length = 2 + 2 * Math.max(0, entries.length - 1) // braces and comma-space separators
  for (const [question, value] of entries) {
    length += stringLength(question) + 2 // colon-space
    length += Array.isArray(value)
      ? 2 + 2 * Math.max(0, value.length - 1) + value.reduce((sum, item) => sum + stringLength(item), 0)
      : stringLength(value)
  }
  return length
}
