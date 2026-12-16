import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { Turn } from '../types'
import { CallSlip } from './CallSlip'
import { exchangeMarkdown } from '../copy'

const REPLY = '## Plan\n\n- step one\n- `code`\n\n```ts\nconst x = 1\n```\n\n[link](https://example.com)'

function doneTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    key: 'turn',
    number: 1,
    prompt: 'synthetic **prompt**',
    route: { target: 'muse-spark', reason: 'fits', alternatives: [], steps: [], routed_by: 'router' },
    status: 'done',
    steps: [
      {
        id: 'step',
        target: 'muse-spark',
        servedBy: null,
        text: REPLY,
        imageUrl: null,
        fallbacks: [],
        error: null,
        handoff: null,
      },
    ],
    ...overrides,
  }
}

function stubClipboard(writeText: (text: string) => Promise<void>) {
  const spy = vi.fn(writeText)
  vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText: spy } })
  return spy
}

it('copies the call as its raw text', async () => {
  const writeText = stubClipboard(async () => {})
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: 'Copy call as Markdown' }))

  expect(writeText).toHaveBeenCalledWith('synthetic **prompt**')
  expect(screen.getByText('Copied')).toBeInTheDocument()
})

it('copies the reply as the Markdown the model wrote, not the rendered page', async () => {
  const writeText = stubClipboard(async () => {})
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: 'Copy reply as Markdown' }))

  expect(writeText).toHaveBeenCalledWith(REPLY)
})

it('copies the call and reply together under headings', async () => {
  const writeText = stubClipboard(async () => {})
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: 'Copy call and reply as Markdown' }))

  expect(writeText).toHaveBeenCalledWith(
    `## Call\n\nsynthetic **prompt**\n\n## Reply\n\n${REPLY}\n`,
  )
})

it('uses the handed-off result as the reply once it arrives', async () => {
  const writeText = stubClipboard(async () => {})
  const turn = doneTurn()
  turn.steps[0] = {
    ...turn.steps[0],
    text: '',
    handoff: { id: 'h1', agentId: 'codex', name: 'Codex', status: 'done', result: 'Fixed `x`.' },
  }
  render(<CallSlip turn={turn} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: "Copy Codex's result as Markdown" }))
  expect(writeText).toHaveBeenLastCalledWith('Fixed `x`.')

  await userEvent.click(screen.getByRole('button', { name: 'Copy call and reply as Markdown' }))
  expect(writeText).toHaveBeenLastCalledWith(exchangeMarkdown('synthetic **prompt**', 'Fixed `x`.'))
})

it('offers no reply copy while the reply is still arriving', () => {
  render(<CallSlip turn={doneTurn({ status: 'answering' })} names={new Map()} />)

  expect(screen.queryByRole('button', { name: 'Copy reply as Markdown' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Copy call and reply as Markdown' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Copy call as Markdown' })).toBeInTheDocument()
})

it('says so when the browser refuses the clipboard', async () => {
  stubClipboard(async () => {
    throw new Error('denied')
  })
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: 'Copy reply as Markdown' }))

  expect(screen.getByText(/Couldn't copy/)).toBeInTheDocument()
})

it('says so when there is no clipboard at all', async () => {
  vi.stubGlobal('navigator', { ...navigator, clipboard: undefined })
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  await userEvent.click(screen.getByRole('button', { name: 'Copy call as Markdown' }))

  expect(screen.getByText(/Couldn't copy/)).toBeInTheDocument()
})

it('can be used from the keyboard', async () => {
  const writeText = stubClipboard(async () => {})
  render(<CallSlip turn={doneTurn()} names={new Map()} />)

  screen.getByRole('button', { name: 'Copy call as Markdown' }).focus()
  await userEvent.keyboard('{Enter}')

  expect(writeText).toHaveBeenCalledWith('synthetic **prompt**')
})
