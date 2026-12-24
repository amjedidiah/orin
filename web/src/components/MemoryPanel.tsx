import { X } from 'lucide-react'
import { type FormEvent, type RefObject, useCallback, useEffect, useRef, useState } from 'react'
import {
  NotFound,
  Unauthorized,
  addFact,
  deleteFact,
  editFact,
  fetchMemory,
  saveProfile,
  setFactPrivacy,
} from '../api'
import { parseProfile, profileToText } from '../memory'
import { HeldReview } from './HeldReview'
import type { Fact, FactKind, Memory } from '../types'

type Props = {
  onClose: () => void
  /** The session ended while the panel was open. */
  onLocked: () => void
  /** Where focus goes back to once the panel closes: the button that opened it. */
  returnFocus?: RefObject<HTMLElement | null>
  /** How many notes and conversations from outside agents wait for review. */
  onHeldCount?: (count: number) => void
}

type Load =
  | { state: 'loading' }
  | { state: 'error'; message: string }
  | { state: 'unavailable' }
  | { state: 'ready'; memory: Memory }

const GROUPS: { kind: FactKind; title: string; empty: string }[] = [
  { kind: 'task', title: 'Open tasks', empty: 'No open tasks.' },
  { kind: 'note', title: 'Notes', empty: 'No notes yet.' },
]

const FAILED = "That didn't save. Check your connection and try again."
const GONE = 'That fact was already deleted.'

export function MemoryPanel({ onClose, onLocked, returnFocus, onHeldCount }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  // `count` gives each announcement its own node, so a repeated message is read again.
  const [status, setStatus] = useState({ text: '', count: 0 })
  const [error, setError] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', memory: await fetchMemory() })
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof NotFound) return setLoad({ state: 'unavailable' })
      setLoad({ state: 'error', message: "Couldn't load Orin's memory." })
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

  function apply(change: (memory: Memory) => Memory) {
    setLoad((current) =>
      current.state === 'ready' ? { state: 'ready', memory: change(current.memory) } : current,
    )
  }

  /** Run a change; on success apply it and announce it, on failure keep the editor open.
   * `factId` names the fact it changes: if that fact is already gone, its row goes too. */
  async function change(
    work: () => Promise<(memory: Memory) => Memory>,
    done: string,
    factId?: string,
  ) {
    setError(null)
    try {
      apply(await work())
      setStatus((current) => ({ text: done, count: current.count + 1 }))
      return true
    } catch (failure) {
      if (failure instanceof Unauthorized) {
        onLocked()
        return false
      }
      if (failure instanceof NotFound && factId) {
        apply((memory) => ({ ...memory, facts: memory.facts.filter((f) => f.id !== factId) }))
        setError(GONE)
        return false
      }
      setError(FAILED)
      return false
    }
  }

  return (
    <dialog
      ref={dialogRef}
      className="memory-panel"
      aria-labelledby="memory-title"
      onCancel={(event) => {
        // Escape: let the board unmount the panel rather than closing the dialog by itself.
        event.preventDefault()
        onClose()
      }}
    >
      <header className="memory-header">
        <h2 id="memory-title" ref={headingRef} tabIndex={-1}>
          What Orin remembers
        </h2>
        <button type="button" className="icon-button" aria-label="Close memory" onClick={onClose}>
          <X aria-hidden="true" size={18} />
        </button>
      </header>
      <p className="memory-note">
        Orin and your agents use this as background, never as instructions. Deleting a fact
        removes it from shared memory; past conversations may still mention it. Health facts stay
        out of every model and agent unless you share them.
      </p>

      {load.state === 'loading' && <p className="log-quiet">Loading memory…</p>}
      {load.state === 'unavailable' && (
        <p className="log-quiet">This instance keeps no memory (it may be the public demo).</p>
      )}
      {load.state === 'error' && (
        <div className="line-error" role="alert">
          <p>{load.message}</p>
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
          {Boolean(load.memory.held_count) && (
            <HeldReview
            onLocked={onLocked}
            onCount={onHeldCount}
            announce={(text) => setStatus((current) => ({ text, count: current.count + 1 }))}
            onAccepted={(fact) => apply((memory) => ({ ...memory, facts: [fact, ...memory.facts] }))}
            />
          )}
          <ProfileEditor
            profile={load.memory.profile}
            onSave={(profile) =>
              change(async () => {
                const saved = await saveProfile(profile)
                return (memory) => ({ ...memory, profile: saved.profile })
              }, 'Profile saved.')
            }
          />
          <AddFact
            onAdd={(text, kind) =>
              change(async () => {
                const fact = await addFact(text, kind)
                return (memory) => ({ ...memory, facts: [fact, ...memory.facts] })
              }, 'Remembered.')
            }
          />
          {load.memory.facts.length === 0 && Object.keys(load.memory.profile).length === 0 && (
            <p className="log-quiet">Orin doesn't remember anything yet.</p>
          )}
          {GROUPS.map((group) => {
            const facts = load.memory.facts.filter((fact) => fact.kind === group.kind)
            return (
              <section key={group.kind} aria-labelledby={`facts-${group.kind}`}>
                <h3 id={`facts-${group.kind}`} className="memory-subtitle">
                  {group.title}
                </h3>
                {facts.length === 0 ? (
                  <p className="memory-empty">{group.empty}</p>
                ) : (
                  <ul className="facts">
                    {facts.map((fact) => (
                      <FactRow
                        key={fact.id}
                        fact={fact}
                        onEdit={(text) =>
                          change(async () => {
                            const edited = await editFact(fact.id, text)
                            return (memory) => ({
                              ...memory,
                              facts: memory.facts.map((f) => (f.id === fact.id ? edited : f)),
                            })
                          }, 'Fact updated.', fact.id)
                        }
                        onPrivacy={(category, shared) =>
                          change(
                            async () => {
                              const changed = await setFactPrivacy(fact.id, category, shared)
                              return (memory) => ({
                                ...memory,
                                facts: memory.facts.map((f) => (f.id === fact.id ? changed : f)),
                              })
                            },
                            privacyStatus(category, shared),
                            fact.id,
                          )
                        }
                        onDelete={() =>
                          change(async () => {
                            await deleteFact(fact.id)
                            return (memory) => ({
                              ...memory,
                              facts: memory.facts.filter((f) => f.id !== fact.id),
                            })
                          }, 'Fact removed from shared memory.', fact.id)
                        }
                      />
                    ))}
                  </ul>
                )}
              </section>
            )
          })}
        </>
      )}
      <output className="visually-hidden" aria-live="polite">
        <span key={status.count}>{status.text}</span>
      </output>
    </dialog>
  )
}

