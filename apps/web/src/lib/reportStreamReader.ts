type ObjectRole = 'envelope' | 'summary' | 'paragraphs' | 'paragraph' | 'other'
type Container = { array: boolean; role: ObjectRole; key: string; wantsKey: boolean }

/** Replayed prefixes keep their earlier text; distinct phases remain in reading order. */
export function keepReceived(previous: string, next: string) {
  if (!next || previous.startsWith(next) || previous.endsWith(next)) return previous
  if (!previous || next.startsWith(previous)) return next
  return previous + '\n\n' + next
}

/** Read only authored narrative strings from the streamed structured Decision. */
export class ReportStreamReader {
  private stack: Container[] = []
  private reading: 'key' | 'summary' | 'paragraph' | 'ignored' | null = null
  private key = ''
  private escaped = false
  private unicode: string | null = null
  private completed = ''
  private summary = ''
  private paragraphs: string[] = []

  push(fragment: string) {
    for (const char of fragment) {
      const parent = this.stack.at(-1)
      if (this.reading !== null) {
        if (this.unicode !== null) {
          this.unicode += char
          if (this.unicode.length === 4) {
            if (/^[0-9a-f]{4}$/i.test(this.unicode)) this.append(String.fromCharCode(parseInt(this.unicode, 16)))
            this.unicode = null
          }
        } else if (this.escaped) {
          this.escaped = false
          if (char === 'u') this.unicode = ''
          else this.append(({ n: '\n', r: '\r', t: '\t', b: '\b', f: '\f' } as Record<string, string>)[char] ?? char)
        } else if (char === '\\') this.escaped = true
        else if (char === '"') {
          if (this.reading === 'key' && parent) { parent.key = this.key; parent.wantsKey = false }
          this.reading = null
        } else this.append(char)
        continue
      }
      if (char === '{' || char === '[') {
        if (!parent && (this.summary || this.paragraphs.length)) {
          this.completed = this.text()
          this.summary = ''
          this.paragraphs = []
        }
        let role: ObjectRole = 'other'
        if (!parent || (parent.role === 'envelope' && ['action', 'decision', 'draft', 'proposal', 'result'].includes(parent.key))) role = 'envelope'
        if (parent?.role === 'envelope' && parent.key === 'report_summary') role = 'summary'
        if (parent?.role === 'envelope' && parent.key === 'report_paragraphs' && char === '[') role = 'paragraphs'
        if (parent?.role === 'paragraphs' && char === '{') role = 'paragraph'
        this.stack.push({ array: char === '[', role, key: '', wantsKey: char === '{' })
      } else if (char === ']' || char === '}') this.stack.pop()
      else if (char === ',' && parent && !parent.array) { parent.wantsKey = true; parent.key = '' }
      else if (char === '"') {
        this.key = ''
        if (parent?.wantsKey) this.reading = 'key'
        else if (parent?.key === 'text' && parent.role === 'summary') { this.reading = 'summary'; this.summary = '' }
        else if (parent?.key === 'text' && parent.role === 'paragraph') { this.reading = 'paragraph'; this.paragraphs.push('') }
        else this.reading = 'ignored'
      }
    }
  }

  private append(value: string) {
    if (this.reading === 'key') this.key += value
    if (this.reading === 'summary') this.summary += value
    if (this.reading === 'paragraph') this.paragraphs[this.paragraphs.length - 1] += value
  }

  text() {
    const current = [this.summary, ...this.paragraphs.filter(value => value !== this.summary)].filter(Boolean).join('\n\n')
    return keepReceived(this.completed, current)
  }
}
