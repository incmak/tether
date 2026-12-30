import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { execFileSync, spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, extname, resolve } from 'node:path'
import { brotliCompressSync, constants } from 'node:zlib'
import { uiNames } from './uiNames'

const liveGuard: Plugin = {
  name: 'live-guard',
  apply: 'build',
  configResolved(config) {
    const outDir = resolve(config.root, config.build.outDir)
    if (existsSync(resolve(outDir, '.live-ui'))) {
      throw new Error('This folder is the live Tether UI. Build to another folder (vite build --outDir <dir>), then run scripts/deploy-ui.py <dir> ui/dist.')
    }
  },
}

// B92: write the commit this build came from to .build-commit. scripts/deploy-ui.py refuses a build whose commit does
// not contain the live commit, so a build from an older base cannot remove deployed work. Read at the start of the
// build. Dirty: tracked changes anywhere (ui/src imports server/ui_manifest.json) or new files under ui/.
type Git = (args: string[]) => string
export function buildStamp(root: string, git: Git = args => execFileSync('git', args, { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] })) {
  try {
    const commit = git(['rev-parse', 'HEAD']).trim()
    const lines = [...git(['status', '--porcelain', '--untracked-files=no']).split('\n'),
      ...git(['status', '--porcelain', '--untracked-files=all', '--', '.']).split('\n').filter(line => line.startsWith('??'))]
    const changes = [...new Set(lines.filter(Boolean).map(line => line.slice(3)))]
    return { commit, dirty: changes.length > 0, changes: changes.slice(0, 20) }
  } catch {
    return null  // not a git checkout: no stamp, and deploy-ui.py refuses the build unless --force
  }
}
let stamp: ReturnType<typeof buildStamp> = null
const commitStamp: Plugin = {
  name: 'commit-stamp',
  apply: 'build',
  configResolved(config) { stamp = buildStamp(config.root) },
  writeBundle(options) { if (options.dir && stamp) writeFileSync(resolve(options.dir, '.build-commit'), JSON.stringify(stamp) + '\n') },
}