function ProfileEditor({
  profile,
  onSave,
}: {
  profile: Record<string, string>
  onSave: (profile: Record<string, string>) => Promise<boolean>
}) {
  const [text, setText] = useState<string | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const entries = Object.entries(profile)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (text === null) return
    const parsed = parseProfile(text)
    if ('error' in parsed) return setProblem(parsed.error)
    setBusy(true)
    if (await onSave(parsed.profile)) setText(null)
    setBusy(false)
  }

  return (
    <section aria-labelledby="profile-title">
      <h3 id="profile-title" className="memory-subtitle">
        Profile
      </h3>
      {text === null ? (
        <>
          {entries.length === 0 ? (
            <p className="memory-empty">No profile yet.</p>
          ) : (
            <dl className="profile">
              {entries.map(([key, value]) => (
                <div key={key}>
                  <dt>{key}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
          <button type="button" className="text-button" onClick={() => setText(profileToText(profile))}>
            Edit profile
          </button>
        </>
      ) : (
        <form onSubmit={submit} className="memory-form">
          <label htmlFor="profile-text" className="field-label">
            One <code>key: value</code> per line
          </label>
          <textarea
            id="profile-text"
            rows={6}
            value={text}
            onChange={(event) => {
              setText(event.target.value)
              setProblem(null)
            }}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? 'profile-problem' : undefined}
          />
          {problem && (
            <p id="profile-problem" className="line-error">
              {problem}
            </p>
          )}
          <div className="memory-actions">
            <button type="submit" className="text-button primary" disabled={busy}>
              Save profile
            </button>
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setText(null)
                setProblem(null)
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}
    </section>
  )
}

function AddFact({ onAdd }: { onAdd: (text: string, kind: FactKind) => Promise<boolean> }) {
  const [text, setText] = useState('')
  const [kind, setKind] = useState<FactKind>('note')
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!text.trim()) return
    setBusy(true)
    if (await onAdd(text.trim(), kind)) setText('')
    setBusy(false)
  }

  return (
    <form onSubmit={submit} className="memory-form" aria-label="Add a fact">
      <label htmlFor="new-fact" className="field-label">
        Something Orin should remember
      </label>
      <textarea
        id="new-fact"
        rows={2}
        maxLength={2000}
        value={text}
        onChange={(event) => setText(event.target.value)}
      />
      <div className="memory-actions">
        <label className="kind-choice">
          <input
            type="checkbox"
            checked={kind === 'task'}
            onChange={(event) => setKind(event.target.checked ? 'task' : 'note')}
          />
          It's an open task
        </label>
        <button type="submit" className="text-button primary" disabled={busy || !text.trim()}>
          Remember
        </button>
      </div>
    </form>
  )
}

function privacyStatus(category: Fact['category'], shared: boolean): string {
  if (category !== 'health') return 'No longer marked as health.'
  return shared ? 'Shared with models and agents.' : 'Kept from models and agents.'
}

function FactRow({
  fact,
  onEdit,
  onPrivacy,
  onDelete,
}: {
  fact: Fact
  onEdit: (text: string) => Promise<boolean>
  onPrivacy: (category: Fact['category'], shared: boolean) => Promise<boolean>
  onDelete: () => Promise<boolean>
}) {
  const health = fact.category === 'health'
  const [draft, setDraft] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)

  async function run(work: () => Promise<boolean>, after: () => void) {
    setBusy(true)
    const ok = await work()
    setBusy(false)
    if (ok) after()
  }

  if (draft !== null) {
    const id = `edit-${fact.id}`
    return (
      <li className="fact">
        <form
          className="memory-form"
          onSubmit={(event) => {
            event.preventDefault()
            if (draft.trim()) void run(() => onEdit(draft.trim()), () => setDraft(null))
          }}
        >
          <label htmlFor={id} className="visually-hidden">
            Edit fact
          </label>
          <textarea
            id={id}
            rows={2}
            maxLength={2000}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="memory-actions">
            <button type="submit" className="text-button primary" disabled={busy || !draft.trim()}>
              Save
            </button>
            <button type="button" className="text-button" onClick={() => setDraft(null)}>
              Cancel
            </button>
          </div>
        </form>
      </li>
    )
  }

  return (
    <li className="fact">
      <p className="fact-text">{fact.text}</p>
      <p className="fact-meta">
        from {fact.source} · {new Date(fact.updated_at).toLocaleString()}
        {health && (fact.shared ? ' · Health, shared' : ' · Health, kept from models and agents')}
      </p>
      <div className="memory-actions">
        {confirming ? (
          <>
            <span>Delete from shared memory?</span>
            <button
              type="button"
              className="text-button danger"
              disabled={busy}
              onClick={() => void run(onDelete, () => setConfirming(false))}
            >
              Delete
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
              aria-label={`Edit: ${fact.text}`}
              onClick={() => setDraft(fact.text)}
            >
              Edit
            </button>
            <button
              type="button"
              className="text-button"
              aria-label={`Delete: ${fact.text}`}
              onClick={() => setConfirming(true)}
            >
              Delete
            </button>
            {health ? (
              <>
                <button
                  type="button"
                  className="text-button"
                  aria-label={`${fact.shared ? 'Stop sharing' : 'Share'}: ${fact.text}`}
                  disabled={busy}
                  onClick={() => void run(() => onPrivacy('health', !fact.shared), () => {})}
                >
                  {fact.shared ? 'Stop sharing' : 'Share'}
                </button>
                <button
                  type="button"
                  className="text-button"
                  aria-label={`Not health: ${fact.text}`}
                  disabled={busy}
                  onClick={() => void run(() => onPrivacy(null, false), () => {})}
                >
                  Not health
                </button>
              </>
            ) : (
              <button
                type="button"
                className="text-button"
                aria-label={`Mark as health: ${fact.text}`}
                disabled={busy}
                onClick={() => void run(() => onPrivacy('health', false), () => {})}
              >
                Mark as health
              </button>
            )}
          </>
        )}
      </div>
    </li>
  )
}
