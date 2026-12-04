import { Fragment, type ReactNode } from 'react'

type Block = { kind: 'paragraph' | 'quote' | 'code' | 'heading'; text: string; level?: number } |
  { kind: 'list'; ordered: boolean; start: number; items: string[] } | { kind: 'line' }
type KnownLinks = ReadonlyMap<string, { url: string; title: string }>

const heading = /^ {0,3}(#{1,6})\s+(.+)$/
const fence = /^ {0,3}(\x60{3,}|~{3,})(.*)$/
const marker = /^( *)([-+*]|\d{1,9}[.)])\s+(.+)$/
const quote = /^ {0,3}> ?/
const rule = /^ {0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/

function blocks(value: string): Block[] {
  const lines = value.replace(/\r\n?/g, '\n').split('\n')
  const out: Block[] = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i++]
    if (!line.trim()) continue
    const code = line.match(fence)
    if (code) {
      const body: string[] = []
      while (i < lines.length) {
        const part = lines[i++], end = part.trim()
        if (end.length >= code[1].length && [...end].every(char => char === code[1][0])) break
        body.push(part)
      }
      out.push({ kind: 'code', text: body.join('\n') })
      continue
    }
    const title = line.match(heading)
    if (title) { out.push({ kind: 'heading', level: title[1].length, text: title[2].replace(/\s+#+\s*$/, '') }); continue }
    if (rule.test(line)) { out.push({ kind: 'line' }); continue }
    if (quote.test(line)) {
      const body = [line.replace(quote, '')]
      while (i < lines.length && quote.test(lines[i])) body.push(lines[i++].replace(quote, ''))
      out.push({ kind: 'quote', text: body.join('\n') })
      continue
    }
    const first = line.match(marker)
    if (first) {
      const ordered = /^\d/.test(first[2]), indent = first[1].length
      const items = [first[3]]
      while (i < lines.length) {
        const next = lines[i].match(marker)
        if (next && next[1].length === indent && /^\d/.test(next[2]) === ordered) {
          items.push(next[3]); i++; continue
        }
        if (lines[i].trim() && /^ +/.test(lines[i]) && lines[i].search(/\S/) > indent) {
          items[items.length - 1] += '\n' + lines[i++].slice(indent + 2); continue
        }
        break
      }
      out.push({ kind: 'list', ordered, start: ordered ? parseInt(first[2], 10) : 1, items })
      continue
    }
    const body = [line]
    while (i < lines.length && lines[i].trim() && !heading.test(lines[i]) && !fence.test(lines[i]) && !marker.test(lines[i]) && !quote.test(lines[i]) && !rule.test(lines[i])) body.push(lines[i++])
    out.push({ kind: 'paragraph', text: body.join('\n') })
  }
  return out
}

function safeLink(value: string) {
  try {
    const url = new URL(value)
    return /^https?:$/.test(url.protocol) && !url.username && !url.password ? url : null
  } catch { return null }
}

function inline(value: string, links?: KnownLinks, depth = 0): ReactNode {
  if (depth >= 4) return value
  const tokens = /(\x60+)([^\x60\n]+?)\1|(!?)\[([^\]\n]+)\]\(([^()<>\s]+)\)|\*\*([^*\n]+?)\*\*|__([^_\n]+?)__|\*([^*\n]+?)\*|(?<![\w])_([^_\n]+?)_(?![\w])|https?:\/\/[^\s<>()\]，。；！？、“”]+/g
  const result: ReactNode[] = []
  let end = 0
  for (const match of value.matchAll(tokens)) {
    const offset = match.index!, token = match[0]
    result.push(value.slice(end, offset))
    if (match[1]) result.push(<code key={offset}>{match[2]}</code>)
    else if (match[4] !== undefined) {
      const url = safeLink(match[5])
      result.push(url && !match[3] ? <a key={offset} href={url.href} target="_blank" rel="noopener noreferrer">{inline(match[4], links, depth + 1)}</a> : match[4])
    } else if (match[6] || match[7]) result.push(<strong key={offset}>{inline(match[6] || match[7], links, depth + 1)}</strong>)
    else if (match[8] || match[9]) result.push(<em key={offset}>{inline(match[8] || match[9], links, depth + 1)}</em>)
    else {
      const bare = token.replace(/[.,;!]+$/, ''), url = safeLink(bare)
      const known = url && (links?.get(bare) ?? links?.get(url.href))
      result.push(known && url ? <Fragment key={offset}><a href={url.href} title={known.title} target="_blank" rel="noopener noreferrer">{url.hostname}</a>{token.slice(bare.length)}</Fragment> : token)
    }
    end = offset + token.length
  }
  result.push(value.slice(end))
  return result
}

export function AnswerMarkdown({ value, lead = false, end, links }: { value: string; lead?: boolean; end?: ReactNode; links?: KnownLinks }) {
  function render(body: string, depth: number, append?: ReactNode): ReactNode {
    const parts = blocks(body)
    if (!parts.length) return append
    return parts.map((part, i) => {
      const tail = i === parts.length - 1 ? append : undefined
      if (part.kind === 'line') return <Fragment key={i}><hr />{tail}</Fragment>
      if (part.kind === 'code') return <Fragment key={i}><pre><code>{part.text}</code></pre>{tail}</Fragment>
      if (part.kind === 'heading') {
        const H = (['h3','h4','h5','h6','h6','h6'] as const)[(part.level ?? 1) - 1]
        return <Fragment key={i}><H>{inline(part.text, links)}</H>{tail}</Fragment>
      }
      if (part.kind === 'quote') return <blockquote key={i}>{depth < 4 ? render(part.text, depth + 1, tail) : <p>{inline(part.text, links)}{tail}</p>}</blockquote>
      if (part.kind === 'list') {
        const items = part.items.map((item, index) => <li key={index}>{depth < 4 ? render(item, depth + 1, index === part.items.length - 1 ? tail : undefined) : <>{inline(item, links)}{index === part.items.length - 1 && tail}</>}</li>)
        return part.ordered ? <ol start={part.start} key={i}>{items}</ol> : <ul key={i}>{items}</ul>
      }
      const first = lead && depth === 0 && i === 0 ? part.text.match(/^[^\n]*?(?:[。！？]|[.!?](?=\s|$))/u)?.[0] : ''
      const emphasize = Boolean(first && first.length <= 110 && !/[\x60*_[\]]/.test(first))
      return <p key={i}>{emphasize && first ? <><strong className="qa-answer-first-sentence">{inline(first, links)}</strong>{inline(part.text.slice(first.length), links)}</> : inline(part.text, links)}{tail}</p>
    })
  }
  return <div className="qa-markdown">{render(value, 0, end)}</div>
}
