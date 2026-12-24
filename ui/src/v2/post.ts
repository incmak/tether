// Sends a write that the server prepared. The page adds only the fields that Mak typed or picked.
import type { Post } from './types'
import { request } from './wire'
import type { Body, Reply } from './wire'

export const send = async (post: Post, add: Body, signal?: AbortSignal): Promise<Reply> => {
  if (!post.path.startsWith('/mobile/api/')) return { status: 400, why: 'Tether v2 does not send to this address.', body: {} }
  return request(post.path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Codex-Mobile': '1', 'X-Tether-Client': 'web' },
    body: JSON.stringify({ ...post.body, ...add }),
    ...(signal ? { signal } : {}),
  })
}
