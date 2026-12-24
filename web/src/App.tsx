import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  NotConfigured,
  RateLimited,
  Unauthorized,
  answerHandoff,
  cancelHandoff,
  rateHandoff,
  decideHandoff,
  createSession,
  endSession,
  fetchHandoff,
  fetchHeldCount,
  fetchHistory,
  fetchSessionRequired,
  fetchTargets,
  forgetLegacyToken,
  streamChat,
  transcribe,
} from './api'
import {
  applyEvent,
  applyHandoff,
  newTurn,
  patchedTarget,
  turnFromHistory,
  unfinishedHandoffIds,
} from './board'
import { AgentsPanel } from './components/AgentsPanel'
import { ApplicationsPanel } from './components/ApplicationsPanel'
import { CallSlip } from './components/CallSlip'
import { Composer } from './components/Composer'
import { Cord } from './components/Cord'
import { JackField } from './components/JackField'
import { JobsPanel } from './components/JobsPanel'
import { MemoryPanel } from './components/MemoryPanel'
import { Offline } from './components/Offline'
import { OperatorKey } from './components/OperatorKey'
import type { ReplayLine } from './replay'
import type { HandoffRating, Target, Turn } from './types'

const EXAMPLES = [
  'Write a launch announcement for my side project, with a headline and three key features.',
  "Translate 'We launch on Friday' into French.",
  'Make a launch banner for my side project.',
]

type Lock = 'open' | 'locked' | 'rejected' | 'unconfigured'

type Line = Pick<ReplayLine, 'fetchTargets' | 'fetchHistory' | 'streamChat'>

const LIVE_LINE: Line = { fetchTargets, fetchHistory, streamChat }

// Dev only: `?replay=<name>` swaps the server for a labelled synthetic call (see replay.ts).
const REPLAY_NAME = import.meta.env.DEV ? new URLSearchParams(location.search).get('replay') : null

// How often the board asks about handoffs an agent hasn't finished yet.
const HANDOFF_POLL_MS = 5000

const UNREACHABLE = 'Orin is unreachable right now. Check that the server is running, then reload.'

