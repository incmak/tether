import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { CrashScreen } from './CrashScreen'
import { ZoomBadge } from './ZoomBadge'
import { registerShareWorker } from './shared'
import { reloadOnStaleChunk } from './staleChunk'
import { guardFileDrops } from './chatDrop'
import { HostView } from './HostView'
import { trackFocus } from './hooks'
import { startOutbox } from './outbox'

registerShareWorker()
startOutbox()
reloadOnStaleChunk()
guardFileDrops()
trackFocus()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <CrashScreen>
      <App />
      <ZoomBadge />
      <HostView />
    </CrashScreen>
  </StrictMode>,
)
