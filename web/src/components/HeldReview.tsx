import { useCallback, useEffect, useState } from 'react'
import { NotFound, Refused, Unauthorized, acceptFact, deleteFact, fetchHeld, reviewConversation } from '../api'
import type { Fact, Held } from '../types'

type Props = {
  /** A note the owner accepted: it joins the facts. */
  onAccepted: (fact: Fact) => void
  /** How many items still wait, after each change. */
  onCount?: (count: number) => void
  onLocked: () => void
  announce: (text: string) => void
}

type Load = { state: 'loading' } | { state: 'error' } | { state: 'ready'; held: Held }

/** Notes and conversations from outside agents, kept from every model and agent until the
 * owner accepts them. Their text is the agent's, shown as written and never followed. */
export function HeldReview({ onAccepted, onCount, onLocked, announce }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  const [busyId, setBusyId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', held: await fetchHeld() })
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      setLoad({ state: 'error' })
    }
  }, [onLocked])

  // The board's Memory button shows how many still wait.
  const count = load.state === 'ready' ? load.held.count : null
  useEffect(() => {
    if (count !== null) onCount?.(count)
  }, [count, onCount])

  useEffect(() => {
    // Fetch on open; every state update in `refresh` after the first happens after an await.
    // oxlint-disable-next-line react/set-state-in-effect
    void refresh()
  }, [refresh])

  async function review(id: string, work: () => Promise<void>, done: string) {
    setBusyId(id)
    setError(null)
    try {
      await work()
      setLoad((current) => {
        if (current.state !== 'ready') return current
        const facts = current.held.facts.filter((f) => f.id !== id)
        const conversations = current.held.conversations.filter((c) => c.id !== id)
        const left = facts.length + conversations.length
        return { state: 'ready', held: { facts, conversations, count: left } }
      })
      announce(done)
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof Refused || failure instanceof NotFound) {
        setError('That was already reviewed. Reload to see.')
      } else {
        setError("That didn't save. Check your connection and try again.")
      }
    } finally {
      setBusyId(null)
    }
  }

  if (load.state === 'loading') return null
  if (load.state === 'error') {
    return (
      <div className="line-error" role="alert">
        <p>Couldn't load what outside agents wrote.</p>
        <button type="button" className="text-button" onClick={() => void refresh()}>
          Try again
        </button>
      </div>
    )
  }
  const { facts, conversations } = load.held
  if (facts.length === 0 && conversations.length === 0) return null
  return (
    <section aria-labelledby="held-title" className="held-review">
      <h3 id="held-title" className="memory-subtitle">
        Held for review ({facts.length + conversations.length})
      </h3>
      <p className="fact-meta">
        Outside agents wrote these. No model or agent sees them until you accept them.
      </p>
      {error && (
        <p className="line-error" role="alert">
          {error}
        </p>
      )}
      <ul className="facts">
        {facts.map((fact) => (
          <li key={fact.id} className="fact">
            <p className="fact-text">{fact.text}</p>
            <p className="fact-meta">
              note from {fact.source} · {new Date(fact.updated_at).toLocaleString()}
            </p>
            <div className="memory-actions">
              <button
                type="button"
                className="text-button primary"
                aria-label={`Accept: ${fact.text}`}
                disabled={busyId === fact.id}
                onClick={() =>
                  void review(
                    fact.id,
                    async () => onAccepted(await acceptFact(fact.id)),
                    'Accepted: models and agents can use it now.',
                  )
                }
              >
                Accept
              </button>
              <button
                type="button"
                className="text-button danger"
                aria-label={`Reject: ${fact.text}`}
                disabled={busyId === fact.id}
                onClick={() => void review(fact.id, () => deleteFact(fact.id), 'Rejected and deleted.')}
              >
                Reject
              </button>
            </div>
          </li>
        ))}
        {conversations.map((conversation) => (
          <li key={conversation.id} className="fact">
            <p className="fact-text">{conversation.prompt}</p>
            {conversation.response && <p className="card-description">{conversation.response}</p>}
            <p className="fact-meta">
              conversation from {conversation.source} ·{' '}
              {new Date(conversation.created_at).toLocaleString()}
            </p>
            <div className="memory-actions">
              <button
                type="button"
                className="text-button primary"
                aria-label={`Accept conversation: ${conversation.prompt}`}
                disabled={busyId === conversation.id}
                onClick={() =>
                  void review(
                    conversation.id,
                    () => reviewConversation(conversation.id, true),
                    'Accepted: models and agents can use it now.',
                  )
                }
              >
                Accept
              </button>
              <button
                type="button"
                className="text-button danger"
                aria-label={`Keep private: ${conversation.prompt}`}
                disabled={busyId === conversation.id}
                onClick={() =>
                  void review(
                    conversation.id,
                    () => reviewConversation(conversation.id, false),
                    'Kept private: it stays in your history only.',
                  )
                }
              >
                Keep private
              </button>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}
