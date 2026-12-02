import type { Screen } from './Rail'

export type WorkspaceScreen = Extract<Screen, 'chats' | 'terminals'>
export type WorkspaceDestination = { screen: WorkspaceScreen; pane?: string; focus?: boolean }
type Destination = Screen | WorkspaceDestination

export const isWorkspaceScreen = (screen: Screen): screen is WorkspaceScreen => screen === 'chats' || screen === 'terminals'

export function screenDestination(screen: Screen, pane?: string, focus = false): Destination {
  return isWorkspaceScreen(screen) ? { screen, pane, focus } : screen
}

/** Compact Files and Share return to the active workspace via the same destination as the rail. */
export function choosePhoneScreen(screen: Screen, setScreen: (destination: Destination) => void) {
  setScreen(screenDestination(screen))
}
