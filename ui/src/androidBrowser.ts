export function isAndroidBrowser(nav: Pick<Navigator, 'userAgent' | 'platform'> & { userAgentData?: { platform?: string } }): boolean {
  // Android keeps "Linux armv81" in desktop-site mode. The digit 1 distinguishes it from ARM Linux's "armv8l".
  return /Android/i.test(nav.userAgent) ||
    nav.userAgentData?.platform === 'Android' ||
    nav.platform === 'Linux armv81'
}
