import { type ChangeEvent, type FormEvent, useCallback, useEffect, useState } from 'react'
import {
  NotFound,
  Refused,
  Unauthorized,
  acceptCV,
  buildCV,
  discardCVProposal,
  fetchCV,
  saveCV,
  uploadCV,
} from '../api'
import type { CV, CVVersion } from '../types'
import { AnswerMarkdown } from './AnswerMarkdown'
import { CopyButton } from './CopyButton'

type Props = {
  /** The session ended while the panel was open. */
  onLocked: () => void
}

type Load =
  | { state: 'loading' }
  | { state: 'error' }
  | { state: 'unavailable' }
  | { state: 'ready'; cv: CV }

type Busy = 'build' | 'upload' | 'save' | 'accept' | 'discard'

/** What the editor is changing: the accepted CV, a proposal (by id) before accepting it, or a
 * new one. */
type Editing =
  | { target: 'accepted' | 'new'; text: string }
  | { target: 'proposal'; text: string; id: string }

const FAILED = "That didn't work. Check your connection and try again."
const ACCEPTS = '.pdf,.docx,.txt,.md,application/pdf,text/plain,text/markdown'
const MAX_CHARS = 30000

const FROM: Record<CVVersion['source'], string> = {
  upload: 'your file',
  edit: 'your own text',
  google_docs: 'Google Docs',
  gmail: 'your sent Gmail',
}

function origin(version: CVVersion): string {
  const when = new Date(version.created_at).toLocaleDateString()
  const detail = version.source === 'edit' ? '' : `: ${version.detail}`
  return `From ${FROM[version.source]}${detail}, ${when}.`
}

const BUSY_STATUS: Record<Busy, string> = {
  build: 'Looking for your CV. Building one from mail can take a minute.',
  upload: 'Reading your file…',
  save: 'Saving…',
  accept: 'Accepting…',
  discard: 'Discarding…',
}

