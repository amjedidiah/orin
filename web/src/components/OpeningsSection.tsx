import { type FormEvent, useCallback, useEffect, useState } from 'react'
import {
  NotFound,
  Refused,
  Unauthorized,
  deleteApplication,
  fetchApplication,
  fetchApplications,
  markApplication,
  saveApplicationDraft,
} from '../api'
import type { Application, ApplicationDetail, ApplicationDraft } from '../types'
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
  | { state: 'ready'; items: Application[] }

const FAILED = "That didn't work. Check your connection and try again."
const GONE = 'That application is already gone.'

const STATUS: Record<Application['status'], string> = {
  new: 'new',
  drafted: 'draft ready',
  applied: 'applied',
  dismissed: 'dismissed',
}

/** Only a web address can be a link; a board could send anything in its URL field. */
function safeUrl(url: string): string | null {
  return /^https?:\/\//i.test(url) ? url : null
}

function where(item: Application): string {
  const parts = [item.location, item.remote ? 'remote' : '', item.employment_type]
  return parts.filter(Boolean).join(' · ')
}

export function OpeningsSection({ onLocked }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  // The application whose details are open, once they've loaded.
  const [open, setOpen] = useState<ApplicationDetail | null>(null)
  const [opening, setOpening] = useState<string | null>(null)
  // The application whose request is running, so its buttons can't start a second one.
  const [busyId, setBusyId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [status, setStatus] = useState({ text: '', count: 0 })

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', items: await fetchApplications() })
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

  function update(item: Application) {
    setLoad((current) =>
      current.state === 'ready'
        ? { state: 'ready', items: current.items.map((i) => (i.id === item.id ? item : i)) }
        : current,
    )
    setOpen((current) => (current?.id === item.id ? { ...current, ...item } : current))
  }

  function remove(id: string) {
    setLoad((current) =>
      current.state === 'ready'
        ? { state: 'ready', items: current.items.filter((i) => i.id !== id) }
        : current,
    )
    setOpen((current) => (current?.id === id ? null : current))
  }

  /** Run one change on an application; on success announce `done`. */
  async function change(id: string, work: () => Promise<void>, done: string): Promise<boolean> {
    setError(null)
    setBusyId(id)
    try {
      await work()
      setStatus((current) => ({ text: done, count: current.count + 1 }))
      return true
    } catch (failure) {
      if (failure instanceof Unauthorized) {
        onLocked()
        return false
      }
      if (failure instanceof NotFound) {
        remove(id)
        setError(GONE)
      } else if (failure instanceof Refused) setError(failure.message)
      else setError(FAILED)
      return false
    } finally {
      setBusyId(null)
    }
  }

  async function toggle(item: Application) {
    if (open?.id === item.id) return setOpen(null)
    setError(null)
    setOpening(item.id)
    try {
      setOpen(await fetchApplication(item.id))
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof NotFound) {
        remove(item.id)
        setError(GONE)
      } else setError(FAILED)
    } finally {
      setOpening(null)
    }
  }

  return (
    <section aria-labelledby="openings-title">
      <h3 id="openings-title" className="memory-subtitle">
        Openings
      </h3>
      {load.state === 'loading' && <p className="log-quiet">Loading openings…</p>}
      {load.state === 'unavailable' && (
        <p className="log-quiet">This instance has no job search (it may be the public demo).</p>
      )}
      {load.state === 'error' && (
        <div className="line-error" role="alert">
          <p>Couldn't load the openings.</p>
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
      {load.state === 'ready' &&
        (load.items.length === 0 ? (
          <p className="memory-empty">
            No openings yet. Add a job search in Jobs, and a job_boards line to your profile in
            Memory, such as job_boards: greenhouse:acme.
          </p>
        ) : (
          <ul className="facts">
            {load.items.map((item) => {
              const expanded = open?.id === item.id
              const detailsId = `application-${item.id}`
              return (
                <li key={item.id} className="fact" data-status={item.status}>
                  <p className="fact-text">
                    <strong>{item.title}</strong> at {item.company}
                    {' · '}
                    {item.score === null ? 'not scored yet' : `score ${item.score}`}
                    {' · '}
                    {STATUS[item.status]}
                  </p>
                  {item.reason && <p className="fact-meta">{item.reason}</p>}
                  {where(item) && <p className="fact-meta">{where(item)}</p>}
                  <div className="memory-actions">
                    <button
                      type="button"
                      className="text-button"
                      aria-expanded={expanded}
                      aria-controls={detailsId}
                      disabled={opening === item.id}
                      onClick={() => void toggle(item)}
                    >
                      {expanded ? 'Close' : opening === item.id ? 'Opening…' : 'Open'}
                    </button>
                  </div>
                  {expanded && open && (
                    <Details
                      id={detailsId}
                      item={open}
                      busy={busyId === item.id}
                      onSave={(draft) =>
                        change(
                          item.id,
                          async () => {
                            const saved = await saveApplicationDraft(item.id, draft)
                            setOpen(saved)
                            update(saved)
                          },
                          'Saved your edits.',
                        )
                      }
                      onMark={(next) =>
                        void change(
                          item.id,
                          async () => update(await markApplication(item.id, next)),
                          next === 'applied' ? 'Marked as applied.' : 'Dismissed.',
                        )
                      }
                      onDelete={() =>
                        void change(
                          item.id,
                          async () => {
                            await deleteApplication(item.id)
                            remove(item.id)
                          },
                          'Deleted the application.',
                        )
                      }
                    />
                  )}
                </li>
              )
            })}
          </ul>
        ))}
      <output className="visually-hidden" aria-live="polite">
        <span key={status.count}>{status.text}</span>
      </output>
    </section>
  )
}

type DetailsProps = {
  id: string
  item: ApplicationDetail
  busy: boolean
  onSave: (draft: ApplicationDraft) => Promise<boolean>
  onMark: (status: 'applied' | 'dismissed') => void
  onDelete: () => void
}

function Details({ id, item, busy, onSave, onMark, onDelete }: DetailsProps) {
  const [editing, setEditing] = useState<ApplicationDraft | null>(null)
  const url = safeUrl(item.url)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!editing || !editing.cv.trim() || !editing.cover_letter.trim()) return
    if (await onSave({ cv: editing.cv.trim(), cover_letter: editing.cover_letter.trim() })) {
      setEditing(null)
    }
  }

  return (
    <div id={id} className="application-details">
      {url && (
        <p className="fact-meta">
          <a href={url} target="_blank" rel="noopener noreferrer">
            Read the posting on the company's job board
          </a>
        </p>
      )}
      {!item.draft && (
        <p className="memory-empty">
          No draft yet. The job search drafts the best matches on its next run.
        </p>
      )}
      {item.draft && editing && (
        <form onSubmit={submit} className="memory-form" aria-label="Edit the drafts">
          <label htmlFor={`${id}-letter`} className="field-label">
            Cover letter
          </label>
          <textarea
            id={`${id}-letter`}
            rows={8}
            maxLength={30000}
            value={editing.cover_letter}
            onChange={(e) => setEditing({ ...editing, cover_letter: e.target.value })}
          />
          <label htmlFor={`${id}-cv`} className="field-label">
            Tailored CV, in Markdown
          </label>
          <textarea
            id={`${id}-cv`}
            rows={10}
            maxLength={30000}
            value={editing.cv}
            onChange={(e) => setEditing({ ...editing, cv: e.target.value })}
          />
          <div className="memory-actions">
            <button
              type="submit"
              className="text-button primary"
              disabled={busy || !editing.cv.trim() || !editing.cover_letter.trim()}
            >
              Save edits
            </button>
            <button type="button" className="text-button" onClick={() => setEditing(null)}>
              Cancel
            </button>
          </div>
        </form>
      )}
      {item.draft && !editing && (
        <>
          <h4 className="cv-version-title">Cover letter</h4>
          <p className="fact-text cv-document">{item.draft.cover_letter}</p>
          <CopyButton text={item.draft.cover_letter} label="Copy cover letter" short="Copy" />
          <h4 className="cv-version-title">Tailored CV</h4>
          <div className="cv-document">
            <AnswerMarkdown text={item.draft.cv} />
          </div>
          <CopyButton text={item.draft.cv} label="Copy tailored CV as Markdown" short="Copy" />
        </>
      )}
      <div className="memory-actions">
        {item.draft && !editing && (
          <button
            type="button"
            className="text-button"
            disabled={busy}
            onClick={() => item.draft && setEditing(item.draft)}
          >
            Edit
          </button>
        )}
        {item.status !== 'applied' && (
          <button
            type="button"
            className="text-button"
            disabled={busy}
            onClick={() => onMark('applied')}
          >
            Mark as applied
          </button>
        )}
        {item.status !== 'dismissed' && (
          <button
            type="button"
            className="text-button"
            disabled={busy}
            onClick={() => onMark('dismissed')}
          >
            Dismiss
          </button>
        )}
        <button type="button" className="text-button danger" disabled={busy} onClick={onDelete}>
          Delete
        </button>
      </div>
    </div>
  )
}
