import type {
  Agent,
  AgentCard,
  AgentChange,
  Application,
  ApplicationDetail,
  ApplicationDraft,
  CV,
  ChatEvent,
  Fact,
  FactKind,
  ActivityPage,
  HandoffDetail,
  HandoffRating,
  Held,
  Job,
  JobRun,
  Memory,
  NewCardAgent,
  NewJob,
  StoredConversation,
  Target,
} from './types'

const LEGACY_TOKEN_KEY = 'orin.ownerToken'
const LEGACY_TOKEN_COOKIE = 'orin_owner_token'
const JSON_HEADERS = { 'Content-Type': 'application/json' }

export class Unauthorized extends Error {}
export class RateLimited extends Error {}
export class NotConfigured extends Error {}
export class NotFound extends Error {}

/** Earlier versions kept the raw owner token where page scripts could read it. Erase it. */
export function forgetLegacyToken() {
  try {
    localStorage.removeItem(LEGACY_TOKEN_KEY)
  } catch {
    // Storage is blocked, so nothing was stored.
  }
  document.cookie = `${LEGACY_TOKEN_COOKIE}=; Path=/; Max-Age=0; SameSite=Strict`
}

/** A call to the API. With `refusable`, a 409, 413 or 422 throws `Refused` with the server's
 * reason, for requests whose refusal the owner can act on. */
async function request(
  path: string,
  init: RequestInit = {},
  refusable = false,
): Promise<Response> {
  const response = await fetch(`/api${path}`, init)
  if (refusable && [409, 413, 422].includes(response.status)) throw await refusal(response)
  if (response.status === 401) throw new Unauthorized()
  if (response.status === 429) throw new RateLimited()
  if (response.status === 503) throw new NotConfigured()
  if (response.status === 404) throw new NotFound()
  if (!response.ok) throw new Error(`${path} failed with HTTP ${response.status}`)
  return response
}

/** Swap the owner key for an HttpOnly session cookie; the key itself is never stored. */
export async function createSession(token: string): Promise<void> {
  await request('/session', {
    method: 'POST',
    body: JSON.stringify({ token }),
    headers: JSON_HEADERS,
  })
}

export async function endSession(): Promise<void> {
  await request('/session', { method: 'DELETE' })
}

export async function fetchSessionRequired(): Promise<boolean> {
  const { required } = (await (await request('/session')).json()) as { required: boolean }
  return required
}

export async function fetchTargets(): Promise<Target[]> {
  return (await request('/targets')).json()
}

export async function fetchHistory(limit = 50): Promise<StoredConversation[]> {
  return (await request(`/history?limit=${limit}`)).json()
}

export async function fetchHandoff(id: string): Promise<HandoffDetail> {
  return (await request(`/handoffs/${encodeURIComponent(id)}`)).json()
}

