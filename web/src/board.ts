import type { ChatEvent, HandoffDetail, HandoffStatus, StepView, StoredConversation, Turn } from './types'

export const AGENT_PREFIX = 'agent:'
export const ROLE_PREFIX = 'role:'
/** Orin's own tools: it runs them itself and answers at once. */
export const TOOL_NAMES: Record<string, string> = {
  'tool:reminders': 'Reminders',
  'tool:calendar': 'Google Calendar',
  'tool:job_search': 'Job search',
}
export const UNFINISHED: HandoffStatus[] = [
  'open',
  'picked_up',
  'waiting',
  'awaiting_approval',
  'awaiting_input',
]

function emptyStep(target: string): StepView {
  return {
    id: crypto.randomUUID(),
    target,
    servedBy: null,
    text: '',
    imageUrl: null,
    fallbacks: [],
    error: null,
    handoff: null,
  }
}

function updateStep(turn: Turn, index: number, change: (step: StepView) => StepView): Turn {
  return {
    ...turn,
    steps: turn.steps.map((step, i) => (i === index ? change(step) : step)),
  }
}

/** Apply one streamed event to the turn it belongs to. */
export function applyEvent(turn: Turn, event: ChatEvent): Turn {
  switch (event.type) {
    case 'route': {
      const { type: _type, ...route } = event
      return {
        ...turn,
        route,
        steps: route.steps.map((step) => emptyStep(step.target)),
        status: 'answering',
      }
    }
    case 'step_start':
      return updateStep(turn, event.index, (step) => ({
        ...step,
        target: event.target,
        servedBy: event.served_by,
      }))
    case 'token':
      return updateStep(turn, event.index, (step) => ({ ...step, text: step.text + event.text }))
    case 'image':
      return updateStep(turn, event.index, (step) => ({ ...step, imageUrl: event.url }))
    case 'fallback':
      return updateStep(turn, event.index, (step) => ({
        ...step,
        fallbacks: [...step.fallbacks, { from: event.from, to: event.to, reason: event.reason }],
      }))
    case 'step_error':
      return updateStep(turn, event.index, (step) => ({ ...step, error: event.reason }))
    case 'handoff':
      return updateStep(turn, event.index, (step) => ({
        ...step,
        target: `${AGENT_PREFIX}${event.agent_id}`,
        servedBy: event.name,
        handoff: {
          id: event.handoff_id,
          agentId: event.agent_id,
          name: event.name,
          status: event.status,
          result: null,
        },
      }))
    case 'done':
      return { ...turn, number: event.number, status: 'done' }
  }
}

export function turnFromHistory(conversation: StoredConversation): Turn {
  return {
    key: conversation.id,
    number: conversation.number,
    prompt: conversation.prompt,
    route: conversation.route,
    steps: conversation.steps.map((step, index) => ({
      id: `${conversation.id}-${index}`,
      target: step.target,
      servedBy: step.served_by,
      text: step.output,
      imageUrl: step.image_url,
      fallbacks: step.fallbacks ?? [],
      error: step.error,
      // The stored text only said "handed to"; the live status comes from polling.
      ...(step.handoff_id
        ? {
            text: '',
            handoff: {
              id: step.handoff_id,
              agentId: step.target.slice(AGENT_PREFIX.length),
              name: step.served_by ?? step.target.slice(AGENT_PREFIX.length),
              status: 'open' as const,
              result: null,
            },
          }
        : { handoff: null }),
    })),
    status: 'done',
  }
}

/** Finished work the owner can rate: an agent ended it, or Orin took it back from one. */
export const RATEABLE: HandoffStatus[] = ['done', 'failed', 'timed_out', 'over_budget']

/** Handoffs still waiting for an agent's answer, oldest turn first. */
export function unfinishedHandoffIds(turns: Turn[]): string[] {
  return turns.flatMap((turn) =>
    turn.steps.flatMap((step) =>
      step.handoff && UNFINISHED.includes(step.handoff.status) ? [step.handoff.id] : [],
    ),
  )
}

/** Fold a handoff's latest state into the turns; unchanged turns keep their identity. */
export function applyHandoff(turns: Turn[], detail: HandoffDetail): Turn[] {
  let changed = false
  const next = turns.map((turn) => {
    const index = turn.steps.findIndex((step) => step.handoff?.id === detail.id)
    const handoff = turn.steps[index]?.handoff
    if (!handoff) return turn
    const approval = detail.approval ?? null
    const breaches = detail.outcome?.breaches ?? []
    const remote = detail.remote ?? null
    const rating = detail.rating ?? null
    if (
      (handoff.rating ?? null) === rating &&
      JSON.stringify(handoff.remote ?? null) === JSON.stringify(remote) &&
      handoff.status === detail.status &&
      handoff.result === detail.result &&
      handoff.agentId === detail.agent_id &&
      JSON.stringify(handoff.approval ?? null) === JSON.stringify(approval) &&
      (handoff.breaches ?? []).join('\n') === breaches.join('\n')
    ) {
      return turn
    }
    changed = true
    // A move to another agent leaves the old name stale; the id stands in until the board
    // looks the new agent up among its targets.
    const moved = handoff.agentId !== detail.agent_id
    return updateStep(turn, index, (step) => ({
      ...step,
      target: `${AGENT_PREFIX}${detail.agent_id}`,
      servedBy: moved ? detail.agent_id : step.servedBy,
      handoff: {
        ...handoff,
        agentId: detail.agent_id,
        name: moved ? detail.agent_id : handoff.name,
        status: detail.status,
        result: detail.result,
        approval,
        breaches,
        remote,
        rating,
      },
    }))
  })
  return changed ? next : turns
}

export function newTurn(prompt: string): Turn {
  return { key: crypto.randomUUID(), number: null, prompt, route: null, steps: [], status: 'routing' }
}

/** The step currently (or last) on the line: the latest step a model has picked up. */
export function activeStepIndex(turn: Turn): number {
  const started = turn.steps.findLastIndex((step) => step.servedBy !== null)
  return Math.max(started, 0)
}

/** The jack a turn is patched into right now. */
export function patchedTarget(turn: Turn): string | null {
  return turn.steps[activeStepIndex(turn)]?.target ?? turn.route?.target ?? null
}