// B1978: what each update changes, in plain words. A commit that changes something a user can notice has a line
// "What's new: SENTENCE" for each change (AGENTS.md). The build writes the newest ones to updates.json, with the notes of
// the release that it contains (docs/releases/). The page also holds the ids (src/releaseNotes.ts), so an open page
// can tell which changes are new to it. `released`: the last version already has the change.
const UPDATES_KEPT = 60
export function updateNotes(root: string, git: Git = args => execFileSync('git', args, { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] })) {
  const read = (file: string) => { try { return readFileSync(resolve(root, '..', file), 'utf8') } catch { return '' } }
  const version = read('VERSION').trim()
  let date = ''
  let updates: { id: string; date: string; text: string; released: boolean }[] | null = null
  try {
    const [bump, bumped] = git(['log', '-1', '--format=%H %cs', '--', ':/VERSION']).trim().split(' ')
    const log = (range: string) => git(['log', `-${UPDATES_KEPT}`, "--grep=^What's new: ", '--format=%h%x1f%cs%x1f%B%x1e', '--abbrev=12', range])
      .split('\x1e').map(record => record.trim().split('\x1f')).filter(parts => parts.length === 3)
    const since = new Set(log(bump ? `${bump}..HEAD` : 'HEAD').map(([id]) => id))
    updates = log('HEAD').flatMap(([id, day, message]) => [...message.matchAll(/^What's new: +(.+)$/gm)]
      .map(line => ({ id, date: day, text: line[1].trim(), released: !since.has(id) }))).slice(0, UPDATES_KEPT)
    date = bumped ?? ''
  } catch { /* Not a git checkout: the page says that the list is not available. */ }
  return { release: version ? { version, date, notes: read(`docs/releases/v${version}.md`) } : null, updates }
}
const whatsNew: Plugin = {
  name: 'whats-new',
  config(config) {
    const notes = updateNotes(resolve(config.root ?? '.'))
    updatesJson = JSON.stringify(notes)
    return { define: { __TETHER_UPDATES__: JSON.stringify([...new Set(notes.updates?.map(item => item.id))]) } }
  },
  generateBundle() { this.emitFile({ type: 'asset', fileName: 'updates.json', source: updatesJson }) },
}
let updatesJson = ''

// B1765: `pnpm store status` reads and hashes every installed package file, about 1 GB here. With a cold disk cache it
// takes 9 s on an idle disk and more when other work reads the disk, so this limit only stops a hung pnpm.
const PNPM_LIMIT_S = 120

const packageEnv = ['PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR',
  'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME']

function dependencyStamp(root: string, warn: (message: string) => void) {
  const env: NodeJS.ProcessEnv = { NO_COLOR: '1' }
  for (const key of packageEnv) if (process.env[key] !== undefined) env[key] = process.env[key]
  function pnpm(args: string[]) {
    const result = spawnSync('pnpm', args, { cwd: root, env, encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'], timeout: PNPM_LIMIT_S * 1000, killSignal: 'SIGKILL' })
    if (result.status === 0) return result.stdout.trim()
    const timedOut = (result.error as NodeJS.ErrnoException | undefined)?.code === 'ETIMEDOUT'
    const error = (timedOut ? `not finished after ${PNPM_LIMIT_S} s, stopped. Rebuild when the server is less busy` : result.error?.message) || result.stderr.trim() || result.stdout.trim() || `exit status ${result.status}`
    warn(`pnpm ${args.join(' ')} failed: ${error.split(/\r?\n/, 1)[0]}`)
    return null
  }
  if (pnpm(['store', 'status']) === null) return null
  const pnpmVersion = pnpm(['--version'])
  return pnpmVersion === null ? null : { pnpmVersion, time: new Date().toISOString() }
}

let depsRoot = ''
let depsStamp: ReturnType<typeof dependencyStamp> | undefined
export const depsVerified: Plugin = {
  name: 'deps-verified',
  apply: 'build',
  configResolved(config) { depsRoot = config.root },
  buildStart() { depsStamp = undefined },
  writeBundle(options) {
    if (!options.dir) return
    // Check after bundling, and reuse the result if the build writes more than one output.
    if (depsStamp === undefined) depsStamp = dependencyStamp(depsRoot, message => this.warn(message))
    const file = resolve(options.dir, '.deps-verified')
    if (depsStamp) writeFileSync(file, JSON.stringify(depsStamp) + '\n')
    else rmSync(file, { force: true })  // Also clear proof from builds that preserve their output folder.
  },
}

// Copy from the installed versions so dev and production use the same local assets.
const vadAssets = {
  name: 'vad-assets',
  configResolved(config: { publicDir: string }) {
    const require = createRequire(import.meta.url)
    const vad = require.resolve('@ricky0123/vad-web')
    const runtime = createRequire(vad)
    const target = resolve(config.publicDir, 'vad')
    mkdirSync(target, { recursive: true })
    for (const name of ['silero_vad_v5.onnx', 'vad.worklet.bundle.min.js']) {
      copyFileSync(resolve(dirname(vad), name), resolve(target, name))
    }
    for (const name of ['ort-wasm-simd-threaded.wasm', 'ort-wasm-simd-threaded.mjs']) {
      copyFileSync(runtime.resolve(`onnxruntime-web/${name}`), resolve(target, name))
    }
  },
}

// Move the app stylesheet from <head> to the end of <body>. A head stylesheet blocks all paint, so on 3G the
// boot screen in index.html stayed blank until the CSS arrived. A body stylesheet still holds the module
// script until it loads, so React never renders unstyled.
const bodyStylesheet = {
  name: 'body-stylesheet',
  apply: 'build' as const,
  transformIndexHtml: {
    order: 'post' as const,
    handler(html: string) {
      const links: string[] = []
      const out = html.replace(/\s*<link rel="stylesheet"[^>]*>/g, (tag) => { links.push(tag.trim()); return '' })
      return out.replace('</body>', `  ${links.join('\n    ')}\n  </body>`)
    },
  },
}

// B26: write a .br file next to each hashed text asset of 1 KB or more. The server sends it to browsers that accept br
// (server.py serve_chat_ui). Built once at the highest quality, so the server never compresses these files.
const BROTLI_TYPES = new Set(['.js', '.mjs', '.css', '.svg', '.json'])
export function brotliFiles(dir: string) {
  const written: string[] = []
  if (!existsSync(dir)) return written
  for (const name of readdirSync(dir)) {
    const file = resolve(dir, name)
    if (!BROTLI_TYPES.has(extname(name)) || statSync(file).size < 1024) continue
    const data = readFileSync(file)
    const packed = brotliCompressSync(data, { params: { [constants.BROTLI_PARAM_QUALITY]: 11, [constants.BROTLI_PARAM_SIZE_HINT]: data.length } })
    if (packed.length < data.length) { writeFileSync(`${file}.br`, packed); written.push(name) }
  }
  return written
}
const brotliAssets: Plugin = {
  name: 'brotli-assets',
  apply: 'build',
  writeBundle(options) { if (options.dir) brotliFiles(resolve(options.dir, 'assets')) },
}

// B26: packages that the first screen loads go to one `vendor` chunk. A deploy changes the app code, not the packages,
// so phones keep the cached vendor chunk and download only the app chunk again. Packages that only lazy chunks use
// (pdf.js, xlsx, voice) stay out of it, so the first load does not grow. lucide-react stays out too: its index imports
// every icon, and the Sheets icon search loads all of them lazily, so a vendor chunk would pull 1.2 MB of icons in.
type ModuleInfo = { isEntry: boolean; importers: readonly string[] } | null
export function vendorChunk(id: string, getModuleInfo: (id: string) => ModuleInfo, seen = new Map<string, boolean>()): string | undefined {
  if (!id.includes('/node_modules/') || id.includes('/node_modules/lucide-react/')) return undefined
  const fromEntry = (module: string): boolean => {
    const known = seen.get(module)
    if (known !== undefined) return known
    seen.set(module, false)  // a cycle does not prove a static path
    const info = getModuleInfo(module)
    const result = !!info && (info.isEntry || info.importers.some(fromEntry))
    seen.set(module, result)
    return result
  }
  return fromEntry(id) ? 'vendor' : undefined
}
const vendorSeen = new Map<string, boolean>()

// B26: write the files of each lazy panel into index.html, so lazyPanels.ts can prefetch them into the HTTP cache with
// <link rel="prefetch">. A prefetch does not run Vite's import helper, so a failed prefetch cannot fire
// `vite:preloadError` (a page reload) or leave a stylesheet that Vite thinks it already loaded.
export const PANELS: Record<string, string> = { explorer: '/src/Explorer.tsx', explorerPhone: '/src/ExplorerPhone.tsx', share: '/src/Share.tsx' }
type OutChunk = { type: 'chunk'; fileName: string; isEntry: boolean; facadeModuleId: string | null; imports: string[]; viteMetadata?: { importedCss: Set<string> } }
type OutBundle = Record<string, OutChunk | { type: 'asset' }>
export function panelFiles(bundle: OutBundle, base: string) {
  const chunks = new Map<string, OutChunk>()
  for (const item of Object.values(bundle)) if (item.type === 'chunk') chunks.set(item.fileName, item)
  const closure = (start: string[], into = new Set<string>()) => {
    for (const name of start) {
      if (into.has(name) || !chunks.has(name)) continue
      into.add(name)
      closure(chunks.get(name)!.imports, into)
    }
    return into
  }
  const boot = closure([...chunks.values()].filter(chunk => chunk.isEntry).map(chunk => chunk.fileName))
  const out: Record<string, string[]> = {}
  for (const [key, source] of Object.entries(PANELS)) {
    const panel = [...chunks.values()].find(chunk => chunk.facadeModuleId?.endsWith(source))
    if (!panel) continue
    const files: string[] = []
    for (const name of closure([panel.fileName])) {
      if (boot.has(name)) continue
      files.push(name, ...(chunks.get(name)!.viteMetadata?.importedCss ?? []))
    }
    out[key] = [...new Set(files)].map(name => base + name)
  }
  return out
}
const panelManifest: Plugin = {
  name: 'panel-manifest',
  apply: 'build',
  transformIndexHtml: {
    order: 'post',
    handler(html, context) {
      if (!context.bundle) return html
      const json = JSON.stringify(panelFiles(context.bundle as unknown as OutBundle, '/chat/')).replaceAll('<', '\\u003c')
      return html.replace('</head>', `  <script type="application/json" id="panel-files">${json}</script>\n  </head>`)
    },
  },
}

// Keep the full chunk list in its own hashed file. The entry page only needs the startup assets.
let shellAssets: { file: string; urls: string[] } | undefined
const shellManifest: Plugin = {
  name: 'shell-manifest',
  apply: 'build',
  transformIndexHtml: {
    order: 'post',
    handler(html, context) {
      if (!context.bundle) return html
      const urls = Object.keys(context.bundle).filter(name => name.startsWith('assets/')).sort().map(name => '/chat/' + name)
      const boot = [...new Set([...html.matchAll(/(?:src|href)="(\/chat\/assets\/[^"]+)"/g)].map(match => match[1]))]
      const version = createHash('sha256').update(html).update(JSON.stringify(urls)).digest('hex').slice(0, 16)
      shellAssets = { file: `assets/tether-shell-${version.slice(0, 8)}.json`, urls }
      const json = JSON.stringify({ version, boot, assets: '/chat/' + shellAssets.file }).replaceAll('<', '\\u003c')
      return html.replace('</head>', `  <script type="application/json" id="tether-shell">${json}</script>\n  </head>`)
    },
  },
  writeBundle(options) {
    if (options.dir && shellAssets) writeFileSync(resolve(options.dir, shellAssets.file), JSON.stringify(shellAssets.urls))
  },
}

// UI usage (server/ui_usage.py): the words of the UI code, one per line, in ui-words.txt. Before the server stores a
// label such as "Restore <tab name>", it keeps only these words and makes the others "…". The JS files already hold
// these words, so the list shows nothing new. Comments are left out; camelCase names add their parts too.
export function uiWords(dir: string) {
  const words = new Set<string>()
  for (const name of readdirSync(dir, { recursive: true }) as string[]) {
    if (!/\.tsx?$/.test(name) || /(^|\/)test[_-]|\.test\./.test(name)) continue
    const code = readFileSync(resolve(dir, name), 'utf8').replace(/\/\*[\s\S]*?\*\/|(^|[^:'"`\\])\/\/.*$/gm, '$1')  // no comments
    for (const word of code.match(/\p{L}+/gu) ?? []) {
      words.add(word.toLowerCase())
      for (const part of word.match(/\p{Lu}?\p{Ll}+|\p{Lu}+(?!\p{Ll})/gu) ?? []) words.add(part.toLowerCase())
    }
  }
  return [...words].sort().join('\n') + '\n'
}
let wordsSource = ''
const usageWords: Plugin = {
  name: 'ui-words',
  apply: 'build',
  configResolved(config) { wordsSource = resolve(config.root, 'src') },
  writeBundle(options) { if (options.dir) writeFileSync(resolve(options.dir, 'ui-words.txt'), uiWords(wordsSource)) },
}

export default defineConfig({
  base: '/chat/',
  plugins: [liveGuard, commitStamp, whatsNew, depsVerified, uiNames(), react(), tailwindcss(), vadAssets, bodyStylesheet, panelManifest, shellManifest, brotliAssets, usageWords],
  build: {
    rollupOptions: { output: { manualChunks: (id, { getModuleInfo }) => vendorChunk(id, getModuleInfo, vendorSeen) } },
  },
  server: {
    proxy: { '/mobile': { target: 'http://127.0.0.1:7683', changeOrigin: false } },
  },
})
