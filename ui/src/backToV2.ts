/** Tether v2 opens v1 pages with ?ui=v1. Such a page offers the way back; any other v1 page has no v2 button here. */
export const backToV2 = new URLSearchParams(globalThis.location?.search).get('ui') === 'v1' ? () => location.assign('/chat/v2/') : undefined
