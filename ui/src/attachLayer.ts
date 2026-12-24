// The composer's + sheet opens in the browser's top layer (popover="manual"), so no chat overlay
// (pins, task chips, agent bubbles) can draw over it, whatever stacking context the composer is in.
// On a wide screen it sits above the + button, or below it when the top of the screen would cut it (New task);
// on a phone the CSS turns it into a bottom sheet.
type Layer = { showPopover?: () => void; style: { setProperty: (name: string, value: string) => void } }
type Anchor = { getBoundingClientRect: () => { left: number; top: number; bottom: number } }

// The height of the full menu, with every row.
const MENU_HEIGHT = 380

export function placeAttachLayer(layer: Layer, anchor: Anchor, viewportHeight: number) {
  layer.showPopover?.()
  const at = anchor.getBoundingClientRect()
  layer.style.setProperty('--attach-left', `${Math.max(8, Math.round(at.left))}px`)
  const above = at.top - 16, under = viewportHeight - at.bottom - 16
  const down = above < MENU_HEIGHT && under > above
  layer.style.setProperty('--attach-top', down ? `${Math.round(at.bottom + 8)}px` : 'auto')
  layer.style.setProperty('--attach-bottom', down ? 'auto' : `${Math.max(8, Math.round(viewportHeight - at.top + 8))}px`)
  layer.style.setProperty('--attach-room', `${Math.round(down ? under : Math.min(above, viewportHeight - 16))}px`)
}
