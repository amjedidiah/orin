import { X } from 'lucide-react'
import { type FormEvent, type RefObject, useCallback, useEffect, useRef, useState } from 'react'
import {
  NotFound,
  Refused,
  Unauthorized,
  acceptCard,
  addCardAgent,
  changeAgent,
  clearCredential,
  fetchActivity,
  fetchAgents,
  keepCard,
  previewCard,
  refreshCard,
  revokeAgent,
  setCredential,
} from '../api'
import { otherHost, recordLine, splitList, strengthChoices, trustLine } from '../agents'
import type {
  ActivityItem,
  Agent,
  AgentCard,
  AgentChange,
  CardSignature,
  ShareKey,
} from '../types'

type Props = {
  onClose: () => void
  /** The session ended while the panel was open. */
  onLocked: () => void
  /** Where focus goes back to once the panel closes: the button that opened it. */
  returnFocus?: RefObject<HTMLElement | null>
}

type Load =
  | { state: 'loading' }
  | { state: 'error' }
  | { state: 'unavailable' }
  | { state: 'ready'; agents: Agent[] }

const FAILED = "That didn't work. Check your connection and try again."

const SIGNATURE: Record<CardSignature, string> = {
  valid: 'Signed, and the signature checks out',
  invalid: 'Badly signed',
  unsigned: 'Not signed',
}

const SHARES: { key: ShareKey; label: string }[] = [
  { key: 'memory', label: 'Remembered facts, also with its tasks' },
  { key: 'profile', label: 'Your profile' },
  { key: 'conversations', label: 'Recent conversations' },
  { key: 'vault', label: 'Synced notes from your folders' },
]

function seen(agent: Agent): string {
  if (agent.kind === 'a2a') {
    return agent.card_checked_at
      ? `card checked ${new Date(agent.card_checked_at).toLocaleString()}`
      : 'card not checked yet'
  }
  return agent.last_seen_at
    ? `last seen ${new Date(agent.last_seen_at).toLocaleString()}`
    : 'not seen yet'
}

