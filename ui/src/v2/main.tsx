import { StrictMode, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import './base.css'                    // first: every other sheet builds on it
import App from './App'
import { start } from './wire'

declare global { interface Window { tetherV2Ready?: true } }     // the script in index.html waits for it

const Ready = () => {
  useEffect(() => { window.tetherV2Ready = true }, [])            // only after a first render without an error
  return null
}

const root = document.getElementById('root')
if (root === null) throw new Error('index.html has no #root')
start()
createRoot(root).render(<StrictMode><App /><Ready /></StrictMode>)
