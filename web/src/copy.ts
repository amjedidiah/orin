import { fromMarkdown } from 'mdast-util-from-markdown'
import type { Turn } from './types'

export async function copyText(text: string): Promise<boolean> {
  if (!navigator.clipboard?.writeText) return false
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

const PROBE = 'orin-section-probe'

/** Whether a level-two heading written after `text` still starts a section of its own. */
function headingStandsAfter(text: string): boolean {
  const last = fromMarkdown(`${text}\n\n## ${PROBE}\n`).children.at(-1)
  if (last?.type !== 'heading' || last.depth !== 2) return false
  const [only] = last.children
  return last.children.length === 1 && only.type === 'text' && only.value === PROBE
}

/** What ends a raw HTML block that CommonMark keeps open until it finds this text. */
function htmlBlockCloser(opening: string): string | null {
  const tag = /^ {0,3}<(script|pre|style|textarea)(?=[\s>]|$)/i.exec(opening)
  if (tag) return `</${tag[1]}>`
  if (/^ {0,3}<!--/.test(opening)) return '-->'
  if (/^ {0,3}<\?/.test(opening)) return '?>'
  if (/^ {0,3}<!\[CDATA\[/.test(opening)) return ']]>'
  if (/^ {0,3}<![A-Za-z]/.test(opening)) return '>'
  return null
}

/**
 * The call's text with any code fence or raw HTML block it leaves open closed again,
 * so that the Reply heading after it is still a heading and not part of the call.
 * Text that leaves nothing open is returned exactly as it was.
 */
export function closeOpenBlocks(text: string): string {
  if (headingStandsAfter(text)) return text
  const last = fromMarkdown(text).children.at(-1)
  const start = last?.position?.start.offset
  if (start === undefined) return text
  const opening = text.slice(start).split(/\r?\n/, 1)[0]
  let closer: string | null = null
  if (last?.type === 'code') closer = /^ {0,3}(`{3,}|~{3,})/.exec(opening)?.[1] ?? null
  else if (last?.type === 'html') closer = htmlBlockCloser(opening)
  if (!closer) return text
  const closed = `${text}${text.endsWith('\n') ? '' : '\n'}${closer}`
  return headingStandsAfter(closed) ? closed : text
}

/**
 * One call and its reply as Markdown, ready to paste into an editor. Both are kept as
 * stored; the call only gains a closing fence or tag when it leaves one open.
 */
export function exchangeMarkdown(prompt: string, reply: string): string {
  return `## Call\n\n${closeOpenBlocks(prompt)}\n\n## Reply\n\n${reply}\n`
}

/**
 * The reply as written: the last step's text, or a handed-off result once it arrives.
 * Empty when there is nothing to copy, or when the last step ended in an error, since a
 * partial reply without its error would read as a finished one.
 */
export function replyMarkdown(turn: Turn): string {
  const last = turn.steps.at(-1)
  if (!last || last.error) return ''
  const reply = last.handoff?.result ?? last.text
  return reply.trim() ? reply : ''
}
