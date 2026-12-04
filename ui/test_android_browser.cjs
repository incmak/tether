const assert = require('node:assert/strict')
const path = require('node:path')
const { test } = require('node:test')
const { runInNewContext } = require('node:vm')
const { buildSync } = require('esbuild')
const { desktopLinux, tabletDesktopSite, androidClientHint } = require('./android_browser_test_helper.cjs')

const { outputFiles } = buildSync({
  entryPoints: [path.join(__dirname, 'src/androidBrowser.ts')],
  bundle: true, format: 'iife', globalName: 'androidBrowser', write: false,
})
const { isAndroidBrowser } = runInNewContext(`${outputFiles[0].text}\nandroidBrowser`)

const linux = { userAgent: desktopLinux.userAgent, platform: desktopLinux.platform, userAgentData: { platform: 'Linux' } }
const cros = { ...linux, userAgent: androidClientHint.userAgent, userAgentData: { platform: 'Chrome OS' } }
const safari = { userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15', platform: 'MacIntel' }

const cases = [
  ['Pixel UA', { userAgent: 'Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36', platform: 'Linux armv8l' }, true],
  ['tablet desktop-site UA', { ...linux, platform: tabletDesktopSite.platform }, true],
  ['tablet with ChromeOS UA', { ...cros, platform: tabletDesktopSite.platform }, true],
  ['Android client hint alone', { ...cros, userAgentData: { platform: 'Android' } }, true],
  ['Firefox Android desktop mode', { userAgent: 'Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0', platform: tabletDesktopSite.platform }, true],
  ['desktop Linux Chrome', linux, false],
  ['touch-only desktop Linux', { ...linux, maxTouchPoints: 10 }, false],
  ['ARM Linux with a letter L', { ...linux, platform: 'Linux armv8l' }, false],
  ['ARM Linux aarch64', { ...linux, platform: 'Linux aarch64' }, false],
  ['Mac', { ...safari, userAgentData: { platform: 'macOS' } }, false],
  ['Windows', { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', platform: 'Win32', userAgentData: { platform: 'Windows' } }, false],
  ['ChromeOS', cros, false],
  ['iPad Safari desktop UA', { ...safari, maxTouchPoints: 5 }, false],
]

for (const [name, navigator, android] of cases) {
  test(name, () => assert.equal(isAndroidBrowser(navigator), android))
}
