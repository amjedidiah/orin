import { X } from 'lucide-react'
import { type FormEvent, useCallback, useEffect, useRef, useState } from 'react'
import {
  NotFound,
  Refused,
  Unauthorized,
  createJob,
  deleteJob,
  fetchJobs,
  pauseJob,
  runJob,
} from '../api'
import type { Job, JobKind, NewJob } from '../types'

type Props = {
  onClose: () => void
  /** The session ended while the panel was open. */
  onLocked: () => void
}

type Load =
  | { state: 'loading' }
  | { state: 'error' }
  | { state: 'unavailable' }
  | { state: 'ready'; jobs: Job[] }

const FAILED = "That didn't work. Check your connection and try again."

/** The time zone this browser is in, offered as the default for new jobs. */
function localZone(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined
  } catch {
    return undefined
  }
}

function lastRunLine(job: Job): string {
  const run = job.last_run
  if (!run) return 'Not run yet.'
  const when = new Date(run.ran_at).toLocaleString()
  return `${run.ok ? 'Last ran' : 'Last run failed'} ${when}: ${run.summary}`
}

export function JobsPanel({ onClose, onLocked }: Props) {
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  const [status, setStatus] = useState('')
  const [error, setError] = useState<string | null>(null)
  // The job whose request is running, so its buttons can't start a second one.
  const [busyId, setBusyId] = useState<string | null>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)

  const refresh = useCallback(async () => {
    setLoad({ state: 'loading' })
    try {
      setLoad({ state: 'ready', jobs: await fetchJobs() })
    } catch (failure) {
      if (failure instanceof Unauthorized) return onLocked()
      if (failure instanceof NotFound) return setLoad({ state: 'unavailable' })
      setLoad({ state: 'error' })
    }
  }, [onLocked])

  useEffect(() => {
    headingRef.current?.focus()
    // Fetch on open; every state update in `refresh` after the first happens after an await.
    // oxlint-disable-next-line react/set-state-in-effect
    void refresh()
  }, [refresh])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  async function change(
    work: () => Promise<(jobs: Job[]) => Job[]>,
    done: string,
    jobId?: string,
  ) {
    setError(null)
    if (jobId) setBusyId(jobId)
    try {
      const apply = await work()
      setLoad((current) =>
        current.state === 'ready' ? { state: 'ready', jobs: apply(current.jobs) } : current,
      )
      setStatus(done)
      return true
    } catch (failure) {
      if (failure instanceof Unauthorized) {
        onLocked()
        return false
      }
      if (failure instanceof Refused) setError(failure.message)
      else if (failure instanceof NotFound) setError('That job is already gone. Reload to see.')
      else setError(FAILED)
      return false
    } finally {
      if (jobId) setBusyId(null)
    }
  }

  const replace = (job: Job) => (jobs: Job[]) => jobs.map((j) => (j.id === job.id ? job : j))

  return (
    <div className="memory-backdrop">
      <section className="memory-panel" role="dialog" aria-modal="true" aria-labelledby="jobs-title">
        <header className="memory-header">
          <h2 id="jobs-title" ref={headingRef} tabIndex={-1}>
            Scheduled jobs
          </h2>
          <button type="button" className="icon-button" aria-label="Close jobs" onClick={onClose}>
            <X aria-hidden="true" size={18} />
          </button>
        </header>
        <p className="memory-note">
          Orin runs each job on its schedule and keeps the result in your history: a prompt's
          answer, or what a job search found. Times use cron's five fields: minute, hour, day of
          month, month and weekday.
        </p>

        {load.state === 'loading' && <p className="log-quiet">Loading jobs…</p>}
        {load.state === 'unavailable' && (
          <p className="log-quiet">This instance has no scheduled jobs (it may be the public demo).</p>
        )}
        {load.state === 'error' && (
          <div className="line-error" role="alert">
            <p>Couldn't load the jobs.</p>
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
            <AddJob
              onAdd={(job) =>
                change(async () => {
                  const created = await createJob(job)
                  return (jobs) => [...jobs, created]
                }, `Added ${job.name}.`)
              }
            />
            {load.jobs.length === 0 ? (
              <p className="memory-empty">No jobs yet.</p>
            ) : (
              <ul className="facts">
                {load.jobs.map((job) => (
                  <li key={job.id} className="fact">
                    <p className="fact-text">
                      <strong>{job.name}</strong> · <code>{job.schedule}</code> ({job.timezone})
                      {job.paused && ' · paused'}
                      {job.telegram && ' · sent to Telegram'}
                      {job.agent_id && ` · handed to ${job.agent_id}`}
                    </p>
                    <p className="fact-meta">
                      {job.kind === 'job_search'
                        ? 'Searches your job boards and drafts applications to review.'
                        : job.prompt}
                    </p>
                    <p className="fact-meta">{lastRunLine(job)}</p>
                    <div className="memory-actions">
                      <button
                        type="button"
                        className="text-button"
                        disabled={busyId === job.id}
                        onClick={() =>
                          void change(async () => {
                            const run = await runJob(job.id)
                            return (jobs) =>
                              jobs.map((j) => (j.id === job.id ? { ...j, last_run: run } : j))
                          }, `Ran ${job.name}.`, job.id)
                        }
                      >
                        Run now
                      </button>
                      <button
                        type="button"
                        className="text-button"
                        disabled={busyId === job.id}
                        onClick={() =>
                          void change(
                            async () => replace(await pauseJob(job.id, !job.paused)),
                            `${job.paused ? 'Resumed' : 'Paused'} ${job.name}.`,
                            job.id,
                          )
                        }
                      >
                        {job.paused ? 'Resume' : 'Pause'}
                      </button>
                      <button
                        type="button"
                        className="text-button danger"
                        disabled={busyId === job.id}
                        onClick={() =>
                          void change(async () => {
                            await deleteJob(job.id)
                            return (jobs) => jobs.filter((j) => j.id !== job.id)
                          }, `Deleted ${job.name}.`, job.id)
                        }
                      >
                        Delete
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
        <p className="visually-hidden" role="status">
          {status}
        </p>
      </section>
    </div>
  )
}

function AddJob({ onAdd }: { onAdd: (job: NewJob) => Promise<boolean> }) {
  const [name, setName] = useState('')
  const [schedule, setSchedule] = useState('0 9 * * 1-5')
  const [kind, setKind] = useState<JobKind>('prompt')
  const [prompt, setPrompt] = useState('')
  const [telegram, setTelegram] = useState(false)
  const [busy, setBusy] = useState(false)
  const ready = Boolean(name.trim() && schedule.trim() && (kind === 'job_search' || prompt.trim()))

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!ready) return
    setBusy(true)
    const added = await onAdd({
      name: name.trim(),
      schedule: schedule.trim(),
      kind,
      prompt: kind === 'prompt' ? prompt.trim() : undefined,
      timezone: localZone(),
      telegram,
    })
    setBusy(false)
    if (added) {
      setName('')
      setPrompt('')
      setTelegram(false)
    }
  }

  return (
    <form onSubmit={submit} className="memory-form" aria-label="Add a job">
      <label htmlFor="job-name" className="field-label">
        Name
      </label>
      <input id="job-name" maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />
      <label htmlFor="job-schedule" className="field-label">
        Schedule
      </label>
      <input
        id="job-schedule"
        maxLength={100}
        value={schedule}
        aria-describedby="job-schedule-help"
        onChange={(e) => setSchedule(e.target.value)}
      />
      <p id="job-schedule-help" className="fact-meta">
        0 9 * * 1-5 runs at 9:00 on weekdays, in this device's time zone.
      </p>
      <fieldset className="kind-choices">
        <legend className="field-label">What it does</legend>
        <label className="kind-choice">
          <input
            type="radio"
            name="job-kind"
            checked={kind === 'prompt'}
            onChange={() => setKind('prompt')}
          />
          Answers a prompt
        </label>
        <label className="kind-choice">
          <input
            type="radio"
            name="job-kind"
            checked={kind === 'job_search'}
            onChange={() => setKind('job_search')}
          />
          Searches for jobs
        </label>
      </fieldset>
      {kind === 'prompt' ? (
        <>
          <label htmlFor="job-prompt" className="field-label">
            Prompt
          </label>
          <textarea
            id="job-prompt"
            rows={3}
            maxLength={8000}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
          />
        </>
      ) : (
        <p className="fact-meta">
          Uses your accepted CV from Applications and the job_ lines in your profile, and drafts
          applications for you to review there.
        </p>
      )}
      <div className="memory-actions">
        <label className="kind-choice">
          <input type="checkbox" checked={telegram} onChange={(e) => setTelegram(e.target.checked)} />
          Send each result to Telegram
        </label>
        <button type="submit" className="text-button primary" disabled={busy || !ready}>
          Add job
        </button>
      </div>
    </form>
  )
}