export async function cancelHandoff(id: string): Promise<HandoffDetail> {
  const response = await request(`/handoffs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ action: 'cancel' }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

/** The owner's good or poor for an agent's finished work. */
export async function rateHandoff(id: string, rating: HandoffRating): Promise<HandoffDetail> {
  const response = await request(`/handoffs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ action: 'rate', rating }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

/** An agent's activity, newest first; pass the last page's `next` for older items. */
export async function fetchActivity(id: string, before?: number | null): Promise<ActivityPage> {
  const query = before ? `?before=${before}&limit=20` : '?limit=20'
  return (await request(`/agents/${encodeURIComponent(id)}/activity${query}`)).json()
}

/** The owner's answer to the question an outside agent is waiting on. */
export async function answerHandoff(id: string, answer: string): Promise<HandoffDetail> {
  const response = await request(`/handoffs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ action: 'answer', answer }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

/** The owner's yes or no to the plan an agent is waiting on. */
export async function decideHandoff(
  id: string,
  approve: boolean,
  note?: string,
): Promise<HandoffDetail> {
  const response = await request(`/handoffs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ action: approve ? 'approve' : 'reject', note: note || undefined }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

type MemoryPage = Memory & { next: string | null }

/** The profile and every fact: the API sends facts a page at a time. */
export async function fetchMemory(): Promise<Memory> {
  const first: MemoryPage = await (await request('/memory')).json()
  let page = first
  const facts = [...page.facts]
  while (page.next) {
    page = await (await request(`/memory?after=${encodeURIComponent(page.next)}`)).json()
    facts.push(...page.facts)
  }
  return { profile: page.profile, facts, held_count: first.held_count }
}

export async function addFact(text: string, kind: FactKind): Promise<Fact> {
  const response = await request('/memory/facts', {
    method: 'POST',
    body: JSON.stringify({ text, kind }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

export async function editFact(id: string, text: string): Promise<Fact> {
  const response = await request(`/memory/facts/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ text }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

export async function setFactPrivacy(
  id: string,
  category: Fact['category'],
  shared: boolean,
): Promise<Fact> {
  const response = await request(`/memory/facts/${encodeURIComponent(id)}/privacy`, {
    method: 'PUT',
    body: JSON.stringify({ category, shared }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

export async function deleteFact(id: string): Promise<void> {
  await request(`/memory/facts/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export async function saveProfile(profile: Record<string, string>): Promise<Memory> {
  const response = await request('/memory/profile', {
    method: 'PUT',
    body: JSON.stringify({ profile }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

/** The words in a recording, from the server's speech-to-text. */
export async function transcribe(audio: Blob): Promise<string> {
  const response = await request('/transcribe', {
    method: 'POST',
    body: audio,
    headers: { 'Content-Type': audio.type || 'application/octet-stream' },
  })
  const { text } = (await response.json()) as { text: string }
  return text
}

/** POST a message and yield each server-sent event as it arrives. */
export async function* streamChat(message: string, signal?: AbortSignal): AsyncGenerator<ChatEvent> {
  const response = await request('/chat', {
    method: 'POST',
    body: JSON.stringify({ message }),
    headers: JSON_HEADERS,
    signal,
  })
  if (!response.body) throw new Error('The answer stream did not open.')
  yield* readEvents(response.body)
}

/** Parse a server-sent event body into chat events. */
export async function* readEvents(
  body: ReadableStream<Uint8Array<ArrayBuffer>>,
): AsyncGenerator<ChatEvent> {
  const reader = body.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    // SSE allows CRLF line endings; normalise so block boundaries are always "\n\n".
    buffer += value.replace(/\r\n?/g, '\n')
    let boundary = buffer.indexOf('\n\n')
    while (boundary !== -1) {
      const block = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      const data = block
        .split('\n')
        .filter((line) => line.startsWith('data: '))
        .map((line) => line.slice(6))
        .join('\n')
      if (data) yield JSON.parse(data) as ChatEvent
      boundary = buffer.indexOf('\n\n')
    }
  }
}

/** A request the server turned down, with its reason (FastAPI's `detail`). */
export class Refused extends Error {}

async function refusal(response: Response): Promise<Refused> {
  let detail = `HTTP ${response.status}`
  try {
    const body = await response.json()
    if (typeof body.detail === 'string') detail = body.detail
    else if (Array.isArray(body.detail) && body.detail[0]?.msg) detail = body.detail[0].msg
  } catch {
    // Not JSON: keep the status.
  }
  return new Refused(detail)
}

export async function fetchJobs(): Promise<Job[]> {
  return (await request('/jobs')).json()
}

export async function createJob(job: NewJob): Promise<Job> {
  const response = await request(
    '/jobs',
    { method: 'POST', body: JSON.stringify(job), headers: JSON_HEADERS },
    true,
  )
  return response.json()
}

export async function pauseJob(id: string, paused: boolean): Promise<Job> {
  const response = await request(`/jobs/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ paused }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

export async function runJob(id: string): Promise<JobRun> {
  return (await request(`/jobs/${encodeURIComponent(id)}/run`, { method: 'POST' })).json()
}

export async function deleteJob(id: string): Promise<void> {
  await request(`/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export async function fetchCV(): Promise<CV> {
  return (await request('/cv')).json()
}

/** The owner's own CV text, saved as accepted. */
export async function saveCV(markdown: string): Promise<CV> {
  const init = { method: 'PUT', body: JSON.stringify({ markdown }), headers: JSON_HEADERS }
  return (await request('/cv', init, true)).json()
}

/** A CV file, proposed so the owner can check the text Orin read from it. */
export async function uploadCV(file: File): Promise<CV> {
  const init = {
    method: 'POST',
    body: file,
    headers: {
      'Content-Type': file.type || 'application/octet-stream',
      'X-Filename': encodeURIComponent(file.name),
    },
  }
  return (await request('/cv/upload', init, true)).json()
}

/** Propose a CV from Google Docs, else from Gmail. */
export async function buildCV(): Promise<CV> {
  return (await request('/cv/build', { method: 'POST' }, true)).json()
}

/** Accept the proposal the owner reviewed (`id`), as edited when `markdown` is given. */
export async function acceptCV(id: string, markdown?: string): Promise<CV> {
  const init = { method: 'POST', body: JSON.stringify({ id, markdown }), headers: JSON_HEADERS }
  return (await request('/cv/accept', init, true)).json()
}

/** Discard the proposal the owner reviewed. */
export async function discardCVProposal(id: string): Promise<CV> {
  const init = { method: 'DELETE' }
  return (await request(`/cv/proposal?id=${encodeURIComponent(id)}`, init, true)).json()
}

export async function fetchApplications(): Promise<Application[]> {
  return (await request('/applications')).json()
}

export async function fetchApplication(id: string): Promise<ApplicationDetail> {
  return (await request(`/applications/${encodeURIComponent(id)}`)).json()
}

/** The owner's edit of an application's tailored CV and cover letter. */
export async function saveApplicationDraft(
  id: string,
  draft: ApplicationDraft,
): Promise<ApplicationDetail> {
  const init = { method: 'PUT', body: JSON.stringify(draft), headers: JSON_HEADERS }
  return (await request(`/applications/${encodeURIComponent(id)}/draft`, init, true)).json()
}

/** The owner's own steps: they sent it, or they don't want it. */
export async function markApplication(
  id: string,
  status: 'applied' | 'dismissed',
): Promise<Application> {
  const init = { method: 'PATCH', body: JSON.stringify({ status }), headers: JSON_HEADERS }
  return (await request(`/applications/${encodeURIComponent(id)}`, init, true)).json()
}

export async function deleteApplication(id: string): Promise<void> {
  await request(`/applications/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export async function fetchAgents(): Promise<Agent[]> {
  return (await request('/agents')).json()
}

/** Read an outside agent's card and what to look at in it; nothing is saved. */
export async function previewCard(url: string): Promise<AgentCard> {
  const init = { method: 'POST', body: JSON.stringify({ url }), headers: JSON_HEADERS }
  return (await request('/agents/cards/preview', init, true)).json()
}

export async function addCardAgent(agent: NewCardAgent): Promise<Agent> {
  const init = { method: 'POST', body: JSON.stringify(agent), headers: JSON_HEADERS }
  const created = (await (await request('/agents', init, true)).json()) as { agent: Agent }
  return created.agent
}

export async function changeAgent(id: string, change: AgentChange): Promise<Agent> {
  const init = { method: 'PATCH', body: JSON.stringify(change), headers: JSON_HEADERS }
  return (await request(`/agents/${encodeURIComponent(id)}`, init, true)).json()
}

/** Read the agent's card again; a changed card waits for the owner's yes. */
export async function refreshCard(id: string): Promise<Agent> {
  const path = `/agents/${encodeURIComponent(id)}/card/refresh`
  return (await request(path, { method: 'POST' }, true)).json()
}

/** Accept the re-read card the owner reviewed (`sha256`). */
export async function acceptCard(id: string, sha256: string, allowOtherHost: boolean): Promise<Agent> {
  const body = JSON.stringify({ sha256, allow_other_host: allowOtherHost })
  const init = { method: 'POST', body, headers: JSON_HEADERS }
  return (await request(`/agents/${encodeURIComponent(id)}/card/accept`, init, true)).json()
}

/** Keep the accepted card and drop the re-read one. */
export async function keepCard(id: string): Promise<Agent> {
  const path = `/agents/${encodeURIComponent(id)}/card/pending`
  return (await request(path, { method: 'DELETE' }, true)).json()
}

/** Keep the API key or token an outside agent's card asks for; it is never sent back. */
export async function setCredential(id: string, value: string): Promise<Agent> {
  const response = await request(`/agents/${encodeURIComponent(id)}/credential`, {
    method: 'PUT',
    body: JSON.stringify({ value }),
    headers: JSON_HEADERS,
  })
  return response.json()
}

export async function clearCredential(id: string): Promise<Agent> {
  const response = await request(`/agents/${encodeURIComponent(id)}/credential`, {
    method: 'DELETE',
  })
  return response.json()
}

export async function revokeAgent(id: string): Promise<Agent> {
  const response = await request(`/agents/${encodeURIComponent(id)}`, { method: 'DELETE' })
  return ((await response.json()) as { agent: Agent }).agent
}

/** What outside agents wrote and the owner hasn't reviewed: kept from models and agents. */
export async function fetchHeld(): Promise<Held> {
  return (await request('/memory/held')).json()
}

export async function fetchHeldCount(): Promise<number> {
  return ((await (await request('/memory/held/count')).json()) as { count: number }).count
}

export async function acceptFact(id: string): Promise<Fact> {
  const path = `/memory/facts/${encodeURIComponent(id)}/accept`
  return (await request(path, { method: 'POST' }, true)).json()
}

/** Share a held conversation, or keep it private for good (`accept` false). */
export async function reviewConversation(id: string, accept: boolean): Promise<void> {
  const path = `/memory/conversations/${encodeURIComponent(id)}/${accept ? 'accept' : 'reject'}`
  await request(path, { method: 'POST' }, true)
}
