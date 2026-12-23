// The composer puts an upload's path into the message (server/uploads.py). Only image files count as pictures; other files stay as text.
export const UPLOAD = /(^|\s)(\S*\/mobile-tmux\/uploads\/[A-Za-z0-9._-]+\.(?:png|jpe?g|gif|webp))(?=\s|$)/gi

export function imagesOnly(text: string): boolean {
  const { paths, rest } = uploadImageParts(text)
  return paths.length > 0 && !rest
}

export function uploadImageParts(text: string) {
  const paths: string[] = []
  const rest = text.replace(UPLOAD, (_, before: string, path: string) => { paths.push(path); return before })
  return { paths, rest: rest.trim() }
}
