import { fileURLToPath } from 'node:url'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { brotliAssets, commitStamp, depsVerified, liveGuard } from './vite.config'

// Tether v2 is its own page at /chat/v2/. It shares only the build and deploy checks with v1,
// so either one can break or go without the other.
export default defineConfig({
  root: fileURLToPath(new URL('./src/v2', import.meta.url)),
  base: '/chat/v2/',
  publicDir: false,
  plugins: [liveGuard, commitStamp, depsVerified, react(), brotliAssets],
  build: { outDir: fileURLToPath(new URL('./dist-v2', import.meta.url)), emptyOutDir: true },
})
