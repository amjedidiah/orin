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

/** One call and its reply as Markdown, ready to paste into an editor. */
export function exchangeMarkdown(prompt: string, reply: string): string {
  return `## Call\n\n${prompt}\n\n## Reply\n\n${reply}\n`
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
