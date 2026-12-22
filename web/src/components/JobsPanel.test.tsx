import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { Job } from '../types'
import { JobsPanel } from './JobsPanel'

const JOB: Job = {
  id: 'j1',
  name: 'Morning summary',
  schedule: '0 9 * * 1-5',
  kind: 'prompt',
  prompt: 'Summarize my open pull requests',
  timezone: 'Africa/Lagos',
  agent_id: null,
  telegram: true,
  paused: false,
  created_at: '2026-12-16T01:00:00+00:00',
  last_run: null,
}

type Reply = { status: number; body?: unknown }

function stub(handler: (method: string, path: string, body: unknown) => Reply | undefined) {
  const server = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET'
    const body = init.body ? JSON.parse(String(init.body)) : undefined
    const reply = handler(method, url, body) ?? { status: 404 }
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
    })
  })
  vi.stubGlobal('fetch', server)
  return server
}

function open() {
  const onClose = vi.fn()
  const onLocked = vi.fn()
  render(<JobsPanel onClose={onClose} onLocked={onLocked} />)
  return { onClose, onLocked }
}

it('lists jobs with their schedule and last run', async () => {
  const run = { ...JOB, last_run: { slot: 's', ran_at: '2026-12-16T08:00:00+00:00', ok: true, summary: 'Two PRs need you', conversation_id: 'c', handoff_id: null, sent_to_telegram: true } }
  stub((method, path) => (method === 'GET' && path === '/api/jobs' ? { status: 200, body: [run] } : undefined))
  open()

  expect(await screen.findByText('Morning summary')).toBeInTheDocument()
  expect(screen.getByText('0 9 * * 1-5')).toBeInTheDocument()
  expect(screen.getByText(/Two PRs need you/)).toBeInTheDocument()
  expect(screen.getByText(/sent to Telegram/)).toBeInTheDocument()
})

it('adds a job in this device time zone', async () => {
  const server = stub((method, path, body) => {
    if (method === 'GET' && path === '/api/jobs') return { status: 200, body: [] }
    if (method === 'POST' && path === '/api/jobs') return { status: 201, body: { ...JOB, ...(body as object) } }
  })
  open()

  await userEvent.type(await screen.findByLabelText('Name'), 'Morning summary')
  await userEvent.type(screen.getByLabelText('Prompt'), 'Summarize my open pull requests')
  await userEvent.click(screen.getByRole('button', { name: 'Add job' }))

  expect(await screen.findByText('Morning summary')).toBeInTheDocument()
  const [, init] = server.mock.calls.find(([, i]) => i?.method === 'POST') ?? []
  const sent = JSON.parse(String(init?.body))
  expect(sent).toMatchObject({ name: 'Morning summary', schedule: '0 9 * * 1-5', telegram: false })
  expect(sent.timezone).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone)
})

it('adds a job search, which needs no prompt', async () => {
  const server = stub((method, path, body) => {
    if (method === 'GET' && path === '/api/jobs') return { status: 200, body: [] }
    if (method === 'POST' && path === '/api/jobs')
      return { status: 201, body: { ...JOB, ...(body as object), prompt: '' } }
  })
  open()

  await userEvent.type(await screen.findByLabelText('Name'), 'Job search')
  await userEvent.click(screen.getByRole('radio', { name: 'Searches for jobs' }))
  expect(screen.queryByLabelText('Prompt')).not.toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Add job' }))

  expect(await screen.findByText(/Searches your job boards/)).toBeInTheDocument()
  const [, init] = server.mock.calls.find(([, i]) => i?.method === 'POST') ?? []
  const sent = JSON.parse(String(init?.body))
  expect(sent).toMatchObject({ name: 'Job search', kind: 'job_search' })
  expect(sent).not.toHaveProperty('prompt')
})

it("shows the server's reason for a bad schedule", async () => {
  stub((method, path) => {
    if (method === 'GET' && path === '/api/jobs') return { status: 200, body: [] }
    if (method === 'POST') return { status: 422, body: { detail: 'bad hour field: 25' } }
  })
  open()

  await userEvent.type(await screen.findByLabelText('Name'), 'x')
  await userEvent.clear(screen.getByLabelText('Schedule'))
  await userEvent.type(screen.getByLabelText('Schedule'), '0 25 * * *')
  await userEvent.type(screen.getByLabelText('Prompt'), 'x')
  await userEvent.click(screen.getByRole('button', { name: 'Add job' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('bad hour field: 25')
})

it('pauses, runs and deletes a job', async () => {
  stub((method, path, body) => {
    if (method === 'GET' && path === '/api/jobs') return { status: 200, body: [JOB] }
    if (method === 'PATCH') return { status: 200, body: { ...JOB, ...(body as object) } }
    if (method === 'POST' && path === '/api/jobs/j1/run')
      return { status: 200, body: { slot: 's', ran_at: '2026-12-16T08:00:00+00:00', ok: true, summary: 'Done now', conversation_id: null, handoff_id: null, sent_to_telegram: false } }
    if (method === 'DELETE') return { status: 204 }
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Pause' }))
  expect(await screen.findByText(/paused/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText(/Done now/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
  expect(await screen.findByText('No jobs yet.')).toBeInTheDocument()
})

it("disables a job's buttons while its request runs", async () => {
  let finish: (reply: Response) => void = () => {}
  const server = vi.fn((url: string, init: RequestInit = {}) => {
    if ((init.method ?? 'GET') === 'GET' && url === '/api/jobs')
      return Promise.resolve(new Response(JSON.stringify([JOB]), { status: 200 }))
    return new Promise<Response>((resolve) => {
      finish = resolve
    })
  })
  vi.stubGlobal('fetch', server)
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Run now' }))
  for (const name of ['Run now', 'Pause', 'Delete']) {
    expect(screen.getByRole('button', { name })).toBeDisabled()
  }
  await userEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(server.mock.calls.filter(([, i]) => i?.method === 'POST')).toHaveLength(1)

  const run = { slot: 's', ran_at: '2026-12-16T08:00:00+00:00', ok: true, summary: 'Done now', conversation_id: null, handoff_id: null, sent_to_telegram: false }
  finish(new Response(JSON.stringify(run), { status: 200 }))
  expect(await screen.findByText(/Done now/)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Run now' })).toBeEnabled()
})

it('hands a lost session back to the board', async () => {
  stub(() => ({ status: 401 }))
  const { onLocked } = open()

  await waitFor(() => expect(onLocked).toHaveBeenCalled())
})

it('explains an instance with no jobs', async () => {
  stub(() => ({ status: 404 }))
  open()

  expect(await screen.findByText(/no scheduled jobs/)).toBeInTheDocument()
})
