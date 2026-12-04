// Readable tones of a scheme's accent. The accent itself is for borders, focus rings, icons and marks (3:1).
// Text needs 4.5:1 (WCAG 2.2 AA, 1.4.3), so text on an accent fill, and accent-colored text, use these tones.
// Each tone is the accent moved toward black or white by the smallest step that passes: the hue stays.

const channel = (hex: string, at: number) => {
  const value = parseInt(hex.slice(at, at + 2), 16) / 255
  return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
}
export const luminance = (hex: string) => 0.2126 * channel(hex, 1) + 0.7152 * channel(hex, 3) + 0.0722 * channel(hex, 5)
export function contrast(one: string, two: string) {
  const [a, b] = [luminance(one), luminance(two)].sort((x, y) => y - x)
  return (a + 0.05) / (b + 0.05)
}
/** `share` of one color over another, like color-mix(in srgb, one share%, two). Colors are #rrggbb. */
export const mix = (one: string, two: string, share: number) =>
  '#' + [1, 3, 5].map(at => Math.round(parseInt(one.slice(at, at + 2), 16) * share + parseInt(two.slice(at, at + 2), 16) * (1 - share)).toString(16).padStart(2, '0')).join('')

export const TEXT_CONTRAST = 4.5
export const MARK_CONTRAST = 3   // a mark that carries meaning, such as a color dot (WCAG 2.2 AA, 1.4.11)
export const HOVER_SHARE = 0.86  // controls.css: --accent-hover is 86% fill, 14% black
export const TINT_SHARE = 0.16   // the strongest accent tint that carries accent text (badges, pills, counts)

function nearest(accent: string, passes: (tone: string) => boolean) {
  for (let step = 0; step <= 100; step++) {
    for (const end of ['#000000', '#ffffff']) {
      const tone = mix(end, accent, step / 100)
      if (passes(tone)) return tone
    }
  }
  return accent
}

/** The fill of a filled control. Text in `accentText` reads on it, and on its hover shade. */
export const accentFill = (accent: string, accentText: string) =>
  nearest(accent, tone => contrast(tone, accentText) >= TEXT_CONTRAST && contrast(mix(tone, '#000000', HOVER_SHARE), accentText) >= TEXT_CONTRAST)

/** Tab and session colors (Organize.tsx): a darker set for light themes and a lighter set for dark themes. App.css holds
 *  the same values for the built-in surfaces (test_contrast.cjs checks that they match). */
export const TAG_TONES = {
  light: { red: '#ce2c31', orange: '#cc4e00', yellow: '#ab6400', green: '#218358', blue: '#0d74ce', purple: '#8145b5' },
  dark: { red: '#ff9592', orange: '#ffa057', yellow: '#ffca16', green: '#3dd68c', blue: '#70b8ff', purple: '#d19dff' },
} as const

/** A color mark, such as a tag dot, that reads on each surface. When no tone reads on all of them, the color stays as it is. */
export const markTone = (colour: string, surfaces: string[]) =>
  nearest(colour, tone => surfaces.every(surface => contrast(tone, surface) >= MARK_CONTRAST))

/** The tints that rows paint over the sidebar (App.css .picked and .drop-over, HelperTabs.css .task-row.needs.child). */
export const MARK_TINTS = { picked: 0.14, drop: 0.12, needs: 0.13 }
/** A tint as the browser paints it: each channel lands on one side of the exact mix (214 or 215 for 214.58), so a mark
 *  on it must read on both. */
const blended = (one: string, two: string, share: number) => [Math.floor, Math.ceil].map(round =>
  '#' + [1, 3, 5].map(at => round(parseInt(one.slice(at, at + 2), 16) * share + parseInt(two.slice(at, at + 2), 16) * (1 - share)).toString(16).padStart(2, '0')).join(''))
export type MarkGround = 'page' | 'sidebar' | 'hover' | 'picked' | 'pickedPage' | 'drop' | 'needs'
/** The grounds a tag dot or swatch sits on in a layout theme, each with the colours it must read on. A swatch is on the
 *  page ground (a dialog), and its tick is --bg, so the page ground holds --bg. A picked tab is tinted over the sidebar,
 *  or over the page when it is the open tab on its pill. */
export const markGrounds = (t: { bg: string; surface: string; sidebar: string; hover: string; accent: string; attention: string }): Record<MarkGround, string[]> => ({
  page: [t.bg, t.surface], sidebar: [t.sidebar], hover: [t.hover],
  picked: blended(t.accent, t.sidebar, MARK_TINTS.picked), pickedPage: blended(t.accent, t.bg, MARK_TINTS.picked),
  drop: blended(t.accent, t.sidebar, MARK_TINTS.drop), needs: blended(t.attention, t.sidebar, MARK_TINTS.needs),
})
/** A tag colour's tone on each ground. It keeps one tone on all grounds when one reaches 3:1 on every ground. Else each
 *  ground gets the nearest tone that reaches 3:1 on that ground alone: a white page and a #555555 sidebar have no common
 *  tone (B858). A ground of one colour always has a tone, as black or white reaches 4.58:1 on any colour. The page
 *  ground has one in every layout the importer accepts: its text reads (4.5:1) on both bg and surface. */
export function groundTones(colour: string, grounds: Record<MarkGround, string[]>): Record<MarkGround, string> {
  const all = Object.values(grounds).flat()
  const shared = markTone(colour, all)
  const one = all.every(surface => contrast(shared, surface) >= MARK_CONTRAST)
  return Object.fromEntries(Object.entries(grounds).map(([ground, colours]) => [ground, one ? shared : markTone(colour, colours)])) as Record<MarkGround, string>
}

/** Accent-colored text. It reads on each surface, and on an accent tint of each surface. */
export const accentInk = (accent: string, surfaces: string[]) =>
  nearest(accent, tone => surfaces.every(surface => contrast(tone, surface) >= TEXT_CONTRAST && contrast(tone, mix(accent, surface, TINT_SHARE)) >= TEXT_CONTRAST))
