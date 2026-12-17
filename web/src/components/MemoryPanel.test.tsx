import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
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
  render(<MemoryPanel onClose={onClose} onLocked={onLocked} {...props} />)
  return { onClose, onLocked }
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

  await userEvent.keyboard('{Escape}')
  await userEvent.click(screen.getByRole('button', { name: 'Close memory' }))

  expect(onClose).toHaveBeenCalledTimes(2)
})

it('round-trips profile text', () => {
  const profile = { name: 'Sam Rivera', link: 'https://example.test/a:b' }

  expect(parseProfile(profileToText(profile))).toEqual({ profile })
  expect(parseProfile('\n  \n')).toEqual({ profile: {} })
})

it('refuses profile keys that the text form cannot hold', () => {
  expect(parseProfile('# note: x')).toEqual({ error: "Line 1: a key can't start with #." })
})
