import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import type { Target } from '../types'
import { JackField } from './JackField'

const AGENT: Target = {
  id: 'agent:atlas-9f00',
  name: 'Atlas',
  output: 'agent',
  cost: 'outside',
  strengths: ['papers'],
  available: true,
  reason: null,
}

it('labels outside agents and counts what waits for review on the Memory button', () => {
  render(
    <JackField
      targets={[AGENT, { ...AGENT, id: 'agent:codex', name: 'Codex', cost: 'subscription' }]}
      liveTarget={null}
      registerSocket={vi.fn()}
      onMemory={vi.fn()}
      memoryHeld={3}
      onAgents={vi.fn()}
    />,
  )

  expect(screen.getByText('Agent · outside')).toBeInTheDocument()
  expect(screen.getByText('Agent · your subscription')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Memory, 3 held for review' })).toHaveTextContent('3')
  expect(screen.getByRole('button', { name: 'Agents' })).toBeInTheDocument()
})
