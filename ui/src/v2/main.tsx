import { StrictMode, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { applyScheme } from '../schemes'
import App from './App'
import './base.css'
import { start } from './wire'

declare global { interface Window { tetherV2Ready?: true } }     // the script in index.html waits for it

const Ready = () => {
  useEffect(() => { window.tetherV2Ready = true }, [])            // only after a first render without an error
  return null
}

const root = document.getElementById('root')
if (root === null) throw new Error('index.html has no #root')
applyScheme(document.documentElement.dataset['scheme'])          // Mak's colours, read by index.html
start()
createRoot(root).render(<StrictMode><App /><Ready /></StrictMode>)
