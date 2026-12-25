// Readable tones of a scheme's accent. The accent itself is for borders, focus rings, icons and marks (3:1).
// Text needs 4.5:1 (WCAG 2.2 AA, 1.4.3), so text on an accent fill, and accent-colored text, use these tones.
// Each tone is the accent moved toward black or white by the smallest step that passes: the hue stays.

const channel = (hex: string, at: number) => {
  const value = parseInt(hex.slice(at, at + 2), 16) / 255
  return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
}
export const luminance = (hex: string) => 0.2126 * channel(hex, 1) + 0.7152 * channel(hex, 3) + 0.0722 * channel(hex, 5)
export function contrast(one: string, two: string) {
  const first = luminance(one), second = luminance(two), a = Math.max(first, second), b = Math.min(first, second)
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

/** A tag color's tone in a layout theme. A dot has a ring of --bg (App.css .tag-dot), and a swatch sits on --bg or
 *  --surface with a --bg tick, so the tone reads on bg and surface. It also reads on every surface when one tone can; a
 *  white page with a #555555 sidebar has none, and then the ring carries the dot. The surfaces start with bg. */
export function layoutTagTone(colour: string, bg: string, surface: string, surfaces: string[]) {
  const every = markTone(colour, surfaces)
  return surfaces.every(ground => contrast(every, ground) >= MARK_CONTRAST) ? every : markTone(colour, [bg, surface])
}

/** Accent-colored text. It reads on each surface, and on an accent tint of each surface. */
export const accentInk = (accent: string, surfaces: string[]) =>
  nearest(accent, tone => surfaces.every(surface => contrast(tone, surface) >= TEXT_CONTRAST && contrast(tone, mix(accent, surface, TINT_SHARE)) >= TEXT_CONTRAST))