export function AgentsPanel({ onClose, onLocked, returnFocus }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  // `count` gives each announcement its own node, so a repeated message is read again.
  const [status, setStatus] = useState({ text: '', count: 0 })
  const [error, setError] = useState<string | null>(null)
  // The agent whose request is running, so its buttons can't start a second one.
  const [busyId, setBusyId] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', agents: await fetchAgents() })
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof NotFound) return setLoad({ state: 'unavailable' })
      setLoad({ state: 'error' })
    }
  }, [onLocked])

  // A native modal keeps focus inside and the board inert; focus returns to the opener.
  useEffect(() => {
    const dialog = dialogRef.current
    const opener = returnFocus?.current
    dialog?.showModal()
    headingRef.current?.focus()
    return () => {
      if (dialog?.open) dialog.close()
      opener?.focus()
    }
  }, [returnFocus])

  useEffect(() => {
    // Fetch on open; every state update in `refresh` after the first happens after an await.
    // oxlint-disable-next-line react/set-state-in-effect
    void refresh()
  }, [refresh])

  /** Run a change to one agent (or add one); on success put the returned agent in the list. */
  async function change(work: () => Promise<Agent>, done: string, agentId?: string) {
    setError(null)
    if (agentId) setBusyId(agentId)
    try {
      const agent = await work()
      setLoad((current) => {
        if (current.state !== 'ready') return current
        const known = current.agents.some((a) => a.id === agent.id)
        const agents = known
          ? current.agents.map((a) => (a.id === agent.id ? agent : a))
          : [...current.agents, agent]
        return { state: 'ready', agents }
      })
      setStatus((current) => ({ text: done, count: current.count + 1 }))
      return true
    } catch (failure) {
      if (failure instanceof Unauthorized) {
        onLocked()
        return false
      }
      if (failure instanceof Refused) setError(failure.message)
      else if (failure instanceof NotFound) setError('That agent is gone. Reload to see.')
      else setError(FAILED)
      return false
    } finally {
      if (agentId) setBusyId(null)
    }
  }

  const live = load.state === 'ready' ? load.agents.filter((a) => !a.revoked) : []
  const groups = [
    {
      key: 'own',
      title: 'Your agents',
      empty: 'None yet. Connect Claude Code or Codex with `orin agents scan`.',
      agents: live.filter((a) => a.kind === 'mcp'),
    },
    {
      key: 'outside',
      title: 'Outside agents',
      empty: 'None yet. Add one from its Agent Card above.',
      agents: live.filter((a) => a.kind === 'a2a'),
    },
  ]

  return (
    <dialog
      ref={dialogRef}
      className="memory-panel"
      aria-labelledby="agents-title"
      onCancel={(event) => {
        // Escape: let the board unmount the panel rather than closing the dialog by itself.
        event.preventDefault()
        onClose()
      }}
    >
      <header className="memory-header">
        <h2 id="agents-title" ref={headingRef} tabIndex={-1}>
          Agents
        </h2>
        <button type="button" className="icon-button" aria-label="Close agents" onClick={onClose}>
          <X aria-hidden="true" size={18} />
        </button>
      </header>
      <p className="memory-note">
        Your own agents connect to Orin with a token. Outside agents are run by someone else, and
        Orin calls them over A2A. A card is written by its publisher: Orin shows it as written and
        never follows it, and only the strengths you pick reach the router.
      </p>

      {load.state === 'loading' && <p className="log-quiet">Loading agents…</p>}
      {load.state === 'unavailable' && (
        <p className="log-quiet">This instance has no agents (it may be the public demo).</p>
      )}
      {load.state === 'error' && (
        <div className="line-error" role="alert">
          <p>Couldn't load the agents.</p>
          <button type="button" className="text-button" onClick={() => void refresh()}>
            Try again
          </button>
        </div>
      )}
      {error && (
        <p className="line-error" role="alert">
          {error}
        </p>
      )}

      {load.state === 'ready' && (
        <>
          <AddFromCard
            onLocked={onLocked}
            onAdd={(agent) => change(() => addCardAgent(agent), `Added ${agent.name}.`)}
          />
          {groups.map((group) => (
            <section key={group.key} aria-labelledby={`agents-${group.key}`}>
              <h3 id={`agents-${group.key}`} className="memory-subtitle">
                {group.title}
              </h3>
              {group.agents.length === 0 ? (
                <p className="memory-empty">{group.empty}</p>
              ) : (
                <ul className="facts">
                  {group.agents.map((agent) => (
                    <AgentRow
                      key={agent.id}
                      agent={agent}
                      busy={busyId === agent.id}
                      onChange={(work, done) => change(work, done, agent.id)}
                      onLocked={onLocked}
                    />
                  ))}
                </ul>
              )}
            </section>
          ))}
        </>
      )}
      {status.text && (
        <p key={status.count} className="visually-hidden" role="status">
          {status.text}
        </p>
      )}
    </dialog>
  )
}

/** An Agent Card for review, as plain text. */
function CardReview({ card }: { card: AgentCard }) {
  return (
    <div className="card-review">
      <p className="fact-text">
        <strong>{card.name || '(no name)'}</strong>
        {card.version && ` · version ${card.version}`}
      </p>
      <p className="fact-meta">by {card.provider ?? 'a publisher it doesn\u2019t name'}</p>
      <p className="fact-meta">
        Endpoint: {card.endpoint ?? 'none Orin can call'} · Sign-in:{' '}
        {card.security.join(', ') || 'none'}
      </p>
      <p className="fact-meta">
        {SIGNATURE[card.signed]}
        {card.signed === 'invalid' && card.signature_note ? `: ${card.signature_note}` : ''}
      </p>
      {card.description && <p className="card-description">{card.description}</p>}
      {card.skills.length > 0 && (
        <ul className="card-skills" aria-label="Skills on the card">
          {card.skills.map((skill) => (
            <li key={skill.name}>
              {skill.name}
              {skill.tags.length > 0 && ` (${skill.tags.join(', ')})`}
            </li>
          ))}
        </ul>
      )}
      {card.warnings.length > 0 && (
        <ul className="card-warnings" aria-label="What to look at">
          {card.warnings.map((warning) => (
            <li key={warning}>{warning}</li>
          ))}
        </ul>
      )}
    </div>
  )
}

