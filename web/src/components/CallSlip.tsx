import { Bot, ChevronRight, CircleAlert, Plug, Repeat2 } from 'lucide-react'
import { Fragment, useId } from 'react'
import Markdown from 'react-markdown'
import remarkBreaks from 'remark-breaks'
import { AGENT_PREFIX, ROLE_PREFIX, UNFINISHED, activeStepIndex } from '../board'
import type { HandoffView, Target, Turn } from '../types'

// Models often separate lines with single newlines; keep them as line breaks.
const REMARK_PLUGINS = [remarkBreaks]
// A model's image link would load by itself and could carry data out in its URL. Orin's own
// generated images arrive as `step.imageUrl`, never through Markdown.
const BLOCKED_MARKDOWN = ['img']

type Props = {
  turn: Turn
  names: Map<string, Target>
  registerPlug?: (node: HTMLElement | null) => void
  onCancelHandoff?: (id: string) => void
}

function nameOf(names: Map<string, Target>, id: string) {
  const known = names.get(id)?.name
  if (known) return known
  if (id.startsWith(AGENT_PREFIX)) return id.slice(AGENT_PREFIX.length)
  // A role goes to whichever of its agents is free; the handoff names the one that took it.
  if (id.startsWith(ROLE_PREFIX)) return `a ${id.slice(ROLE_PREFIX.length)} agent`
  return id
}

function handoffLine(handoff: HandoffView, name: string): string {
  switch (handoff.status) {
    case 'waiting':
      return 'No agent is free right now. Orin hands this to the first one that frees up.'
    case 'open':
      return `Handed to ${name}. It picks this up the next time it checks Orin.`
    case 'picked_up':
      return `${name} is working on it.`
    case 'done':
      return `${name} finished.`
    case 'cancelled':
      return 'Cancelled. No agent will pick this up.'
    case 'timed_out':
      return 'Stopped: it ran past its time limit twice, so Orin took it back.'
    case 'over_budget':
      return `Stopped: ${name} went past this task's step or cost limit, so Orin took it back.`
  }
}

function HandoffNote({
  handoff,
  name,
  onCancel,
}: {
  handoff: HandoffView
  name: string
  onCancel?: (id: string) => void
}) {
  const unfinished = UNFINISHED.includes(handoff.status)
  return (
    <div className="handoff" data-status={handoff.status}>
      <p className="handoff-line">
        <Bot aria-hidden="true" size={16} />
        <span role="status">{handoffLine(handoff, name)}</span>
        {unfinished && onCancel && (
          <button type="button" className="handoff-cancel" onClick={() => onCancel(handoff.id)}>
            Cancel
          </button>
        )}
      </p>
      {handoff.result && (
        <div className="answer-text">
          <Markdown remarkPlugins={REMARK_PLUGINS} disallowedElements={BLOCKED_MARKDOWN}>
            {handoff.result}
          </Markdown>
        </div>
      )}
    </div>
  )
}

