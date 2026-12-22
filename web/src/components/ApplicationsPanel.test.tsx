import { createRef } from 'react'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { CV, CVVersion } from '../types'
import { ApplicationsPanel } from './ApplicationsPanel'

const NONE: CV = { accepted: null, proposal: null, sources: { google_docs: false, gmail: false } }
const PROPOSAL: CVVersion = {
  id: 'p1',
  markdown: '## Experience\n\n- Engineer at Synthetic Labs [^1]\n\n[^1]: Mail "My CV"',
  source: 'gmail',
  detail: '2 sent messages and 1 attachment',
  created_at: '2026-12-22T09:00:00+00:00',
  note: 'Left out 1 line that read as health.',
}
const ACCEPTED: CVVersion = {
  id: 'v1',
  markdown: '# Synthetic Person\n\n- Staff engineer',
  source: 'edit',
  detail: 'your edit',
  created_at: '2026-12-21T09:00:00+00:00',
  note: '',
}

type Reply = { status: number; body?: unknown }

function stub(handler: (method: string, path: string, body: unknown) => Reply | undefined) {
  const server = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET'
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : init.body
    // The openings list has its own tests; here it is empty unless a test answers for it.
    const fallback = method === 'GET' && url === '/api/applications' ? { status: 200, body: [] } : { status: 404 }
    const reply = handler(method, url, body) ?? fallback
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
  render(<ApplicationsPanel onClose={onClose} onLocked={onLocked} />)
  return { onClose, onLocked }
}

it('starts empty, with finding or building disabled until a Google source is connected', async () => {
  stub((method, path) => (method === 'GET' && path === '/api/cv' ? { status: 200, body: NONE } : undefined))
  open()

  expect(screen.getByText('Loading your CV…')).toBeInTheDocument()
  expect(await screen.findByText(/No CV yet/)).toBeInTheDocument()
  const build = screen.getByRole('button', { name: 'Find or build' })
  expect(build).toBeDisabled()
  expect(build).toHaveAccessibleDescription('Connect Google Docs or Gmail to let Orin find or build a CV.')
  expect(screen.getByLabelText('Upload a PDF, Word or text file')).toBeEnabled()
})

