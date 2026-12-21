import { Bot, ChevronRight, CircleAlert, Plug, Repeat2, ShieldAlert } from 'lucide-react'
import { Fragment, useId, useMemo, useState } from 'react'
import Markdown, { type Components } from 'react-markdown'
import remarkBreaks from 'remark-breaks'
import remarkGfm from 'remark-gfm'
import { AGENT_PREFIX, ROLE_PREFIX, TOOL_NAMES, UNFINISHED, activeStepIndex } from '../board'
import { exchangeMarkdown, replyMarkdown } from '../copy'
import { CopyButton } from './CopyButton'
import type { HandoffView, Target, Turn } from '../types'

// GitHub-flavoured Markdown gives replies tables, strikethrough and task lists. Models often
// separate lines with single newlines; keep them as line breaks.
const REMARK_PLUGINS = [remarkGfm, remarkBreaks]
// A model's image link would load by itself and could carry data out in its URL. Orin's own
// generated images arrive as `step.imageUrl`, never through Markdown.
const BLOCKED_MARKDOWN = ['img']

function AnswerMarkdown({ text }: { text: string }) {
  const id = useId()
  const prefix = `user-content-orin-${id}-`
  const labelId = `${prefix}footnote-label`
  // remark-rehype prefixes the definitions and backlinks, but always emits this label ID.
  const components = useMemo<Components>(
    () => ({
      a({ node: _node, 'aria-describedby': describedBy, ...props }) {
        return (
          <a
            {...props}
            aria-describedby={describedBy === 'footnote-label' ? labelId : describedBy}
          />
        )
      },
      h2({ node: _node, id, ...props }) {
        return <h2 {...props} id={id === 'footnote-label' ? labelId : id} />
      },
      table({ node: _node, ...props }) {
        return (
          <div className="answer-table-scroll" role="group" aria-label="Scrollable table" tabIndex={0}>
            <table {...props} />
          </div>
        )
      },
    }),
    [labelId],
  )

  return (
    <div className="answer-text">
      <Markdown
        remarkPlugins={REMARK_PLUGINS}
        disallowedElements={BLOCKED_MARKDOWN}
        remarkRehypeOptions={{ clobberPrefix: prefix }}
        components={components}
      >
        {text}
      </Markdown>
    </div>
  )
}

type Props = {
  turn: Turn
  names: Map<string, Target>
  registerPlug?: (node: HTMLElement | null) => void
  onCancelHandoff?: (id: string) => void
  onDecideHandoff?: DecideHandoff
}

// Resolves once the decision has been sent, so the buttons stay disabled until then.
type DecideHandoff = (id: string, approve: boolean, note: string) => void | Promise<void>

function nameOf(names: Map<string, Target>, id: string) {
  const known = names.get(id)?.name
  if (known) return known
  if (id.startsWith(AGENT_PREFIX)) return id.slice(AGENT_PREFIX.length)
  // A role goes to whichever of its agents is free; the handoff names the one that took it.
  if (id.startsWith(ROLE_PREFIX)) return `a ${id.slice(ROLE_PREFIX.length)} agent`
  return TOOL_NAMES[id] ?? id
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
    case 'awaiting_approval':
      return `${name} is waiting for your yes to its plan before it changes anything.`
  }
}

function Breaches({ items, label }: { items: string[]; label: string }) {
  if (items.length === 0) return null
  return (
    <div className="handoff-breaches" role="note">
      <p className="handoff-breaches-label">
        <ShieldAlert aria-hidden="true" size={16} />
        {label}
      </p>
      <ul>
        {items.map((item, i) => (
          <li key={i}>{item}</li>
        ))}
      </ul>
    </div>
  )
}

