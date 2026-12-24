import { expect, it } from 'vitest'
import { applyEvent, applyHandoff, newTurn, turnFromHistory, unfinishedHandoffIds } from './board'
import type { StoredConversation, Turn } from './types'

function handedOff(): Turn {
  const routed = applyEvent(newTurn('fix the failing test'), {
    type: 'route',
    target: 'agent:codex',
    reason: 'needs the repo',
    alternatives: [],
    steps: [{ target: 'agent:codex', instruction: 'Fix the failing test' }],
    routed_by: 'router',
  })
  return applyEvent(routed, {
    type: 'handoff',
    index: 0,
    handoff_id: 'h1',
    agent_id: 'codex',
    name: 'Codex',
    status: 'open',
  })
}

it('a handoff event puts the agent on the step', () => {
  const [step] = handedOff().steps

  expect(step.servedBy).toBe('Codex')
  expect(step.handoff).toEqual({
    id: 'h1',
    agentId: 'codex',
    name: 'Codex',
    status: 'open',
    result: null,
  })
  expect(unfinishedHandoffIds([handedOff()])).toEqual(['h1'])
})

it('a stored handoff comes back from history, waiting for its live status', () => {
  const stored: StoredConversation = {
    id: 'c1',
    number: 4,
    prompt: 'fix the failing test',
    response: 'Handed to Codex. It picks this up the next time it checks Orin.',
    route: {
      target: 'agent:codex',
      reason: 'needs the repo',
      alternatives: [],
      steps: [{ target: 'agent:codex', instruction: 'Fix the failing test' }],
      routed_by: 'router',
    },
    steps: [
      {
        target: 'agent:codex',
        served_by: 'Codex',
        output: 'Handed to Codex. It picks this up the next time it checks Orin.',
        image_url: null,
        fallbacks: [],
        error: null,
        handoff_id: 'h1',
      },
    ],
    created_at: '2026-12-15T12:00:00+00:00',
  }

  const [step] = turnFromHistory(stored).steps

  expect(step.text).toBe('')
  expect(step.handoff).toMatchObject({ id: 'h1', agentId: 'codex', name: 'Codex' })
})

it('polling updates a handoff and leaves unchanged turns alone', () => {
  const turns = [handedOff()]

  const same = applyHandoff(turns, { id: 'h1', agent_id: 'codex', status: 'open', result: null })
  const done = applyHandoff(turns, {
    id: 'h1',
    agent_id: 'claude',
    status: 'done',
    result: 'Fixed it',
  })

  expect(same).toBe(turns)
  expect(done[0].steps[0].target).toBe('agent:claude')
  expect(done[0].steps[0].servedBy).toBe('claude')
  expect(done[0].steps[0].handoff?.name).toBe('claude')
  expect(applyHandoff(turns, { id: 'h1', agent_id: 'codex', status: 'picked_up', result: null })[0]
    .steps[0].handoff?.name).toBe('Codex')
  expect(done[0].steps[0].handoff).toMatchObject({ status: 'done', result: 'Fixed it' })
  expect(unfinishedHandoffIds(done)).toEqual([])
})

it('folds a plan and breaches into the handoff, and counts a held one as unfinished', () => {
  const approval = {
    state: 'pending' as const,
    summary: 'Plan',
    files: ['src/a.ts'],
    commands: [],
    breaches: [],
  }
  const turns = [handedOff()]

  const held = applyHandoff(turns, {
    id: 'h1',
    agent_id: 'codex',
    status: 'awaiting_approval',
    result: null,
    approval,
  })
  const same = applyHandoff(held, {
    id: 'h1',
    agent_id: 'codex',
    status: 'awaiting_approval',
    result: null,
    approval: { ...approval },
  })
  const done = applyHandoff(held, {
    id: 'h1',
    agent_id: 'codex',
    status: 'done',
    result: 'Done',
    approval: { ...approval, state: 'approved' },
    outcome: { breaches: ['changed .env, outside the role\'s allowed paths'] },
  })

  expect(held[0].steps[0].handoff?.approval).toEqual(approval)
  expect(unfinishedHandoffIds(held)).toEqual(['h1'])
  expect(same).toBe(held)
  expect(done[0].steps[0].handoff?.breaches).toEqual(["changed .env, outside the role's allowed paths"])
})

it("folds an outside agent's question into the handoff and keeps polling it", () => {
  const remote = {
    task_id: 't1',
    state: 'input_required',
    question: 'Which floor?',
    push: false,
    updated_at: null,
  }
  const turns = [handedOff()]

  const held = applyHandoff(turns, {
    id: 'h1',
    agent_id: 'codex',
    status: 'awaiting_input',
    result: null,
    remote,
  })
  const same = applyHandoff(held, {
    id: 'h1',
    agent_id: 'codex',
    status: 'awaiting_input',
    result: null,
    remote: { ...remote },
  })

  expect(held[0].steps[0].handoff?.remote?.question).toBe('Which floor?')
  expect(same).toBe(held)
  expect(unfinishedHandoffIds(held)).toEqual(['h1'])
})

it("folds the owner's rating into a finished handoff", () => {
  const turns = [handedOff()]
  const done = { id: 'h1', agent_id: 'codex', status: 'done' as const, result: 'Fixed' }

  const unrated = applyHandoff(turns, done)
  const rated = applyHandoff(unrated, { ...done, rating: 'good' })

  expect(unrated[0].steps[0].handoff?.rating).toBeNull()
  expect(rated[0].steps[0].handoff?.rating).toBe('good')
  expect(applyHandoff(rated, { ...done, rating: 'good' })).toBe(rated)
})
