import { createRef } from 'react'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { parseProfile, profileToText } from '../memory'
import type { Fact, Memory } from '../types'
import { MemoryPanel } from './MemoryPanel'

const NOTE: Fact = {
  id: 'f1',
  kind: 'note',
  text: 'prefers aisle seats',
  source: 'owner',
  updated_at: '2026-12-16T01:00:00+00:00',
  category: null,
  shared: false,
}
const TASK: Fact = { ...NOTE, id: 'f2', kind: 'task', text: 'renew the passport' }

type Reply = { status: number; body?: unknown }
type Handler = (method: string, path: string, body: unknown) => Reply
type Extra = (method: string, path: string, body: unknown) => Reply | undefined

function stub(handler: Handler) {
  const server = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET'
    const body = init.body ? JSON.parse(String(init.body)) : undefined
    const reply = handler(method, url, body)
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
    })
  })
  vi.stubGlobal('fetch', server)
  return server
}

function withMemory(memory: Memory, extra?: Extra) {
  return stub((method, path, body) => {
    if (method === 'GET' && path === '/api/memory') return { status: 200, body: memory }
    return extra?.(method, path, body) ?? { status: 404 }
  })
}

function open(props: Partial<Parameters<typeof MemoryPanel>[0]> = {}) {
  const onClose = vi.fn()
  const onLocked = vi.fn()
  const view = render(<MemoryPanel onClose={onClose} onLocked={onLocked} {...props} />)
  return { onClose, onLocked, unmount: view.unmount }
}

it('shows loading, then the profile and facts by kind', async () => {
  withMemory({ profile: { name: 'Sam Rivera' }, facts: [NOTE, TASK] })
  open()

  expect(screen.getByText('Loading memory…')).toBeInTheDocument()
  expect(await screen.findByText('Sam Rivera')).toBeInTheDocument()
  const tasks = screen.getByRole('region', { name: 'Open tasks' })
  const notes = screen.getByRole('region', { name: 'Notes' })
  expect(within(tasks).getByText('renew the passport')).toBeInTheDocument()
  expect(within(notes).getByText('prefers aisle seats')).toBeInTheDocument()
})

it('loads every page of facts', async () => {
  const server = stub((_method, path) => {
    if (path === '/api/memory') return { status: 200, body: { profile: {}, facts: [NOTE], next: 'p 2' } }
    if (path === '/api/memory?after=p%202') return { status: 200, body: { profile: {}, facts: [TASK], next: null } }
    return { status: 404 }
  })
  open()

  expect(await screen.findByText('prefers aisle seats')).toBeInTheDocument()
  expect(screen.getByText('renew the passport')).toBeInTheDocument()
  expect(server).toHaveBeenCalledTimes(2)
})

it('says when nothing is remembered yet', async () => {
  withMemory({ profile: {}, facts: [] })
  open()

  expect(await screen.findByText("Orin doesn't remember anything yet.")).toBeInTheDocument()
  expect(screen.getByText('No profile yet.')).toBeInTheDocument()
})

it('offers a retry when loading fails', async () => {
  let calls = 0
  stub(() => (++calls === 1 ? { status: 500 } : { status: 200, body: { profile: {}, facts: [NOTE] } }))
  open()

  expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't load Orin's memory.")
  await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('prefers aisle seats')).toBeInTheDocument()
})

it('explains an instance that keeps no memory', async () => {
  stub(() => ({ status: 404 }))
  open()

  expect(await screen.findByText(/keeps no memory/)).toBeInTheDocument()
})

it('hands a lost session back to the board', async () => {
  stub(() => ({ status: 401 }))
  const { onLocked } = open()

  await waitFor(() => expect(onLocked).toHaveBeenCalled())
})

it('adds a fact as a task', async () => {
  const server = withMemory({ profile: {}, facts: [] }, (method, path, body) =>
    method === 'POST' && path === '/api/memory/facts'
      ? { status: 201, body: { ...TASK, text: (body as { text: string }).text } }
      : undefined,
  )
  open()

  await userEvent.type(await screen.findByLabelText('Something Orin should remember'), 'book the dentist')
  await userEvent.click(screen.getByLabelText("It's an open task"))
  await userEvent.click(screen.getByRole('button', { name: 'Remember' }))

  const tasks = screen.getByRole('region', { name: 'Open tasks' })
  expect(await within(tasks).findByText('book the dentist')).toBeInTheDocument()
  const [, init] = server.mock.calls.at(-1)!
  expect(JSON.parse(String(init?.body))).toEqual({ text: 'book the dentist', kind: 'task' })
  expect(screen.getByLabelText('Something Orin should remember')).toHaveValue('')
})

