// Fixed names for labels that hold names (B120). The build (uiNames.ts) wraps a label such as `Pin ${title}` in
// uiName(shown, 'Pin …'), and the usage log (uiUsage.ts) stores the fixed name, so the person's names never reach it.
// The lookup is by the shown text, so it also works when a component gets the label as a prop.
const names = new Map<string, string>()
const MAX = 50_000  // the oldest go first; a render puts its labels at the end again

export function uiName<T>(shown: T, fixed?: string): T {
  if (typeof shown !== 'string' || fixed === undefined) return shown
  names.delete(shown)
  names.set(shown, fixed)
  if (names.size > MAX) names.delete(names.keys().next().value!)
  return shown
}

export const fixedName = (text: string | null) => text === null ? null : names.get(text) ?? text
