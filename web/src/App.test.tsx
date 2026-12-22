import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'

const SYNTHETIC_KEY = 'synthetic-owner-key-for-tests-only'

type Reply = { status: number; body?: unknown }
type Routes = Record<string, Reply>

const OPEN_DATA: Routes = {
  'GET /api/targets': { status: 200, body: [] },
  'GET /api/history': { status: 200, body: [] },
}

function stubServer(routes: Routes) {
  const server = vi.fn(async (url: string, init: RequestInit = {}) => {
    const reply = routes[`${init.method ?? 'GET'} ${url.split('?')[0]}`] ?? { status: 404 }
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
    })
  })
  vi.stubGlobal('fetch', server)
  return server
}

const LOCKED: Routes = {
  'GET /api/targets': { status: 401 },
  'GET /api/history': { status: 401 },
  'GET /api/session': { status: 200, body: { required: true } },
}

async function submitKey() {
  await screen.findByRole('heading', { name: 'This board is locked' })
  await userEvent.type(screen.getByLabelText('Owner key'), SYNTHETIC_KEY)
  await userEvent.click(screen.getByRole('button', { name: 'Unlock the board' }))
}

describe('owner session', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('erases a token left by an earlier version', async () => {
    localStorage.setItem('orin.ownerToken', SYNTHETIC_KEY)
    document.cookie = 'orin_owner_token=legacy; Path=/'
    stubServer(LOCKED)

    render(<App />)
    await screen.findByLabelText('Owner key')

    expect(localStorage.getItem('orin.ownerToken')).toBeNull()
    expect(document.cookie).not.toContain('orin_owner_token')
  })

  it('swaps the key for a session without storing it', async () => {
    const routes: Routes = { ...LOCKED, 'POST /api/session': { status: 204 } }
    const server = stubServer(routes)
    render(<App />)

    Object.assign(routes, OPEN_DATA)
    await submitKey()

    expect(await screen.findByRole('button', { name: 'Lock board' })).toBeEnabled()
    expect(server).toHaveBeenCalledWith(
      '/api/session',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ token: SYNTHETIC_KEY }) }),
    )
    expect(JSON.stringify(localStorage)).not.toContain(SYNTHETIC_KEY)
    expect(document.cookie).not.toContain(SYNTHETIC_KEY)
  })

  it('renders a stored Markdown table after unlocking when fallback history is missing', async () => {
    const target = 'test-model'
    const reply = '| Task | State |\n| --- | --- |\n| Browser test | Passed |'
    const routes: Routes = { ...LOCKED, 'POST /api/session': { status: 204 } }
    stubServer(routes)
    render(<App />)
    await screen.findByRole('heading', { name: 'This board is locked' })

    Object.assign(routes, OPEN_DATA, {
      'GET /api/history': {
        status: 200,
        body: [
          {
            id: 'stored-call',
            number: 1,
            prompt: 'Show the test results',
            response: reply,
            route: {
              target,
              reason: 'Test fixture',
              alternatives: [],
              steps: [{ target, instruction: 'Summarize test results' }],
              routed_by: 'router',
            },
            steps: [
              { target, served_by: 'Test Model', output: reply, image_url: null, error: null },
            ],
            created_at: '2026-12-15T12:00:00+00:00',
          },
        ],
      },
    })
    await submitKey()

    expect(await screen.findByRole('columnheader', { name: 'State' })).toBeVisible()
    expect(screen.getByRole('cell', { name: 'Passed' })).toBeVisible()
  })

  it.each([
    [401, "That key didn't fit"],
    [429, 'Too many tries'],
    [500, 'unreachable'],
  ])('shows why an unlock failed with HTTP %i', async (status, message) => {
    stubServer({ ...LOCKED, 'POST /api/session': { status } })
    render(<App />)

    await submitKey()

    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(screen.getByRole('button', { name: 'Unlock the board' })).toBeEnabled()
  })

  it('shuts the board when the server has no usable token', async () => {
    stubServer({ 'GET /api/targets': { status: 503 }, 'GET /api/history': { status: 503 } })

    render(<App />)

    expect(await screen.findByRole('heading', { name: "This board isn't set up" })).toBeVisible()
    expect(screen.getByText(/at least 32 characters/)).toBeInTheDocument()
    expect(screen.queryByLabelText('Ask Orin')).toBeNull()
    expect(screen.queryByLabelText('Owner key')).toBeNull()
  })

  it('shuts the board when unlocking finds no usable token', async () => {
    stubServer({ ...LOCKED, 'POST /api/session': { status: 503 } })
    render(<App />)

    await submitKey()

    expect(await screen.findByRole('heading', { name: "This board isn't set up" })).toBeVisible()
    expect(screen.queryByLabelText('Owner key')).toBeNull()
  })

  it('shuts the board when the token goes away mid-session', async () => {
    stubServer({
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: false } },
      'POST /api/chat': { status: 503 },
    })
    render(<App />)
    await screen.findByText('The board is quiet.')

    await userEvent.type(screen.getByLabelText('Ask Orin'), 'hello{Enter}')

    expect(await screen.findByRole('heading', { name: "This board isn't set up" })).toBeVisible()
    expect(screen.queryByLabelText('Ask Orin')).toBeNull()
  })

  it('keeps the memory panel closed after the board locks and unlocks', async () => {
    const routes: Routes = {
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: true } },
      'GET /api/memory': { status: 200, body: { profile: {}, facts: [] } },
      'POST /api/chat': { status: 401 },
      'POST /api/session': { status: 204 },
    }
    stubServer(routes)
    render(<App />)
    await userEvent.click(await screen.findByRole('button', { name: 'Memory' }))
    await screen.findByText("Orin doesn't remember anything yet.")

    await userEvent.type(screen.getByLabelText('Ask Orin'), 'hello{Enter}')
    await submitKey()

    expect(await screen.findByRole('button', { name: 'Memory' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'What Orin remembers' })).toBeNull()
  })

  it('opens the applications panel and keeps it closed after the board locks and unlocks', async () => {
    const routes: Routes = {
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: true } },
      'GET /api/cv': {
        status: 200,
        body: { accepted: null, proposal: null, sources: { google_docs: false, gmail: false } },
      },
      'POST /api/chat': { status: 401 },
      'POST /api/session': { status: 204 },
    }
    stubServer(routes)
    render(<App />)
    await userEvent.click(await screen.findByRole('button', { name: 'Applications' }))
    await screen.findByText(/No CV yet/)

    await userEvent.type(screen.getByLabelText('Ask Orin'), 'hello{Enter}')
    await submitKey()

    expect(await screen.findByRole('button', { name: 'Applications' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Applications' })).toBeNull()
  })

  it('locks the board', async () => {
    const routes: Routes = {
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: true } },
      'DELETE /api/session': { status: 204 },
    }
    stubServer(routes)
    render(<App />)

    await userEvent.click(await screen.findByRole('button', { name: 'Lock board' }))

    expect(await screen.findByLabelText('Owner key')).toBeInTheDocument()
  })

  it('stays open and reports the failure when locking fails', async () => {
    stubServer({
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: true } },
      'DELETE /api/session': { status: 500 },
    })
    render(<App />)

    await userEvent.click(await screen.findByRole('button', { name: 'Lock board' }))

    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't lock the board")
    expect(screen.getByRole('button', { name: 'Lock board' })).toBeInTheDocument()
  })

  it('offers no lock on an instance without one', async () => {
    stubServer({ ...OPEN_DATA, 'GET /api/session': { status: 200, body: { required: false } } })

    render(<App />)

    await screen.findByText('The board is quiet.')
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Lock board' })).toBeNull())
  })

  it('explains a demo limit on the call that hit it', async () => {
    stubServer({
      ...OPEN_DATA,
      'GET /api/session': { status: 200, body: { required: false } },
      'POST /api/chat': { status: 429 },
    })
    render(<App />)
    await screen.findByText('The board is quiet.')

    await userEvent.type(screen.getByLabelText('Ask Orin'), 'hello{Enter}')

    expect(await screen.findByRole('alert')).toHaveTextContent('call limit')
  })
})

describe('offline', () => {
  const READY: Routes = {
    ...OPEN_DATA,
    'GET /api/session': { status: 200, body: { required: false } },
  }

  function serverDown() {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
  }

  it('says the server is not answering and tries again on request', async () => {
    serverDown()
    render(<App />)

    expect(await screen.findByRole('heading', { name: "Orin isn't answering" })).toBeVisible()
    expect(screen.queryByLabelText('Ask Orin')).toBeNull()

    stubServer(READY)
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))

    expect(await screen.findByText('The board is quiet.')).toBeVisible()
  })

  it('tries again by itself when the device reconnects', async () => {
    serverDown()
    render(<App />)
    await screen.findByRole('heading', { name: "Orin isn't answering" })

    stubServer(READY)
    window.dispatchEvent(new Event('online'))

    expect(await screen.findByText('The board is quiet.')).toBeVisible()
  })

  it('says the device is offline when it has no connection', async () => {
    const onLine = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    serverDown()
    render(<App />)

    expect(await screen.findByRole('heading', { name: "You're offline" })).toBeVisible()
    onLine.mockRestore()
  })
})

