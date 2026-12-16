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
  return `## Call\n\n${prompt.trim()}\n\n## Reply\n\n${reply.trim()}\n`
}

/** The reply as written: the last step's text, or a handed-off result once it arrives. */
export function replyMarkdown(turn: Turn): string {
  const last = turn.steps.at(-1)
  if (!last) return ''
  return (last.handoff?.result ?? last.text).trim()
}