function App() {
  const [targets, setTargets] = useState<Target[]>([])
  const [turns, setTurns] = useState<Turn[]>([])
  const [lock, setLock] = useState<Lock>('open')
  const [loaded, setLoaded] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [unreachable, setUnreachable] = useState(false)
  const [retrying, setRetrying] = useState(false)
  const [busy, setBusy] = useState(false)
  const [announcement, setAnnouncement] = useState('')
  const [replay, setReplay] = useState<ReplayLine | null>(null)
  const [unlocking, setUnlocking] = useState(false)
  const [sessionRequired, setSessionRequired] = useState(false)
  const [memoryOpen, setMemoryOpen] = useState(false)
  // Notes and conversations from outside agents waiting for the owner's review.
  const [held, setHeld] = useState(0)
  const memoryButtonRef = useRef<HTMLButtonElement>(null)
  const [jobsOpen, setJobsOpen] = useState(false)
  const [applicationsOpen, setApplicationsOpen] = useState(false)
  const applicationsButtonRef = useRef<HTMLButtonElement>(null)
  const [agentsOpen, setAgentsOpen] = useState(false)
  const agentsButtonRef = useRef<HTMLButtonElement>(null)
  const line = useRef<Line>(LIVE_LINE)

  const boardRef = useRef<HTMLDivElement>(null)
  const logRef = useRef<HTMLDivElement>(null)
  const [sockets, setSockets] = useState<Record<string, HTMLElement>>({})
  const [plug, setPlug] = useState<HTMLElement | null>(null)
  const stickToBottom = useRef(true)

  const names = useMemo(() => new Map(targets.map((t) => [t.id, t])), [targets])

  const load = useCallback(async () => {
    try {
      if (import.meta.env.DEV && REPLAY_NAME) {
        const found = (await import('./replay')).replayLine(REPLAY_NAME)
        if (found) line.current = found
        setReplay(found)
      }
      const [nextTargets, history, required] = await Promise.all([
        line.current.fetchTargets(),
        line.current.fetchHistory(),
        line.current === LIVE_LINE ? fetchSessionRequired() : false,
      ])
      setTargets(nextTargets)
      setTurns(history.reverse().map(turnFromHistory))
      // Agents and their memory are the owner's alone: none in a replay or the public demo.
      if (line.current === LIVE_LINE) fetchHeldCount().then(setHeld, () => setHeld(0))
      setSessionRequired(required)
      setLock('open')
      setLoadError(null)
      setUnreachable(false)
    } catch (error) {
      if (error instanceof Unauthorized || error instanceof NotConfigured) {
        setLock(error instanceof NotConfigured ? 'unconfigured' : 'locked')
        setLoadError(null)
        setUnreachable(false)
      } else {
        setUnreachable(true)
      }
    } finally {
      setLoaded(true)
    }
  }, [])

  useEffect(() => {
    forgetLegacyToken()
    // Fetch on mount; every state update in `load` happens after an await.
    // oxlint-disable-next-line react/set-state-in-effect
    void load()
  }, [load])

  const retry = useCallback(async () => {
    setRetrying(true)
    try {
      await load()
    } finally {
      setRetrying(false)
    }
  }, [load])

  // Coming back online is the moment to try again, so nobody has to press anything.
  useEffect(() => {
    if (!unreachable) return
    const again = () => void retry()
    window.addEventListener('online', again)
    return () => window.removeEventListener('online', again)
  }, [unreachable, retry])

  // An agent answers a handoff whenever it next checks Orin, so the board asks until it does.
  const pendingHandoffs = useMemo(() => unfinishedHandoffIds(turns).join(' '), [turns])
  useEffect(() => {
    if (!pendingHandoffs || lock !== 'open' || line.current !== LIVE_LINE) return
    const ids = pendingHandoffs.split(' ')
    let stopped = false
    let polling = false
    const poll = async () => {
      // One poll at a time, so a slow answer can never overwrite a newer one.
      if (polling) return
      polling = true
      try {
        const found = await Promise.all(
          ids.map((id) =>
            fetchHandoff(id).catch((error: unknown) => {
              if (error instanceof Unauthorized) throw error
              return null // a network blip: the next poll tries again
            }),
          ),
        )
        if (stopped) return
        setTurns((all) => found.reduce((acc, detail) => (detail ? applyHandoff(acc, detail) : acc), all))
      } catch {
        if (!stopped) setLock('locked') // the session ended; polling stops with the lock
      } finally {
        polling = false
      }
    }
    void poll()
    const timer = setInterval(() => void poll(), HANDOFF_POLL_MS)
    return () => {
      stopped = true
      clearInterval(timer)
    }
  }, [pendingHandoffs, lock])

  async function listen(audio: Blob): Promise<string> {
    try {
      return await transcribe(audio)
    } catch (error) {
      if (error instanceof Unauthorized) setLock('locked')
      throw error
    }
  }

  async function cancel(id: string) {
    try {
      const detail = await cancelHandoff(id)
      setTurns((all) => applyHandoff(all, detail))
      setAnnouncement('Handoff cancelled.')
    } catch (error) {
      if (error instanceof Unauthorized) {
        setLock('locked')
        return
      }
      // Usually the agent finished or another change won; the next poll shows which.
      setAnnouncement("Couldn't cancel: the agent may already have finished it.")
    }
  }

  async function rate(id: string, rating: HandoffRating) {
    try {
      const detail = await rateHandoff(id, rating)
      setTurns((all) => applyHandoff(all, detail))
      setAnnouncement(`Rated ${rating}.`)
    } catch (error) {
      if (error instanceof Unauthorized) {
        setLock('locked')
        return
      }
      setAnnouncement("Couldn't save the rating. Try again.")
    }
  }

  async function answer(id: string, text: string): Promise<boolean> {
    try {
      const detail = await answerHandoff(id, text)
      setTurns((all) => applyHandoff(all, detail))
      setAnnouncement('Answer sent.')
      return true
    } catch (error) {
      if (error instanceof Unauthorized) {
        setLock('locked')
        return false
      }
      setAnnouncement("Couldn't send the answer: the agent may have moved on. The next check shows it.")
      return false
    }
  }

  async function decide(id: string, approve: boolean, note: string) {
    try {
      const detail = await decideHandoff(id, approve, note)
      setTurns((all) => applyHandoff(all, detail))
      setAnnouncement(approve ? 'Plan approved.' : 'Plan rejected.')
    } catch (error) {
      if (error instanceof Unauthorized) {
        setLock('locked')
        return
      }
      setAnnouncement("Couldn't decide: the plan may have changed. The next check shows it.")
    }
  }

  // Ref callbacks fire on every render; only a genuinely new node updates state.
  const registerSocket = useCallback((id: string, node: HTMLElement | null) => {
    if (!node) return
    setSockets((current) => (current[id] === node ? current : { ...current, [id]: node }))
  }, [])

  // Keep the newest call in view while it streams, unless the reader scrolled up.
  useEffect(() => {
    const log = logRef.current
    if (log && turns.length > 0 && stickToBottom.current) log.scrollTop = log.scrollHeight
  }, [turns])

  function onLogScroll() {
    const log = logRef.current
    if (log) stickToBottom.current = log.scrollHeight - log.scrollTop - log.clientHeight < 80
  }

  async function unlock(token: string) {
    setUnlocking(true)
    setLoadError(null)
    try {
      await createSession(token)
      setLoaded(false)
      await load()
    } catch (error) {
      if (error instanceof Unauthorized) {
        setLock('rejected')
        return
      }
      if (error instanceof NotConfigured) {
        setLock('unconfigured')
        return
      }
      // These failures say nothing about the key; drop any stale rejection.
      setLock('locked')
      setLoadError(
        error instanceof RateLimited
          ? 'Too many tries. Wait 15 minutes, then try the key again.'
          : UNREACHABLE,
      )
    } finally {
      setUnlocking(false)
    }
  }

  const closeMemory = useCallback(() => setMemoryOpen(false), [])
  const memoryLocked = useCallback(() => {
    setMemoryOpen(false)
    setLock('locked')
  }, [])
  const closeJobs = useCallback(() => setJobsOpen(false), [])
  const jobsLocked = useCallback(() => {
    setJobsOpen(false)
    setLock('locked')
  }, [])
  const closeAgents = useCallback(() => {
    setAgentsOpen(false)
    // Agents added, edited or revoked show up as jacks.
    line.current.fetchTargets().then(setTargets, () => undefined)
  }, [])
  const agentsLocked = useCallback(() => {
    setAgentsOpen(false)
    setLock('locked')
  }, [])
  const closeApplications = useCallback(() => setApplicationsOpen(false), [])
  const applicationsLocked = useCallback(() => {
    setApplicationsOpen(false)
    setLock('locked')
  }, [])

  async function lockBoard() {
    try {
      await endSession()
      setTurns([])
      setTargets([])
      setLoadError(null)
      setLock('locked')
    } catch {
      setLoadError("Couldn't lock the board. Check your connection and try again.")
    }
  }

  async function send(message: string) {
    const turn = newTurn(message)
    const update = (change: (t: Turn) => Turn) =>
      setTurns((all) => all.map((t) => (t.key === turn.key ? change(t) : t)))
    setTurns((all) => [...all, turn])
    stickToBottom.current = true
    setBusy(true)
    setAnnouncement('Finding the right line.')
    try {
      for await (const event of line.current.streamChat(message)) {
        update((t) => applyEvent(t, event))
        if (event.type === 'step_start') {
          setAnnouncement(`Put through to ${event.name}.`)
        } else if (event.type === 'handoff') {
          setAnnouncement(`Handed to ${event.name}.`)
        } else if (event.type === 'done') {
          setAnnouncement('Answer complete.')
        }
      }
    } catch (error) {
      if (error instanceof Unauthorized || error instanceof NotConfigured) {
        setLock(error instanceof NotConfigured ? 'unconfigured' : 'locked')
        return
      }
      const reason =
        error instanceof RateLimited
          ? 'This demo has reached its call limit. Try again later.'
          : 'The line dropped before the answer finished. Check your connection and ask again.'
      update((t) => ({
        ...t,
        status: 'done',
        steps: [
          ...t.steps,
          {
            id: crypto.randomUUID(),
            target: t.route?.target ?? 'orin',
            servedBy: null,
            text: '',
            imageUrl: null,
            fallbacks: [],
            error: reason,
            handoff: null,
          },
        ],
      }))
      setAnnouncement('The line dropped.')
    } finally {
      setBusy(false)
      line.current.fetchTargets().then(setTargets, () => undefined)
    }
  }

  const lastTurn = turns.at(-1)
  const patched = lastTurn ? patchedTarget(lastTurn) : null
  const liveTarget = lastTurn && lastTurn.status !== 'done' ? patched : null
  const socket = patched ? (sockets[patched] ?? null) : null
  const patchKey = lastTurn ? `${lastTurn.key}:${patched}` : ''

  // Any lock closes the memory, applications and agents panels, so they don't reopen by themselves
  // after the next unlock.
  if (lock !== 'open' && memoryOpen) setMemoryOpen(false)
  if (lock !== 'open' && applicationsOpen) setApplicationsOpen(false)
  if (lock !== 'open' && agentsOpen) setAgentsOpen(false)

  if (unreachable) {
    return (
      <main className="board board-locked">
        <Offline online={navigator.onLine} busy={retrying} onRetry={() => void retry()} />
      </main>
    )
  }

  if (lock !== 'open') {
    return (
      <main className="board board-locked">
        <OperatorKey
          configured={lock !== 'unconfigured'}
          failed={lock === 'rejected'}
          busy={unlocking}
          error={loadError}
          onSubmit={(token) => void unlock(token)}
        />
      </main>
    )
  }

  return (
    <div className="board" ref={boardRef}>
      <JackField
        targets={targets}
        liveTarget={liveTarget}
        registerSocket={registerSocket}
        onLock={sessionRequired ? () => void lockBoard() : undefined}
        lockDisabled={busy}
        onMemory={replay ? undefined : () => setMemoryOpen(true)}
        memoryRef={memoryButtonRef}
        memoryHeld={held}
        onJobs={replay ? undefined : () => setJobsOpen(true)}
        onApplications={replay ? undefined : () => setApplicationsOpen(true)}
        applicationsRef={applicationsButtonRef}
        onAgents={replay ? undefined : () => setAgentsOpen(true)}
        agentsRef={agentsButtonRef}
      />

      <main className="exchange">
        <h1 className="visually-hidden">Orin</h1>
        <div className="call-log" ref={logRef} onScroll={onLogScroll}>
          {import.meta.env.DEV && replay && (
            <p className="replay-flag" role="note">
              Synthetic replay · made-up data, no server
            </p>
          )}
          {!loaded && <p className="log-quiet">Warming up the board…</p>}
          {loadError && (
            <p className="line-error" role="alert">
              {loadError}
            </p>
          )}
          {loaded && !loadError && turns.length === 0 && (
            <div className="log-quiet">
              <p className="log-quiet-title">The board is quiet.</p>
              <p>Ask anything. Orin puts it through to the line that fits best and shows you why.</p>
              <ul className="examples">
                {(replay ? [replay.prompt] : EXAMPLES).map((example) => (
                  <li key={example}>
                    <button type="button" disabled={busy} onClick={() => void send(example)}>
                      {example}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {turns.map((turn, index) => (
            <CallSlip
              key={turn.key}
              turn={turn}
              names={names}
              registerPlug={index === turns.length - 1 ? setPlug : undefined}
              onCancelHandoff={replay ? undefined : (id) => void cancel(id)}
              onDecideHandoff={
                replay ? undefined : (id, approve, note) => decide(id, approve, note)
              }
              onAnswerHandoff={replay ? undefined : answer}
              onRateHandoff={replay ? undefined : (id, rating) => rate(id, rating)}
            />
          ))}
        </div>
        <Composer
          busy={busy}
          onSend={(message) => void send(message)}
          onTranscribe={replay ? undefined : listen}
        />
      </main>

      {memoryOpen && (
        <MemoryPanel
          onClose={closeMemory}
          onLocked={memoryLocked}
          returnFocus={memoryButtonRef}
          onHeldCount={setHeld}
        />
      )}
      {jobsOpen && <JobsPanel onClose={closeJobs} onLocked={jobsLocked} />}
      {applicationsOpen && (
        <ApplicationsPanel
          onClose={closeApplications}
          onLocked={applicationsLocked}
          returnFocus={applicationsButtonRef}
        />
      )}
      {agentsOpen && (
        <AgentsPanel onClose={closeAgents} onLocked={agentsLocked} returnFocus={agentsButtonRef} />
      )}
      <Cord boardRef={boardRef} logRef={logRef} socket={socket} plug={plug} patchKey={patchKey} />
      <output className="visually-hidden" aria-live="polite">
        {announcement}
      </output>
    </div>
  )
}

export default App
