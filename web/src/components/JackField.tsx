import { BookOpen, Bot, Briefcase, CalendarClock, Lock } from 'lucide-react'
import { type Ref, useEffect, useRef } from 'react'
import type { Target } from '../types'

type Props = {
  targets: Target[]
  liveTarget: string | null
  registerSocket: (id: string, node: HTMLElement | null) => void
  /** Ends the owner session. Absent when the instance has no lock. */
  onLock?: () => void
  lockDisabled?: boolean
  /** Opens the memory editor. Absent where there is no owner memory to show. */
  onMemory?: () => void
  memoryRef?: Ref<HTMLButtonElement>
  /** Notes and conversations from outside agents waiting for the owner's review. */
  memoryHeld?: number
  /** Opens the scheduled jobs. Absent where there are none to show. */
  onJobs?: () => void
  /** Opens the job search's CV and applications. Absent where there are none to show. */
  onApplications?: () => void
  applicationsRef?: Ref<HTMLButtonElement>
  /** Opens the agents: the owner's own and the outside ones. Absent where there are none. */
  onAgents?: () => void
  agentsRef?: Ref<HTMLButtonElement>
}

export function JackField({
  targets,
  liveTarget,
  registerSocket,
  onLock,
  lockDisabled,
  onMemory,
  memoryRef,
  memoryHeld = 0,
  onJobs,
  onApplications,
  applicationsRef,
  onAgents,
  agentsRef,
}: Props) {
  const fieldRef = useRef<HTMLElement>(null)

  // On the phone strip, keep the jack that's answering in view.
  useEffect(() => {
    if (!liveTarget) return
    const jack = fieldRef.current?.querySelector(`[data-jack="${liveTarget}"]`)
    jack?.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'smooth' })
  }, [liveTarget])

  return (
    <nav ref={fieldRef} className="jack-field" aria-label="Lines Orin can put you through to">
      <div className="nameplate">
        <span className="nameplate-word">Orin</span>
        <span className="nameplate-sub">one ask · the right line</span>
      </div>
      <ul className="jacks">
        {targets.map((target) => {
          const live = target.id === liveTarget
          return (
            <li
              key={target.id}
              className="jack"
              data-jack={target.id}
              data-available={target.available}
              data-live={live || undefined}
            >
              <span className="lamp" aria-hidden="true" />
              <span className="jack-plate">
                <span className="jack-name">{target.name}</span>
                <span className="jack-meta">
                  {target.output === 'agent'
                    ? target.cost === 'outside'
                      ? 'Agent · outside'
                      : 'Agent · your subscription'
                    : target.cost === 'free'
                      ? 'Free · open weights'
                      : 'Paid'}
                  <span className="visually-hidden">
                    {target.available ? ', available' : `, unavailable: ${target.reason}`}
                    {live ? ', answering now' : ''}
                  </span>
                </span>
                {!target.available && (
                  <span className="jack-reason" aria-hidden="true">
                    {target.reason}
                  </span>
                )}
              </span>
              <span
                className="socket"
                aria-hidden="true"
                ref={(node) => registerSocket(target.id, node)}
              />
            </li>
          )
        })}
      </ul>
      {onMemory && (
        <button
          type="button"
          ref={memoryRef}
          className="lock-board memory-button"
          aria-label={memoryHeld > 0 ? `Memory, ${memoryHeld} held for review` : 'Memory'}
          onClick={onMemory}
        >
          <BookOpen aria-hidden="true" size={15} />
          <span className="lock-board-label">Memory</span>
          {memoryHeld > 0 && (
            <span className="button-count" aria-hidden="true">
              {memoryHeld}
            </span>
          )}
        </button>
      )}
      {onJobs && (
        <button type="button" className="lock-board memory-button" aria-label="Jobs" onClick={onJobs}>
          <CalendarClock aria-hidden="true" size={15} />
          <span className="lock-board-label">Jobs</span>
        </button>
      )}
      {onApplications && (
        <button
          type="button"
          ref={applicationsRef}
          className="lock-board memory-button"
          aria-label="Applications"
          onClick={onApplications}
        >
          <Briefcase aria-hidden="true" size={15} />
          <span className="lock-board-label">Applications</span>
        </button>
      )}
      {onAgents && (
        <button
          type="button"
          ref={agentsRef}
          className="lock-board memory-button"
          aria-label="Agents"
          onClick={onAgents}
        >
          <Bot aria-hidden="true" size={15} />
          <span className="lock-board-label">Agents</span>
        </button>
      )}
      {onLock && (
        <button
          type="button"
          className="lock-board"
          aria-label="Lock board"
          disabled={lockDisabled}
          onClick={onLock}
        >
          <Lock aria-hidden="true" size={15} />
          <span className="lock-board-label">Lock board</span>
        </button>
      )}
    </nav>
  )
}