export function CallSlip({ turn, names, registerPlug, onCancelHandoff }: Props) {
  const headingId = useId()
  const route = turn.route
  const activeIndex = activeStepIndex(turn)
  const active = turn.steps[activeIndex]
  const free = active ? names.get(active.target)?.cost === 'free' : false
  const multiStep = turn.steps.length > 1
  // After a re-patch the route reason explains the original pick, so name it.
  const repatched = turn.steps.some((step) => step.fallbacks.length > 0)

  return (
    <article className="call" aria-labelledby={headingId} aria-busy={turn.status !== 'done'}>
      <div className="ask-slip">
        <h2 id={headingId} className="call-number">
          {turn.number === null ? 'Call' : `Call ${turn.number}`}
          <span className="visually-hidden">: {turn.prompt}</span>
        </h2>
        <p className="ask-text">{turn.prompt}</p>
      </div>

      <div className="answer-slip">
        <div className="patch">
          <span className="patch-plug" ref={registerPlug}>
            <Plug className="patch-icon" aria-hidden="true" size={16} strokeWidth={2} />
          </span>
          {route ? (
            <span className="patch-label">
              Put through to{' '}
              {turn.steps.map((step, i) => (
                <Fragment key={step.id}>
                  {i > 0 && <span className="chain-arrow"> then </span>}
                  {i === activeIndex ? (
                    <strong>{nameOf(names, step.target)}</strong>
                  ) : (
                    <span className="chain-other">{nameOf(names, step.target)}</span>
                  )}
                </Fragment>
              ))}
              {active?.servedBy && !active.handoff && (
                <span className="served-by"> · {active.servedBy}</span>
              )}
              {free && <span className="free-tag">Free</span>}
            </span>
          ) : (
            <span className="patch-label patch-pending">Finding the right line…</span>
          )}
          {route && (
            <p className="patch-reason">
              {repatched &&
                `Routed to ${route.steps.map((step) => nameOf(names, step.target)).join(' then ')}: `}
              {route.reason}
            </p>
          )}
        </div>

        {route && (route.alternatives.length > 0 || multiStep || route.routed_by === 'default') && (
          <details className="why">
            <summary>
              <ChevronRight className="summary-chevron" aria-hidden="true" size={15} />
              Alternatives and steps
            </summary>
            {route.alternatives.length > 0 && (
              <p className="why-alts">
                Also fit: {route.alternatives.map((id) => nameOf(names, id)).join(', ')}
              </p>
            )}
            {multiStep && (
              <ol className="why-steps">
                {turn.steps.map((step, i) => (
                  <li key={step.id}>
                    <strong>{nameOf(names, step.target)}</strong>:{' '}
                    {route.steps[i]?.instruction}
                  </li>
                ))}
              </ol>
            )}
            {route.routed_by === 'default' && (
              <p className="why-alts">The router couldn't decide, so Orin used its default line.</p>
            )}
          </details>
        )}

        {turn.steps.map((step, index) => {
          const last = index === turn.steps.length - 1
          return (
            <section key={step.id} className="step" data-last={last || undefined}>
              {step.fallbacks.map((fallback) => (
                <p key={`${fallback.from}>${fallback.to}`} className="repatch">
                  <Repeat2 aria-hidden="true" size={15} />
                  Re-patched from {nameOf(names, fallback.from)} to {nameOf(names, fallback.to)}:{' '}
                  {fallback.reason}
                </p>
              ))}
              {multiStep && !last && step.text && (
                <details className="draft">
                  <summary>
                    <ChevronRight className="summary-chevron" aria-hidden="true" size={15} />
                    {nameOf(names, step.target)} wrote the brief
                  </summary>
                  <p>{step.text}</p>
                </details>
              )}
              {(last || !multiStep) && step.text && (
                <div className="answer-text">
                  <Markdown remarkPlugins={REMARK_PLUGINS} disallowedElements={BLOCKED_MARKDOWN}>
                    {step.text}
                  </Markdown>
                </div>
              )}
              {step.handoff && (
                <HandoffNote
                  handoff={step.handoff}
                  name={names.get(step.target)?.name ?? step.handoff.name}
                  onCancel={onCancelHandoff}
                />
              )}
              {step.imageUrl && (
                <img
                  className="answer-image"
                  src={step.imageUrl}
                  alt={`Drawn by ${nameOf(names, step.target)} for: ${turn.prompt}`}
                />
              )}
              {step.error && (
                <p className="line-error" role="alert">
                  <CircleAlert aria-hidden="true" size={16} />
                  {step.error}
                </p>
              )}
            </section>
          )
        })}
        {turn.status === 'answering' && !turn.steps.some((s) => s.text || s.imageUrl || s.handoff) && (
          <p className="ringing">Ringing…</p>
        )}
      </div>
    </article>
  )
}