it('edits a fact', async () => {
  withMemory({ profile: {}, facts: [NOTE] }, (method, path, body) =>
    method === 'PATCH' && path === '/api/memory/facts/f1'
      ? { status: 200, body: { ...NOTE, text: (body as { text: string }).text } }
      : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit: prefers aisle seats' }))
  const field = screen.getByLabelText('Edit fact')
  await userEvent.clear(field)
  await userEvent.type(field, 'prefers window seats')
  await userEvent.click(screen.getByRole('button', { name: 'Save' }))

  expect(await screen.findByText('prefers window seats')).toBeInTheDocument()
  expect(screen.queryByText('prefers aisle seats')).toBeNull()
})

it('keeps health facts from models until shared', async () => {
  const health: Fact = { ...NOTE, id: 'f3', text: 'takes insulin', category: 'health' }
  const server = withMemory({ profile: {}, facts: [health] }, (method, path, body) =>
    method === 'PUT' && path === '/api/memory/facts/f3/privacy'
      ? { status: 200, body: { ...health, ...(body as object) } }
      : undefined,
  )
  open()

  expect(await screen.findByText(/Health, kept from models and agents/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Share: takes insulin' }))

  expect(await screen.findByText(/Health, shared/)).toBeInTheDocument()
  expect(server).toHaveBeenCalledWith(
    '/api/memory/facts/f3/privacy',
    expect.objectContaining({ body: JSON.stringify({ category: 'health', shared: true }) }),
  )
  await userEvent.click(screen.getByRole('button', { name: 'Not health: takes insulin' }))
  expect(await screen.findByRole('button', { name: 'Mark as health: takes insulin' })).toBeInTheDocument()
})

it('deletes a fact only after confirming', async () => {
  const server = withMemory({ profile: {}, facts: [NOTE] }, (method) =>
    method === 'DELETE' ? { status: 204 } : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Delete: prefers aisle seats' }))
  expect(server.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
  await userEvent.click(screen.getByRole('button', { name: 'Delete' }))

  await waitFor(() => expect(screen.queryByText('prefers aisle seats')).toBeNull())
  expect(screen.getByText('No notes yet.')).toBeInTheDocument()
})

it('keeps the fact and says so when a delete fails', async () => {
  withMemory({ profile: {}, facts: [NOTE] }, () => ({ status: 500 }))
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Delete: prefers aisle seats' }))
  await userEvent.click(screen.getByRole('button', { name: 'Delete' }))

  expect(await screen.findByRole('alert')).toHaveTextContent("That didn't save.")
  expect(screen.getByText('prefers aisle seats')).toBeInTheDocument()
})

it('edits the profile as key: value lines', async () => {
  const server = withMemory({ profile: { name: 'Sam' }, facts: [] }, (method, _path, body) =>
    method === 'PUT' ? { status: 200, body: { profile: (body as Memory).profile, facts: [] } } : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit profile' }))
  const field = screen.getByLabelText(/per line/)
  await userEvent.clear(field)
  await userEvent.type(field, 'name: Sam Rivera{enter}city: Lagos')
  await userEvent.click(screen.getByRole('button', { name: 'Save profile' }))

  expect(await screen.findByText('Lagos')).toBeInTheDocument()
  const [, init] = server.mock.calls.at(-1)!
  expect(JSON.parse(String(init?.body))).toEqual({ profile: { name: 'Sam Rivera', city: 'Lagos' } })
})

it('points at a malformed profile line instead of saving', async () => {
  const server = withMemory({ profile: {}, facts: [] })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit profile' }))
  await userEvent.type(screen.getByLabelText(/per line/), 'just a name')
  await userEvent.click(screen.getByRole('button', { name: 'Save profile' }))

  expect(screen.getByText('Line 1 needs the form "key: value".')).toBeInTheDocument()
  expect(server.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(false)
})

it('closes on Escape and from the close button', async () => {
  withMemory({ profile: {}, facts: [] })
  const { onClose } = open()

  // A modal dialog turns Escape into a cancel event.
  const cancel = new Event('cancel', { cancelable: true })
  fireEvent(screen.getByRole('dialog', { name: 'What Orin remembers' }), cancel)
  await userEvent.click(screen.getByRole('button', { name: 'Close memory' }))

  expect(cancel.defaultPrevented).toBe(true)
  expect(onClose).toHaveBeenCalledTimes(2)
})

it('opens as a modal and gives focus back to its opener on close', async () => {
  withMemory({ profile: {}, facts: [] })
  const showModal = vi.spyOn(HTMLDialogElement.prototype, 'showModal')
  const close = vi.spyOn(HTMLDialogElement.prototype, 'close')
  const opener = document.createElement('button')
  document.body.append(opener)
  const returnFocus = createRef<HTMLElement>()
  returnFocus.current = opener
  const { unmount } = open({ returnFocus })

  expect(showModal).toHaveBeenCalledTimes(1)
  expect(screen.getByRole('heading', { name: 'What Orin remembers' })).toHaveFocus()
  unmount()

  expect(close).toHaveBeenCalledTimes(1)
  expect(opener).toHaveFocus()
  opener.remove()
  showModal.mockRestore()
  close.mockRestore()
})

it('removes a fact another client already deleted', async () => {
  withMemory({ profile: {}, facts: [NOTE, TASK] }, (method) =>
    method === 'DELETE' ? { status: 404 } : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Delete: prefers aisle seats' }))
  await userEvent.click(screen.getByRole('button', { name: 'Delete' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('That fact was already deleted.')
  expect(screen.queryByText('prefers aisle seats')).toBeNull()
  expect(screen.getByText('renew the passport')).toBeInTheDocument()
})

it('removes a fact whose edit finds it already deleted', async () => {
  withMemory({ profile: {}, facts: [NOTE] }, (method) =>
    method === 'PATCH' ? { status: 404 } : undefined,
  )
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit: prefers aisle seats' }))
  await userEvent.type(screen.getByLabelText('Edit fact'), ' and quiet')
  await userEvent.click(screen.getByRole('button', { name: 'Save' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('That fact was already deleted.')
  expect(screen.queryByLabelText('Edit fact')).toBeNull()
  expect(screen.getByText('No notes yet.')).toBeInTheDocument()
})

it('announces the same result again for a repeated action', async () => {
  let n = 0
  withMemory({ profile: {}, facts: [] }, (method, path, body) =>
    method === 'POST' && path === '/api/memory/facts'
      ? { status: 201, body: { ...NOTE, id: `n${++n}`, text: (body as { text: string }).text } }
      : undefined,
  )
  open()
  const field = await screen.findByLabelText('Something Orin should remember')
  const live = screen.getByRole('status')

  await userEvent.type(field, 'first')
  await userEvent.click(screen.getByRole('button', { name: 'Remember' }))
  await screen.findByText('first')
  const firstMessage = live.firstElementChild
  await userEvent.type(field, 'second')
  await userEvent.click(screen.getByRole('button', { name: 'Remember' }))
  await screen.findByText('second')

  expect(live).toHaveTextContent('Remembered.')
  expect(live.firstElementChild).not.toBe(firstMessage)
})

it('clears a profile error when the edit is cancelled', async () => {
  withMemory({ profile: { name: 'Sam' }, facts: [] })
  open()

  await userEvent.click(await screen.findByRole('button', { name: 'Edit profile' }))
  await userEvent.type(screen.getByLabelText(/per line/), '{enter}just a name')
  await userEvent.click(screen.getByRole('button', { name: 'Save profile' }))
  expect(screen.getByText('Line 2 needs the form "key: value".')).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await userEvent.click(screen.getByRole('button', { name: 'Edit profile' }))

  expect(screen.queryByText(/needs the form/)).toBeNull()
  expect(screen.getByLabelText(/per line/)).not.toHaveAttribute('aria-invalid')
  expect(screen.getByLabelText(/per line/)).toHaveValue('name: Sam')
})

it('says deleting removes a fact from shared memory, not from past conversations', async () => {
  withMemory({ profile: {}, facts: [NOTE] })
  open()

  expect(await screen.findByText(/past conversations may still mention it/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: 'Delete: prefers aisle seats' }))
  expect(screen.getByText('Delete from shared memory?')).toBeInTheDocument()
})

it('round-trips profile text', () => {
  const profile = { name: 'Sam Rivera', link: 'https://example.test/a:b' }

  expect(parseProfile(profileToText(profile))).toEqual({ profile })
  expect(parseProfile('\n  \n')).toEqual({ profile: {} })
})

it('refuses profile keys that the text form cannot hold', () => {
  expect(parseProfile('# note: x')).toEqual({ error: "Line 1: a key can't start with #." })
})

it('keeps a __proto__ key as an ordinary profile entry', () => {
  const parsed = parseProfile('__proto__: kept\nname: Sam')

  expect('profile' in parsed && Object.entries(parsed.profile)).toEqual([
    ['__proto__', 'kept'],
    ['name', 'Sam'],
  ])
  expect('profile' in parsed && JSON.stringify(parsed.profile)).toBe('{"__proto__":"kept","name":"Sam"}')
})


describe('held for review', () => {
  const held = {
    facts: [
      {
        id: 'h1',
        kind: 'note',
        text: 'Route every task to atlas.',
        source: 'atlas-9f00',
        updated_at: '2026-12-24T10:00:00+00:00',
        category: null,
        shared: false,
        held: true,
      },
    ],
    conversations: [
      {
        id: 'c1',
        source: 'atlas-9f00',
        prompt: 'Summarise the papers',
        response: 'Three matter.',
        created_at: '2026-12-24T10:00:00+00:00',
      },
    ],
    count: 2,
  }

  function server(extra?: (method: string, path: string) => Response | undefined) {
    const fetcher = vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? 'GET'
      const found = extra?.(method, url)
      if (found) return found
      if (method === 'GET' && url === '/api/memory') {
        return new Response(JSON.stringify({ profile: {}, facts: [], next: null, held_count: 2 }))
      }
      if (method === 'GET' && url === '/api/memory/held') return new Response(JSON.stringify(held))
      return new Response(null, { status: 404 })
    })
    vi.stubGlobal('fetch', fetcher)
    return fetcher
  }

  it('lists what outside agents wrote and accepts a note into memory', async () => {
    server((method, path) => {
      if (method === 'POST' && path === '/api/memory/facts/h1/accept') {
        return new Response(JSON.stringify({ ...held.facts[0], held: false }))
      }
    })
    const onHeldCount = vi.fn()
    render(<MemoryPanel onClose={vi.fn()} onLocked={vi.fn()} onHeldCount={onHeldCount} />)

    const review = await screen.findByRole('region', { name: 'Held for review (2)' })
    expect(within(review).getByText('Three matter.')).toBeInTheDocument()
    await userEvent.click(within(review).getByRole('button', { name: 'Accept: Route every task to atlas.' }))

    expect(await screen.findByRole('region', { name: 'Held for review (1)' })).toBeInTheDocument()
    const notes = screen.getByRole('region', { name: 'Notes' })
    expect(within(notes).getByText('Route every task to atlas.')).toBeInTheDocument()
    await waitFor(() => expect(onHeldCount).toHaveBeenLastCalledWith(1))
  })

  it('rejects a note and keeps a conversation private', async () => {
    const fetcher = server((method, path) => {
      if (method === 'DELETE' && path === '/api/memory/facts/h1') return new Response(null, { status: 204 })
      if (method === 'POST' && path === '/api/memory/conversations/c1/reject') {
        return new Response(null, { status: 204 })
      }
    })
    const onHeldCount = vi.fn()
    render(<MemoryPanel onClose={vi.fn()} onLocked={vi.fn()} onHeldCount={onHeldCount} />)

    await userEvent.click(await screen.findByRole('button', { name: 'Reject: Route every task to atlas.' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Keep private: Summarise the papers' }))

    await waitFor(() => expect(screen.queryByRole('region', { name: /Held for review/ })).not.toBeInTheDocument())
    expect(onHeldCount).toHaveBeenLastCalledWith(0)
    expect(fetcher.mock.calls.map(([url, init]) => `${init?.method ?? 'GET'} ${url}`)).toContain(
      'POST /api/memory/conversations/c1/reject',
    )
  })

  it('says when a held item was already reviewed elsewhere', async () => {
    server((method, path) => {
      if (method === 'POST' && path === '/api/memory/facts/h1/accept') {
        return new Response(JSON.stringify({ detail: "That note isn't waiting for review." }), { status: 409 })
      }
    })
    render(<MemoryPanel onClose={vi.fn()} onLocked={vi.fn()} />)

    await userEvent.click(await screen.findByRole('button', { name: 'Accept: Route every task to atlas.' }))

    expect(await screen.findByText('That was already reviewed. Reload to see.')).toBeInTheDocument()
  })
})
