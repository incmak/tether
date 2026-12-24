import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import './base.css'
import { start } from './wire'

const root = document.getElementById('root')
if (root === null) throw new Error('index.html has no #root')
start()
createRoot(root).render(<StrictMode><App /></StrictMode>)
document.documentElement.dataset['ready'] = '1'     // the script in index.html waits for this