function AddFromCard({
  onAdd,
  onLocked,
}: {
  onAdd: (agent: {
    name: string
    card_url: string
    strengths: string[]
    allow_other_host: boolean
    style?: string
  }) => Promise<boolean>
  onLocked: () => void
}) {
  const [url, setUrl] = useState('')
  const [card, setCard] = useState<AgentCard | null>(null)
  const [reading, setReading] = useState(false)
  const [readError, setReadError] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [picked, setPicked] = useState<string[]>([])
  const [own, setOwn] = useState('')
  const [style, setStyle] = useState('')
  const [trustBoth, setTrustBoth] = useState(false)
  const [busy, setBusy] = useState(false)

  function reset() {
    setCard(null)
    setUrl('')
    setName('')
    setPicked([])
    setOwn('')
    setStyle('')
    setTrustBoth(false)
  }

  async function read(event: FormEvent) {
    event.preventDefault()
    if (!url.trim()) return
    setReading(true)
    setReadError(null)
    try {
      const found = await previewCard(url.trim())
      setCard(found)
      setName(found.name.slice(0, 80))
      setPicked([])
      setTrustBoth(false)
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      setReadError(failure instanceof Refused ? failure.message : FAILED)
    } finally {
      setReading(false)
    }
  }

  async function add(event: FormEvent) {
    event.preventDefault()
    if (!card || !name.trim()) return
    setBusy(true)
    const added = await onAdd({
      name: name.trim(),
      card_url: card.url,
      strengths: [...new Set([...picked, ...splitList(own)])],
      allow_other_host: trustBoth,
      style: style.trim() || undefined,
    })
    setBusy(false)
    if (added) reset()
  }

  const needsYes = card ? otherHost(card) : false
  const choices = card ? strengthChoices(card) : []
  return (
    <div className="memory-form">
      <form onSubmit={read} aria-label="Read an Agent Card">
        <label htmlFor="card-url" className="field-label">
          Add an outside agent from its Agent Card
        </label>
        <input
          id="card-url"
          type="url"
          inputMode="url"
          placeholder="https://agent.example"
          maxLength={2000}
          value={url}
          aria-describedby="card-url-help"
          onChange={(e) => setUrl(e.target.value)}
        />
        <p id="card-url-help" className="fact-meta">
          The card's address, or the agent's: Orin reads /.well-known/agent-card.json under it.
        </p>
        <div className="memory-actions">
          <button type="submit" className="text-button" disabled={reading || !url.trim()}>
            {reading ? 'Reading…' : 'Read card'}
          </button>
        </div>
        {readError && (
          <p className="line-error" role="alert">
            {readError}
          </p>
        )}
      </form>
      {card && (
        <form onSubmit={add} aria-label="Add this agent">
          <CardReview card={card} />
          <label htmlFor="card-name" className="field-label">
            Name
          </label>
          <input
            id="card-name"
            maxLength={80}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <fieldset className="kind-choices">
            <legend className="field-label">Strengths the router reads</legend>
            {choices.map((choice) => (
              <label key={choice} className="kind-choice">
                <input
                  type="checkbox"
                  checked={picked.includes(choice)}
                  onChange={(e) =>
                    setPicked((all) =>
                      e.target.checked ? [...all, choice] : all.filter((p) => p !== choice),
                    )
                  }
                />
                {choice}
              </label>
            ))}
          </fieldset>
          <label htmlFor="card-own" className="field-label">
            Your own words (comma separated)
          </label>
          <input id="card-own" maxLength={400} value={own} onChange={(e) => setOwn(e.target.value)} />
          <label htmlFor="card-style" className="field-label">
            Style note (shown on the board, never sent to the router)
          </label>
          <textarea
            id="card-style"
            rows={2}
            maxLength={500}
            value={style}
            onChange={(e) => setStyle(e.target.value)}
          />
          {needsYes && (
            <label className="kind-choice">
              <input
                type="checkbox"
                checked={trustBoth}
                onChange={(e) => setTrustBoth(e.target.checked)}
              />
              I trust both the card's host and the endpoint's
            </label>
          )}
          <div className="memory-actions">
            <button
              type="submit"
              className="text-button primary"
              disabled={busy || !name.trim() || !card.endpoint || (needsYes && !trustBoth)}
            >
              Add agent
            </button>
            <button type="button" className="text-button" onClick={reset}>
              Cancel
            </button>
          </div>
        </form>
      )}
    </div>
  )
}

type ActivityLoad =
  | { state: 'loading'; items: ActivityItem[] }
  | { state: 'ready'; items: ActivityItem[]; next: number | null }
  | { state: 'error'; items: ActivityItem[]; next: number | null }

