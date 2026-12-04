/** A fetch stream can split UTF-8, CRLF and JSON at separate boundaries. */
export async function* questionFrames(stream: ReadableStream<Uint8Array>, signal?: AbortSignal) {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let previousCR = false
  const abort = () => { void reader.cancel().catch(() => {}) }
  signal?.addEventListener('abort', abort, { once: true })
  try {
    while (true) {
      signal?.throwIfAborted()
      const { done, value } = await reader.read()
      signal?.throwIfAborted()
      let chunk = decoder.decode(value, { stream: !done })
      if (chunk) {
        if (previousCR && chunk.startsWith('\n')) chunk = chunk.slice(1)
        previousCR = chunk.endsWith('\r')
        buffer += chunk.replace(/\r\n?/g, '\n')
      }
      let end
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, end)
        buffer = buffer.slice(end + 2)
        let name = 'message'
        const lines: string[] = []
        for (const line of frame.split('\n')) {
          const colon = line.indexOf(':')
          if (colon < 1) continue
          const field = line.slice(0, colon)
          const content = line.slice(colon + 1).replace(/^ /, '')
          if (field === 'event') name = content
          if (field === 'data') lines.push(content)
        }
        if (lines.length) yield { name, data: lines.join('\n') }
      }
      if (done) break
    }
  } finally {
    signal?.removeEventListener('abort', abort)
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