it('saves a pasted CV as accepted, with a copy button', async () => {
  const server = stub((method, path, body) => {
    if (method === 'GET' && path === '/api/cv') return { status: 200, body: NONE }
    if (method === 'PUT' && path === '/api/cv') {
      const markdown = (body as { markdown: string }).markdown
      return { status: 200, body: { ...NONE, accepted: { ...ACCEPTED, markdown } } }
    }
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Paste your CV' }))
  await userEvent.type(screen.getByLabelText('Your CV, in Markdown'), '# Synthetic Person')
  await userEvent.click(screen.getByRole('button', { name: 'Save CV' }))

  const accepted = await screen.findByRole('region', { name: 'Your accepted CV' })
  expect(within(accepted).getByRole('heading', { name: 'Synthetic Person' })).toBeInTheDocument()
  expect(within(accepted).getByRole('button', { name: 'Copy CV as Markdown' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Paste your CV' })).not.toBeInTheDocument()
  const put = server.mock.calls.find(([, init]) => init?.method === 'PUT')
  expect(JSON.parse(String(put?.[1]?.body))).toEqual({ markdown: '# Synthetic Person' })
})

it('uploads a file, shows the proposal with its source and note, and accepts it', async () => {
  const server = stub((method, path) => {
    if (method === 'GET' && path === '/api/cv') return { status: 200, body: NONE }
    if (method === 'POST' && path === '/api/cv/upload')
      return { status: 200, body: { ...NONE, proposal: { ...PROPOSAL, source: 'upload', detail: 'cv.pdf' } } }
    if (method === 'POST' && path === '/api/cv/accept')
      return { status: 200, body: { ...NONE, accepted: { ...PROPOSAL, source: 'upload', detail: 'cv.pdf' } } }
  })
  open()

  const file = new File(['%PDF'], 'Synthetic CV.pdf', { type: 'application/pdf' })
  await userEvent.upload(await screen.findByLabelText('Upload a PDF, Word or text file'), file)

  const proposal = await screen.findByRole('region', { name: 'Proposed CV, waiting for your review' })
  expect(within(proposal).getByText(/From your file: cv\.pdf/)).toBeInTheDocument()
  expect(within(proposal).getByText(PROPOSAL.note)).toBeInTheDocument()
  expect(within(proposal).getByText(/Engineer at Synthetic Labs/)).toBeInTheDocument()
  const [, init] = server.mock.calls.find(([url]) => url === '/api/cv/upload') ?? []
  expect(init?.headers).toMatchObject({
    'Content-Type': 'application/pdf',
    'X-Filename': 'Synthetic%20CV.pdf',
  })

  await userEvent.click(within(proposal).getByRole('button', { name: 'Accept' }))
  expect(await screen.findByRole('region', { name: 'Your accepted CV' })).toBeInTheDocument()
  expect(screen.queryByRole('region', { name: /Proposed CV/ })).not.toBeInTheDocument()
})

it('edits a proposal before accepting it', async () => {
  const server = stub((method, path, body) => {
    if (method === 'GET' && path === '/api/cv') return { status: 200, body: { ...NONE, proposal: PROPOSAL } }
    if (method === 'POST' && path === '/api/cv/accept') {
      const markdown = (body as { markdown: string }).markdown
      return { status: 200, body: { ...NONE, accepted: { ...PROPOSAL, markdown } } }
    }
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit before accepting' }))
  const editor = screen.getByLabelText('Your CV, in Markdown')
  await userEvent.clear(editor)
  await userEvent.type(editor, '- My own words')
  await userEvent.click(screen.getByRole('button', { name: 'Save and accept' }))

  expect(await screen.findByText('My own words')).toBeInTheDocument()
  const accept = server.mock.calls.find(([url]) => url === '/api/cv/accept')
  expect(JSON.parse(String(accept?.[1]?.body))).toEqual({ id: 'p1', markdown: '- My own words' })
})

it('discards a proposal and keeps the accepted CV', async () => {
  stub((method, path) => {
    if (method === 'GET' && path === '/api/cv')
      return { status: 200, body: { ...NONE, accepted: ACCEPTED, proposal: PROPOSAL } }
    if (method === 'DELETE' && path === '/api/cv/proposal?id=p1')
      return { status: 200, body: { ...NONE, accepted: ACCEPTED } }
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Discard' }))

  await waitFor(() => expect(screen.queryByRole('region', { name: /Proposed CV/ })).not.toBeInTheDocument())
  expect(screen.getByRole('region', { name: 'Your accepted CV' })).toBeInTheDocument()
})

it('shows the newer proposal when the reviewed one changed meanwhile', async () => {
  const newer = { ...PROPOSAL, id: 'p2', markdown: '- Built in another tab' }
  let reads = 0
  stub((method, path) => {
    if (method === 'GET' && path === '/api/cv')
      return { status: 200, body: { ...NONE, proposal: reads++ === 0 ? PROPOSAL : newer } }
    if (method === 'POST' && path === '/api/cv/accept')
      return { status: 409, body: { detail: 'the proposed CV changed since you opened it; review the newest one' } }
  })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Accept' }))

  expect(await screen.findByText('Built in another tab')).toBeInTheDocument()
  expect(screen.getByRole('alert')).toHaveTextContent('changed since you opened it')
  expect(screen.queryByRole('region', { name: 'Your accepted CV' })).not.toBeInTheDocument()
})

it('builds while every button waits, then shows the server refusal', async () => {
  let refuse: (reply: Response) => void = () => {}
  const sources = { google_docs: true, gmail: false }
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string, init: RequestInit = {}) => {
      if ((init.method ?? 'GET') === 'GET' && url === '/api/cv')
        return Promise.resolve(new Response(JSON.stringify({ ...NONE, sources }), { status: 200 }))
      if ((init.method ?? 'GET') === 'GET' && url === '/api/applications')
        return Promise.resolve(new Response('[]', { status: 200 }))
      return new Promise<Response>((resolve) => {
        refuse = resolve
      })
    }),
  )
  open()

  const build = await screen.findByRole('button', { name: 'Find or build' })
  expect(build).toHaveAccessibleDescription(/Google Docs first, then builds one from your sent Gmail/)
  await userEvent.click(build)

  expect(screen.getByText(/Looking for your CV/)).toBeInTheDocument()
  for (const name of ['Find or build', 'Paste your CV']) {
    expect(screen.getByRole('button', { name })).toBeDisabled()
  }
  expect(screen.getByLabelText('Upload a PDF, Word or text file')).toBeDisabled()

  const detail = 'found no CV in Google Docs; connect Gmail to build one, or upload yours'
  refuse(new Response(JSON.stringify({ detail }), { status: 409 }))
  expect(await screen.findByRole('alert')).toHaveTextContent(detail)
  expect(screen.getByRole('button', { name: 'Find or build' })).toBeEnabled()
})

it('closes on Escape and returns focus to the button that opened it', async () => {
  stub((method, path) => (method === 'GET' && path === '/api/cv' ? { status: 200, body: NONE } : undefined))
  const opener = document.createElement('button')
  document.body.append(opener)
  const returnFocus = createRef<HTMLElement>()
  returnFocus.current = opener
  const onClose = vi.fn()
  const view = render(<ApplicationsPanel onClose={onClose} onLocked={vi.fn()} returnFocus={returnFocus} />)

  expect(screen.getByRole('heading', { name: 'Applications' })).toHaveFocus()
  fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }))
  expect(onClose).toHaveBeenCalled()
  view.unmount()
  expect(opener).toHaveFocus()
  opener.remove()
})

it('hands a lost session back to the board', async () => {
  stub(() => ({ status: 401 }))
  const { onLocked } = open()

  await waitFor(() => expect(onLocked).toHaveBeenCalled())
})

it('explains an instance with no CV', async () => {
  stub(() => ({ status: 404 }))
  open()
  expect(await screen.findByText(/keeps no CV/)).toBeInTheDocument()
})

it('offers a retry when the CV fails to load', async () => {
  let calls = 0
  stub((_method, path) =>
    path === '/api/cv' ? (calls++ === 0 ? { status: 500 } : { status: 200, body: NONE }) : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Try again' }))
  expect(await screen.findByText(/No CV yet/)).toBeInTheDocument()
})