function Activity({ agent, onLocked }: { agent: Agent; onLocked: () => void }) {
  const [load, setLoad] = useState<ActivityLoad>({ state: 'loading', items: [] })

  const fetchPage = useCallback(
    async (items: ActivityItem[], before: number | null): Promise<ActivityLoad | null> => {
      try {
        const page = await fetchActivity(agent.id, before)
        return { state: 'ready', items: [...items, ...page.items], next: page.next }
      } catch (error) {
        if (error instanceof Unauthorized) {
          onLocked()
          return null
        }
        return { state: 'error', items, next: before }
      }
    },
    [agent.id, onLocked],
  )

  useEffect(() => {
    let live = true
    void fetchPage([], null).then((next) => {
      if (live && next) setLoad(next)
    })
    return () => {
      live = false
    }
  }, [fetchPage])

  async function more(items: ActivityItem[], before: number | null) {
    setLoad({ state: 'loading', items })
    const next = await fetchPage(items, before)
    if (next) setLoad(next)
  }

  const next = load.state === 'loading' ? null : load.next
  return (
    <section className="agent-activity" aria-label={`${agent.name}'s activity`} aria-busy={load.state === 'loading'}>
      {load.items.length > 0 && (
        <ul>
          {load.items.map((item) => (
            <li key={item.cursor} className="fact-meta">
              <time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time>{' '}
              {item.text}
            </li>
          ))}
        </ul>
      )}
      {load.state === 'loading' && <p className="fact-meta">Loading activity…</p>}
      {load.state === 'ready' && load.items.length === 0 && (
        <p className="fact-meta">No activity in its history yet.</p>
      )}
      {load.state === 'error' && (
        <p className="fact-meta" role="alert">
          Couldn't load its activity.{' '}
          <button type="button" className="text-button" onClick={() => void more(load.items, load.next)}>
            Try again
          </button>
        </p>
      )}
      {load.state === 'ready' && next !== null && (
        <button type="button" className="text-button" onClick={() => void more(load.items, next)}>
          Show older activity
        </button>
      )}
    </section>
  )
}

function Credential({
  agent,
  busy,
  onChange,
}: {
  agent: Agent
  busy: boolean
  onChange: (work: () => Promise<Agent>, done: string) => Promise<boolean>
}) {
  const [value, setValue] = useState('')
  const inputId = `agent-${agent.id}-credential`
  if (!agent.credential || agent.revoked) return null
  const set = agent.credential_at
    ? `set ${new Date(agent.credential_at).toLocaleDateString()}`
    : 'not set yet, so it takes no work'

  return (
    <form
      className="memory-form"
      aria-label={`${agent.name}'s credential`}
      onSubmit={(event) => {
        event.preventDefault()
        const credential = value.trim()
        if (!credential) return
        void onChange(
          () => setCredential(agent.id, credential),
          `Saved ${agent.name}'s credential.`,
        ).then((saved) => {
          if (saved) setValue('')
        })
      }}
    >
      <p className="fact-meta">
        Its card asks for a {agent.credential}: {set}. Orin keeps it sealed and never shows it
        again.
      </p>
      <label htmlFor={inputId} className="field-label">
        {agent.credential_at ? `Replace the ${agent.credential}` : agent.credential}
      </label>
      <input
        id={inputId}
        type="password"
        autoComplete="off"
        maxLength={4000}
        value={value}
        onChange={(e) => setValue(e.target.value)}
      />
      <div className="memory-actions">
        <button type="submit" className="text-button primary" disabled={busy || !value.trim()}>
          Save credential
        </button>
        {agent.credential_at && (
          <button
            type="button"
            className="text-button"
            disabled={busy}
            onClick={() =>
              void onChange(() => clearCredential(agent.id), `Forgot ${agent.name}'s credential.`)
            }
          >
            Forget it
          </button>
        )}
      </div>
    </form>
  )
}

