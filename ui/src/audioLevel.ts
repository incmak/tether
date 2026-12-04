export function audioLevel(value: unknown): number {
  // Daily 0.94 sends undefined before its first worklet value, then strings.
  if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return 0
  const level = Number(value)
  return Number.isFinite(level) ? Math.max(0, Math.min(1, level)) : 0
}
