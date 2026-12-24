import { useSyncExternalStore } from 'react'
import { world } from './wire'

// Stub until package P6 writes the layout.
export default function App() {
  const now = useSyncExternalStore(world.subscribe, world.get)
  return <p>{now.link.kind} · {now.tabs.size} tabs</p>
}
