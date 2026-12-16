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

/**
 * Drop blank lines at the start and whitespace at the end, but keep the first line's
 * indentation: a reply that opens with an indented code block must stay a code block.
 */
export function tidyMarkdown(text: string): string {
  return text.replace(/^(?:[ \t]*\r?\n)+/, '').trimEnd()
}

/** One call and its reply as Markdown, ready to paste into an editor. */
export function exchangeMarkdown(prompt: string, reply: string): string {
  return `## Call\n\n${tidyMarkdown(prompt)}\n\n## Reply\n\n${tidyMarkdown(reply)}\n`
}

/** The reply as written: the last step's text, or a handed-off result once it arrives. */
export function replyMarkdown(turn: Turn): string {
  const last = turn.steps.at(-1)
  if (!last) return ''
  return tidyMarkdown(last.handoff?.result ?? last.text)
}