export function CVSection({ onLocked }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  const [busy, setBusy] = useState<Busy | null>(null)
  const [editing, setEditing] = useState<Editing | null>(null)
  const [error, setError] = useState<string | null>(null)
  // `count` gives each announcement its own node, so a repeated message is read again.
  const [status, setStatus] = useState({ text: '', count: 0 })

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', cv: await fetchCV() })
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof NotFound) return setLoad({ state: 'unavailable' })
      setLoad({ state: 'error' })
    }
  }, [onLocked])

  useEffect(() => {
    // Fetch on open; every state update in `refresh` after the first happens after an await.
    // oxlint-disable-next-line react/set-state-in-effect
    void refresh()
  }, [refresh])

  /** Run one change; on success show the CV the server sent back and announce `done`. */
  async function change(kind: Busy, work: () => Promise<CV>, done: string): Promise<boolean> {
    setError(null)
    setBusy(kind)
    try {
      const cv = await work()
      setLoad({ state: 'ready', cv })
      setStatus((current) => ({ text: done, count: current.count + 1 }))
      return true
    } catch (failure) {
      if (failure instanceof Unauthorized) {
        onLocked()
        return false
      }
      if (failure instanceof Refused) {
        setError(failure.message)
        // A newer proposal arrived meanwhile: show it, so the owner reviews what they accept.
        if (kind === 'accept' || kind === 'discard') {
          setEditing(null)
          void refresh()
        }
      } else if (failure instanceof NotFound) {
        setError('That changed meanwhile. Showing the latest.')
        void refresh()
      } else setError(FAILED)
      return false
    } finally {
      setBusy(null)
    }
  }

  async function upload(event: ChangeEvent<HTMLInputElement>) {
    const input = event.currentTarget
    const file = input.files?.[0]
    input.value = '' // the same file can be picked again after a refusal
    if (!file) return
    await change('upload', () => uploadCV(file), 'Read your file. Check the proposed CV.')
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!editing || !editing.text.trim()) return
    const text = editing.text.trim()
    const target = editing
    const saved =
      target.target === 'proposal'
        ? await change('accept', () => acceptCV(target.id, text), 'Accepted your edited CV.')
        : await change('save', () => saveCV(text), 'Saved your CV.')
    if (saved) setEditing(null)
  }

  if (load.state === 'loading') return <p className="log-quiet">Loading your CV…</p>
  if (load.state === 'unavailable') {
    return <p className="log-quiet">This instance keeps no CV (it may be the public demo).</p>
  }
  if (load.state === 'error') {
    return (
      <div className="line-error" role="alert">
        <p>Couldn't load your CV.</p>
        <button type="button" className="text-button" onClick={() => void refresh()}>
          Try again
        </button>
      </div>
    )
  }

  const { accepted, proposal, sources } = load.cv
  const canBuild = sources.google_docs || sources.gmail
  const locked = busy !== null

  return (
    <section aria-labelledby="cv-title" aria-busy={locked || undefined}>
      <h3 id="cv-title" className="memory-subtitle">
        Master CV
      </h3>
      {error && (
        <p className="line-error" role="alert">
          {error}
        </p>
      )}
      {busy && (
        <p className="log-quiet" role="status">
          {BUSY_STATUS[busy]}
        </p>
      )}

      {editing ? (
        <form onSubmit={submit} className="memory-form" aria-label="Edit your CV">
          <label htmlFor="cv-text" className="field-label">
            Your CV, in Markdown
          </label>
          <textarea
            id="cv-text"
            rows={14}
            maxLength={MAX_CHARS}
            value={editing.text}
            onChange={(event) => setEditing({ ...editing, text: event.target.value })}
          />
          <div className="memory-actions">
            <button
              type="submit"
              className="text-button primary"
              disabled={locked || !editing.text.trim()}
            >
              {editing.target === 'proposal' ? 'Save and accept' : 'Save CV'}
            </button>
            <button type="button" className="text-button" onClick={() => setEditing(null)}>
              Cancel
            </button>
          </div>
        </form>
      ) : (
        <>
          {proposal && (
            <section className="cv-version" aria-labelledby="cv-proposal-title">
              <h4 id="cv-proposal-title" className="cv-version-title">
                Proposed CV, waiting for your review
              </h4>
              <p className="fact-meta">{origin(proposal)}</p>
              {proposal.note && <p className="fact-meta">{proposal.note}</p>}
              <div className="cv-document">
                <AnswerMarkdown text={proposal.markdown} />
              </div>
              <div className="memory-actions">
                <button
                  type="button"
                  className="text-button primary"
                  disabled={locked}
                  onClick={() =>
                    void change('accept', () => acceptCV(proposal.id), 'Accepted the proposed CV.')
                  }
                >
                  Accept
                </button>
                <button
                  type="button"
                  className="text-button"
                  disabled={locked}
                  onClick={() =>
                    setEditing({ target: 'proposal', text: proposal.markdown, id: proposal.id })
                  }
                >
                  Edit before accepting
                </button>
                <button
                  type="button"
                  className="text-button danger"
                  disabled={locked}
                  onClick={() =>
                    void change(
                      'discard',
                      () => discardCVProposal(proposal.id),
                      'Discarded the proposed CV.',
                    )
                  }
                >
                  Discard
                </button>
              </div>
            </section>
          )}

          {accepted ? (
            <section className="cv-version" aria-labelledby="cv-accepted-title">
              <h4 id="cv-accepted-title" className="cv-version-title">
                Your accepted CV
              </h4>
              <p className="fact-meta">{origin(accepted)}</p>
              <div className="cv-document">
                <AnswerMarkdown text={accepted.markdown} />
              </div>
              <div className="memory-actions">
                <CopyButton text={accepted.markdown} label="Copy CV as Markdown" short="Copy" />
                <button
                  type="button"
                  className="text-button"
                  disabled={locked}
                  onClick={() => setEditing({ target: 'accepted', text: accepted.markdown })}
                >
                  Edit
                </button>
              </div>
            </section>
          ) : (
            !proposal && (
              <p className="memory-empty">
                No CV yet. Upload or paste yours, or let Orin find or build one.
              </p>
            )
          )}

          <div className="cv-sources">
            <label className="text-button cv-upload">
              Upload a PDF, Word or text file
              <input
                type="file"
                accept={ACCEPTS}
                className="visually-hidden"
                disabled={locked}
                onChange={(event) => void upload(event)}
              />
            </label>
            {!accepted && (
              <button
                type="button"
                className="text-button"
                disabled={locked}
                onClick={() => setEditing({ target: 'new', text: '' })}
              >
                Paste your CV
              </button>
            )}
            <button
              type="button"
              className="text-button"
              disabled={locked || !canBuild}
              aria-describedby="cv-build-help"
              onClick={() =>
                void change('build', buildCV, 'A proposed CV is ready for your review.')
              }
            >
              {accepted ? 'Find or build again' : 'Find or build'}
            </button>
            <p id="cv-build-help" className="fact-meta">
              {canBuild
                ? 'Looks for a CV in your Google Docs first, then builds one from your sent Gmail.'
                : 'Connect Google Docs or Gmail to let Orin find or build a CV.'}
            </p>
          </div>
        </>
      )}
      <output className="visually-hidden" aria-live="polite">
        <span key={status.count}>{status.text}</span>
      </output>
    </section>
  )
}
