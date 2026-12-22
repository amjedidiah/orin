import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { Application, ApplicationDetail } from '../types'
import { OpeningsSection } from './OpeningsSection'

const DRAFTED: Application = {
  id: 'a1',
  source: 'greenhouse',
  external_id: '101',
  title: 'Senior Backend Engineer',
  company: 'Acme Synthetic',
  location: 'Remote - Africa',
  remote: true,
  url: 'https://boards.example/acme/101',
  posted_at: '2026-12-20T10:00:00-05:00',
  employment_type: '',
  created_at: '2026-12-22T09:00:00+00:00',
  updated_at: '2026-12-22T09:00:00+00:00',
  score: 90,
  reason: 'Payments work matches your CV',
  status: 'drafted',
}
const NEW: Application = {
  ...DRAFTED,
  id: 'a2',
  external_id: '102',
  title: 'Office Manager',
  score: null,
  reason: '',
  status: 'new',
  url: 'javascript:alert(1)',
}
const DETAIL: ApplicationDetail = {
  ...DRAFTED,
  posting: 'Build and run payments.',
  draft: { cv: '# Tailored CV\n\n- Payments at Synthetic Labs', cover_letter: 'Dear Acme team' },
}

type Reply = { status: number; body?: unknown }

function stub(handler: (method: string, path: string, body: unknown) => Reply | undefined) {
  const server = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET'
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined
    const reply = handler(method, url, body) ?? { status: 404 }
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
    })
  })
  vi.stubGlobal('fetch', server)
  return server
}

function open() {
  const onLocked = vi.fn()
  render(<OpeningsSection onLocked={onLocked} />)
  return { onLocked }
}

const listing = (items: Application[]) => (method: string, path: string) =>
  method === 'GET' && path === '/api/applications' ? { status: 200, body: items } : undefined

it('lists openings with their score, reason and status', async () => {
  stub(listing([DRAFTED, NEW]))
  open()

  expect(screen.getByText('Loading openings…')).toBeInTheDocument()
  const [first, second] = await screen.findAllByRole('listitem')
  expect(first).toHaveTextContent('Senior Backend Engineer at Acme Synthetic · score 90 · draft ready')
  expect(within(first).getByText('Payments work matches your CV')).toBeInTheDocument()
  expect(second).toHaveTextContent('Office Manager at Acme Synthetic · not scored yet · new')
})

it('says how to start when there are no openings yet', async () => {
  stub(listing([]))
  open()

  expect(await screen.findByText(/No openings yet\. Add a job search in Jobs/)).toBeInTheDocument()
})

it('opens a draft to copy, edit and save', async () => {
  const server = stub((method, path, body) => {
    if (method === 'GET' && path === '/api/applications/a1') return { status: 200, body: DETAIL }
    if (method === 'PUT' && path === '/api/applications/a1/draft')
      return { status: 200, body: { ...DETAIL, draft: body } }
    return listing([DRAFTED])(method, path)
  })
  open()

  const toggle = await screen.findByRole('button', { name: 'Open' })
  await userEvent.click(toggle)
  expect(await screen.findByText('Dear Acme team')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Close' })).toHaveAttribute('aria-expanded', 'true')
  expect(screen.getByRole('link', { name: /Read the posting/ })).toHaveAttribute(
    'href',
    'https://boards.example/acme/101',
  )
  expect(screen.getByRole('button', { name: 'Copy cover letter' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Copy tailored CV as Markdown' })).toBeInTheDocument()

  await userEvent.click(screen.getByRole('button', { name: 'Edit' }))
  const letter = screen.getByLabelText('Cover letter')
  await userEvent.clear(letter)
  await userEvent.type(letter, 'Hello Acme')
  await userEvent.click(screen.getByRole('button', { name: 'Save edits' }))

  expect(await screen.findByText('Hello Acme')).toBeInTheDocument()
  const put = server.mock.calls.find(([, init]) => init?.method === 'PUT')
  expect(JSON.parse(String(put?.[1]?.body))).toEqual({
    cv: DETAIL.draft?.cv,
    cover_letter: 'Hello Acme',
  })
})

it('never links a posting address that is not a web address', async () => {
  stub((method, path) => {
    if (method === 'GET' && path === '/api/applications/a2')
      return { status: 200, body: { ...NEW, posting: '', draft: null } }
    return listing([NEW])(method, path)
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Open' }))

  expect(await screen.findByText(/No draft yet/)).toBeInTheDocument()
  expect(screen.queryByRole('link')).not.toBeInTheDocument()
})

it('marks as applied, dismisses and deletes, one request at a time', async () => {
  let finish: (reply: Response) => void = () => {}
  const server = vi.fn((url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET'
    if (method === 'GET' && url === '/api/applications')
      return Promise.resolve(new Response(JSON.stringify([DRAFTED]), { status: 200 }))
    if (method === 'GET') return Promise.resolve(new Response(JSON.stringify(DETAIL), { status: 200 }))
    return new Promise<Response>((resolve) => {
      finish = resolve
    })
  })
  vi.stubGlobal('fetch', server)
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Open' }))
  await userEvent.click(await screen.findByRole('button', { name: 'Mark as applied' }))
  for (const name of ['Mark as applied', 'Dismiss', 'Delete', 'Edit']) {
    expect(screen.getByRole('button', { name })).toBeDisabled()
  }
  finish(new Response(JSON.stringify({ ...DRAFTED, status: 'applied' }), { status: 200 }))
  expect(await screen.findByText(/score 90 · applied/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Mark as applied' })).not.toBeInTheDocument()

  await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
  finish(new Response(null, { status: 204 }))
  expect(await screen.findByText(/No openings yet/)).toBeInTheDocument()
  expect(server.mock.calls.filter(([, i]) => i?.method === 'PATCH')).toHaveLength(1)
})

it('drops an application that is already gone, and says so', async () => {
  stub(listing([DRAFTED]))
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Open' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('That application is already gone.')
  expect(screen.queryByRole('listitem')).not.toBeInTheDocument()
})

it('offers a retry after an error, and hands a lost session back', async () => {
  let calls = 0
  stub(() => (calls++ === 0 ? { status: 500 } : { status: 401 }))
  const { onLocked } = open()

  await userEvent.click(await screen.findByRole('button', { name: 'Try again' }))

  await waitFor(() => expect(onLocked).toHaveBeenCalled())
})

it('explains an instance with no job search', async () => {
  stub(() => ({ status: 404 }))
  open()

  expect(await screen.findByText(/no job search/)).toBeInTheDocument()
})