function AgentRow({
  agent,
  busy,
  onChange,
  onLocked,
}: {
  agent: Agent
  busy: boolean
  onChange: (work: () => Promise<Agent>, done: string) => Promise<boolean>
  onLocked: () => void
}) {
  const [editing, setEditing] = useState(false)
  const [showActivity, setShowActivity] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [trustBoth, setTrustBoth] = useState(false)
  const pending = agent.card_change

  if (editing) {
    return (
      <li className="fact">
        <EditAgent
          agent={agent}
          busy={busy}
          onCancel={() => setEditing(false)}
          onSave={async (changes) => {
            const saved = await onChange(() => changeAgent(agent.id, changes), `Saved ${agent.name}.`)
            if (saved) setEditing(false)
          }}
        />
      </li>
    )
  }

  return (
    <li className="fact">
      <p className="fact-text">
        <strong>{agent.name}</strong> ·{' '}
        {agent.kind === 'a2a' ? 'outside, over A2A' : 'your agent'}
        {agent.role ? ` · ${agent.role} work` : ' · any work'}
      </p>
      <p className="fact-meta">
        {agent.available ? 'Available' : `Unavailable: ${agent.reason}`} · {seen(agent)}
      </p>
      <p className="fact-meta">Strengths: {agent.strengths.join(', ') || 'none set'}</p>
      <p className="fact-meta">{trustLine(agent)}</p>
      <p className="fact-meta">{recordLine(agent)}</p>
      {agent.flag && (
        <p className="agent-flag" role="note">
          Flagged: {agent.flag}
        </p>
      )}
      {agent.kind === 'a2a' && (
        <>
          <p className="fact-meta">
            {agent.endpoint} · by {agent.provider ?? 'a publisher it doesn\u2019t name'} ·{' '}
            {agent.card_signed ? SIGNATURE[agent.card_signed] : 'signature unknown'}
          </p>
          {agent.description && <p className="card-description">{agent.description}</p>}
          <Credential agent={agent} busy={busy} onChange={onChange} />
        </>
      )}
      {agent.style && <p className="fact-meta">Style: {agent.style}</p>}
      {pending && (
        <section className="card-change" aria-label={`${agent.name}'s card changed`}>
          <p className="fact-text">The card changed. Nothing changes until you accept it.</p>
          <ul>
            {pending.changes.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
          <CardReview card={pending.card} />
          {otherHost(pending.card) && (
            <label className="kind-choice">
              <input
                type="checkbox"
                checked={trustBoth}
                onChange={(e) => setTrustBoth(e.target.checked)}
              />
              I trust both the card's host and the endpoint's
            </label>
          )}
          <div className="memory-actions">
            <button
              type="button"
              className="text-button primary"
              disabled={busy || (otherHost(pending.card) && !trustBoth)}
              onClick={() =>
                void onChange(
                  () => acceptCard(agent.id, pending.card.sha256, trustBoth),
                  `Accepted ${agent.name}'s new card.`,
                )
              }
            >
              Accept new card
            </button>
            <button
              type="button"
              className="text-button"
              disabled={busy}
              onClick={() => void onChange(() => keepCard(agent.id), `Kept ${agent.name}'s card.`)}
            >
              Keep current card
            </button>
          </div>
        </section>
      )}
      <div className="memory-actions">
        {confirming ? (
          <>
            <span>Revoke {agent.name}? Its unfinished work moves to another agent.</span>
            <button
              type="button"
              className="text-button danger"
              disabled={busy}
              onClick={() => void onChange(() => revokeAgent(agent.id), `Revoked ${agent.name}.`)}
            >
              Revoke
            </button>
            <button type="button" className="text-button" onClick={() => setConfirming(false)}>
              Keep
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="text-button"
              aria-label={`Edit ${agent.name}`}
              disabled={busy}
              onClick={() => setEditing(true)}
            >
              Edit
            </button>
            {agent.kind === 'a2a' && (
              <button
                type="button"
                className="text-button"
                aria-label={`Check ${agent.name}'s card again`}
                disabled={busy}
                onClick={() =>
                  void onChange(() => refreshCard(agent.id), `Checked ${agent.name}'s card.`)
                }
              >
                {busy ? 'Working…' : 'Check card again'}
              </button>
            )}
            <button
              type="button"
              className="text-button"
              aria-expanded={showActivity}
              aria-label={`${showActivity ? 'Hide' : 'Show'} ${agent.name}'s activity`}
              onClick={() => setShowActivity((open) => !open)}
            >
              {showActivity ? 'Hide activity' : 'Activity'}
            </button>
            <button
              type="button"
              className="text-button danger"
              aria-label={`Revoke ${agent.name}`}
              disabled={busy}
              onClick={() => setConfirming(true)}
            >
              Revoke
            </button>
          </>
        )}
      </div>
      {showActivity && <Activity agent={agent} onLocked={onLocked} />}
    </li>
  )
}

function EditAgent({
  agent,
  busy,
  onSave,
  onCancel,
}: {
  agent: Agent
  busy: boolean
  onSave: (changes: AgentChange) => Promise<void>
  onCancel: () => void
}) {
  const [name, setName] = useState(agent.name)
  const [strengths, setStrengths] = useState(agent.strengths.join(', '))
  const [style, setStyle] = useState(agent.style ?? '')
  const [role, setRole] = useState(agent.role ?? '')
  const [trust, setTrust] = useState(agent.trust)
  const [sharing, setSharing] = useState<ShareKey[]>(agent.sharing)
  const [rate, setRate] = useState(agent.rate_per_minute?.toString() ?? '')
  const [cap, setCap] = useState(agent.monthly_cap_usd?.toString() ?? '')
  const [renew, setRenew] = useState('')
  const prefix = `agent-${agent.id}`
  const outside = trust === 'outside'

  return (
    <form
      className="memory-form"
      aria-label={`Edit ${agent.name}`}
      onSubmit={(event) => {
        event.preventDefault()
        if (!name.trim()) return
        const changes: AgentChange = {
          name: name.trim(),
          strengths: splitList(strengths),
          style: style.trim(),
          role: role.trim() || null,
          trust,
          rate_per_minute: rate.trim() ? Number(rate) : null,
          monthly_cap_usd: cap.trim() ? Number(cap) : null,
        }
        if (outside) changes.sharing = sharing
        if (renew.trim()) changes.expires_in_days = Number(renew)
        void onSave(changes)
      }}
    >
      <label htmlFor={`${prefix}-name`} className="field-label">
        Name
      </label>
      <input
        id={`${prefix}-name`}
        maxLength={80}
        value={name}
        onChange={(e) => setName(e.target.value)}
      />
      <label htmlFor={`${prefix}-strengths`} className="field-label">
        Strengths the router reads (comma separated)
      </label>
      <input
        id={`${prefix}-strengths`}
        value={strengths}
        onChange={(e) => setStrengths(e.target.value)}
      />
      <label htmlFor={`${prefix}-style`} className="field-label">
        Style note
      </label>
      <textarea
        id={`${prefix}-style`}
        rows={2}
        maxLength={500}
        value={style}
        onChange={(e) => setStyle(e.target.value)}
      />
      <label htmlFor={`${prefix}-role`} className="field-label">
        Role (blank for any work)
      </label>
      <input
        id={`${prefix}-role`}
        maxLength={32}
        value={role}
        onChange={(e) => setRole(e.target.value)}
      />
      <label htmlFor={`${prefix}-trust`} className="field-label">
        Trust
      </label>
      <select
        id={`${prefix}-trust`}
        value={trust}
        disabled={agent.kind === 'a2a'}
        aria-describedby={`${prefix}-trust-help`}
        onChange={(e) => setTrust(e.target.value as Agent['trust'])}
      >
        <option value="own">Your own: trusted like you</option>
        <option value="outside">Outside: its writes wait for you</option>
      </select>
      <p id={`${prefix}-trust-help`} className="fact-meta">
        {agent.kind === 'a2a'
          ? 'An agent reached over A2A is always outside.'
          : 'An outside agent reads only what you share, never gets ops or career tools, and its token expires.'}
      </p>
      {outside && (
        <fieldset className="kind-choices">
          <legend className="field-label">It may read</legend>
          {SHARES.map((share) => (
            <label key={share.key} className="kind-choice">
              <input
                type="checkbox"
                checked={sharing.includes(share.key)}
                onChange={(e) =>
                  setSharing((all) =>
                    e.target.checked ? [...all, share.key] : all.filter((k) => k !== share.key),
                  )
                }
              />
              {share.label}
            </label>
          ))}
        </fieldset>
      )}
      <label htmlFor={`${prefix}-rate`} className="field-label">
        Calls a minute{outside ? '' : ' (blank for no limit)'}
      </label>
      <input
        id={`${prefix}-rate`}
        type="number"
        min={1}
        max={600}
        required={outside}
        value={rate}
        onChange={(e) => setRate(e.target.value)}
      />
      <label htmlFor={`${prefix}-cap`} className="field-label">
        Monthly spending cap in US dollars, as it reports them (blank for none)
      </label>
      <input
        id={`${prefix}-cap`}
        type="number"
        min={0}
        max={10000}
        step="0.01"
        value={cap}
        onChange={(e) => setCap(e.target.value)}
      />
      {agent.kind === 'mcp' && (
        <>
          <label htmlFor={`${prefix}-renew`} className="field-label">
            Renew its token for this many days (blank keeps{' '}
            {agent.expires_at ? new Date(agent.expires_at).toLocaleDateString() : 'no expiry'})
          </label>
          <input
            id={`${prefix}-renew`}
            type="number"
            min={1}
            max={365}
            value={renew}
            onChange={(e) => setRenew(e.target.value)}
          />
        </>
      )}
      <div className="memory-actions">
        <button type="submit" className="text-button primary" disabled={busy || !name.trim()}>
          Save
        </button>
        <button type="button" className="text-button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  )
}
