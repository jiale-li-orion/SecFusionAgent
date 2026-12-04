import { build } from 'vite'

export async function loadPresentationModule(entry) {
  const result = await build({
    configFile: false,
    logLevel: 'error',
    build: { ssr: entry, write: false },
  })
  const chunk = result.output.find(item => item.type === 'chunk' && item.isEntry)
  return import(`data:text/javascript;base64,${Buffer.from(chunk.code).toString('base64')}`)
}
