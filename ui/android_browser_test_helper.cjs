const assert = require('node:assert/strict')

const chrome = 'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
const desktopLinux = {
  userAgent: `Mozilla/5.0 (X11; Linux x86_64) ${chrome}`,
  platform: 'Linux x86_64',
  userAgentMetadata: { platform: 'Linux', platformVersion: '', architecture: 'x86', model: '', mobile: false },
}
const tabletDesktopSite = { ...desktopLinux, platform: 'Linux armv81' }
const androidClientHint = {
  ...desktopLinux,
  userAgent: `Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) ${chrome}`,
  userAgentMetadata: { ...desktopLinux.userAgentMetadata, platform: 'Android' },
}

async function assertBrowserIdentity(target, { userAgent, platform, userAgentMetadata }) {
  const actual = await target.evaluate(() => ({
    userAgent: navigator.userAgent,
    platform: navigator.platform,
    hint: navigator.userAgentData?.platform,
  }))
  assert.deepEqual(actual, { userAgent, platform, hint: userAgentMetadata.platform })
}

module.exports = { desktopLinux, tabletDesktopSite, androidClientHint, assertBrowserIdentity }