function Plan({
  handoff,
  onDecide,
}: {
  handoff: HandoffView
  onDecide?: DecideHandoff
}) {
  const [note, setNote] = useState('')
  const [deciding, setDeciding] = useState(false)
  const noteId = useId()
  const plan = handoff.approval

  async function decide(approve: boolean) {
    if (!onDecide) return
    setDeciding(true)
    try {
      await onDecide(handoff.id, approve, note.trim())
    } finally {
      setDeciding(false)
    }
  }

  if (!plan) return null
  if (handoff.status !== 'awaiting_approval') {
    return plan.state === 'rejected' ? (
      <p className="handoff-decision">
        You rejected its plan{plan.note ? `: ${plan.note}` : '.'} It sends a new one.
      </p>
    ) : null
  }
  return (
    <div className="handoff-plan">
      <p className="handoff-plan-summary">{plan.summary}</p>
      {plan.files.length > 0 && (
        <p className="handoff-plan-list">
          <strong>Files:</strong> {plan.files.join(', ')}
        </p>
      )}
      {plan.commands.length > 0 && (
        <p className="handoff-plan-list">
          <strong>Commands:</strong>{' '}
          {plan.commands.map((command, i) => (
            <Fragment key={i}>
              {i > 0 && ', '}
              <code>{command}</code>
            </Fragment>
          ))}
        </p>
      )}
      <Breaches items={plan.breaches} label="This plan goes outside the role's guardrails" />
      {onDecide && (
        <div className="handoff-decide">
          <label className="visually-hidden" htmlFor={noteId}>
            Note for the agent
          </label>
          <input
            id={noteId}
            className="handoff-note"
            placeholder="Note for the agent (optional)"
            maxLength={500}
            value={note}
            onChange={(event) => setNote(event.target.value)}
          />
          <button
            type="button"
            className="handoff-cancel"
            disabled={deciding}
            onClick={() => void decide(true)}
          >
            Approve
          </button>
          <button
            type="button"
            className="handoff-cancel"
            disabled={deciding}
            onClick={() => void decide(false)}
          >
            Reject
          </button>
        </div>
      )}
    </div>
  )
}

function HandoffNote({
  handoff,
  name,
  onCancel,
  onDecide,
}: {
  handoff: HandoffView
  name: string
  onCancel?: (id: string) => void
  onDecide?: DecideHandoff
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
      <Plan handoff={handoff} onDecide={onDecide} />
      {/* A finished result already lists its breaches, so the block only shows before then. */}
      {!handoff.result && (
        <Breaches items={handoff.breaches ?? []} label="Outside the role's guardrails" />
      )}
      {handoff.result && (
        <>
          <AnswerMarkdown text={handoff.result} />
          <div className="copy-row">
            <CopyButton text={handoff.result} label={`Copy ${name}'s result as Markdown`} short="Copy" />
          </div>
        </>
      )}
    </div>
  )
}

export function CallSlip({ turn, names, registerPlug, onCancelHandoff, onDecideHandoff }: Props) {
  const headingId = useId()
  const route = turn.route
  const activeIndex = activeStepIndex(turn)
  const active = turn.steps[activeIndex]
  const free = active ? names.get(active.target)?.cost === 'free' : false
  const multiStep = turn.steps.length > 1
  // After a re-patch the route reason explains the original pick, so name it.
  const repatched = turn.steps.some((step) => step.fallbacks.length > 0)
  const reply = turn.status === 'done' ? replyMarkdown(turn) : ''

  return (
    <article className="call" aria-labelledby={headingId}>
      <div className="ask-slip">
        <h2 id={headingId} className="call-number">
          {turn.number === null ? 'Call' : `Call ${turn.number}`}
          <span className="visually-hidden">: {turn.prompt}</span>
        </h2>
        <p className="ask-text">{turn.prompt}</p>
        <div className="copy-row">
          <CopyButton text={turn.prompt} label="Copy call as Markdown" short="Copy" />
        </div>
      </div>

      <div className="answer-slip" aria-busy={turn.status !== 'done'}>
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
              {(last || !multiStep) && step.text && <AnswerMarkdown text={step.text} />}
              {last && turn.status === 'done' && step.text.trim() && (
                <div className="copy-row">
                  <CopyButton text={step.text} label="Copy reply as Markdown" short="Copy" />
                </div>
              )}
              {step.handoff && (
                <HandoffNote
                  handoff={step.handoff}
                  name={names.get(step.target)?.name ?? step.handoff.name}
                  onCancel={onCancelHandoff}
                  onDecide={onDecideHandoff}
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
        {reply && (
          <div className="copy-row copy-row-both">
            <CopyButton
              text={exchangeMarkdown(turn.prompt, reply)}
              label="Copy both: call and reply as Markdown"
              short="Copy both"
            />
          </div>
        )}
      </div>
    </article>
  )
}
