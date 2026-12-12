// Paid sign-ins: today's spend and the daily limit of each one (server: roles.py, spend_guard.py). At the limit, new
// paid launches pause; tabs that run go on. Raising a limit or turning it off needs the passkey. The server decides
// that; this page only says ahead when Save asks for it.
export interface RouteLimit { limit: boolean; usd: number }
export interface RouteSpend {
  name: string; day: string; usd: number; requests: number
  /** The limit in force now. every_day: the limit that comes back at midnight while a today-only limit is in force. */
  limit: boolean; limit_usd: number; every_day: RouteLimit | null
  paused: boolean; reason: string | null
  /** Why today's spend is not the whole spend (an unpriced model, a row Tether cannot read), else null. */
  unknown: string | null
}
export interface SpendLimitsState { paid_signins: string[]; spend: Record<string, RouteSpend> }
export type LimitScope = 'today' | 'every-day'

export const MIN_USD = 1, MAX_USD = 1000  // server/roles.py _usd() and MAX_USD
export const money = (usd: number) => new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(usd)
export const whole = (usd: number) => money(usd).replace(/\.00$/, '')
export const perDay = (limit: RouteLimit) => limit.limit ? `${whole(limit.usd)} a day` : 'no daily limit'
const higher = (old: RouteLimit, next: RouteLimit) => (old.limit && !next.limit) || next.usd > old.usd

/** Whether the server asks for the passkey (roles.route_raises_spend): more than the limit now, or, for every day,
 * more than the every-day limit. */
export function raisesSpend(row: RouteSpend, next: RouteLimit, scope: LimitScope) {
  const now = { limit: row.limit, usd: row.limit_usd }
  return higher(now, next) || (scope === 'every-day' && higher(row.every_day ?? now, next))
}

/** The spend line. Never $0 when the count is not whole: unpriced or unread rows make it a lower bound. */
export function spendText(row: RouteSpend) {
  const of = row.limit ? ` of ${whole(row.limit_usd)}` : ''
  const tail = row.limit ? ' today' : ' today · no limit'
  if (row.unknown) return row.usd > 0 ? `At least ${money(row.usd)}${of}${tail}` : `Spend not known${row.limit ? ` · limit ${whole(row.limit_usd)}` : ''}`
  return `${money(row.usd)}${of}${tail}`
}

export function parseUsd(text: string) {
  const value = Number(text.trim().replace(/^\$/, '').replace(/,/g, ''))
  return text.trim() && Number.isFinite(value) && value >= MIN_USD && value <= MAX_USD ? Math.round(value * 100) / 100 : null
}
