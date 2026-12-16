import { Check, Copy, CircleAlert } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { copyText } from '../copy'

type Props = {
  /** The exact text to put on the clipboard: raw Markdown, never the rendered page. */
  text: string
  /** What the button copies, for screen readers and the tooltip, e.g. "Copy reply". */
  label: string
  /** A short visible label; without one the button shows only its icon. */
  short?: string
}

type State = 'idle' | 'copied' | 'failed'

const RESET_MS = 2000

export function CopyButton({ text, label, short }: Props) {
  const [state, setState] = useState<State>('idle')
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  useEffect(() => () => clearTimeout(timer.current), [])

  async function copy() {
    const ok = await copyText(text)
    setState(ok ? 'copied' : 'failed')
    clearTimeout(timer.current)
    timer.current = setTimeout(() => setState('idle'), RESET_MS)
  }

  const Icon = state === 'copied' ? Check : state === 'failed' ? CircleAlert : Copy
  const message =
    state === 'copied'
      ? 'Copied'
      : state === 'failed'
        ? "Couldn't copy. Your browser blocked the clipboard."
        : ''

  return (
    <span className="copy" data-state={state}>
      <button type="button" className="copy-button" onClick={copy} aria-label={label} title={label}>
        <Icon aria-hidden="true" size={14} />
        {short && <span>{short}</span>}
      </button>
      <span className="copy-status" aria-live="polite">
        {message}
      </span>
    </span>
  )
}
