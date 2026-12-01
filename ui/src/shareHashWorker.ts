import { Sha256 } from './sha256'

const BUFFER = 1024 * 1024

self.onmessage = async ({ data: file }: MessageEvent<Blob>) => {
  try {
    const hash = new Sha256()
    for (let offset = 0; offset < file.size; offset += BUFFER) {
      hash.update(new Uint8Array(await file.slice(offset, offset + BUFFER).arrayBuffer()))
    }
    self.postMessage(hash.hex())
  } catch {
    self.postMessage(null)
  }
}
