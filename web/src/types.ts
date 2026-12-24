export type Target = {
  id: string
  name: string
  output: 'text' | 'image' | 'agent'
  /** Agents: the owner's own run on their subscription; outside agents are run by others. */
  cost: 'paid' | 'free' | 'subscription' | 'outside'
  strengths: string[]
  available: boolean
  reason: string | null
}

export type Fallback = { from: string; to: string; reason: string }

export type Route = {
  target: string
  reason: string
  alternatives: string[]
  steps: { target: string; instruction: string }[]
  routed_by: 'router' | 'default'
}

export type HandoffStatus =
  | 'open'
  | 'picked_up'
  | 'done'
  | 'cancelled'
  | 'waiting'
  | 'timed_out'
  | 'over_budget'
  | 'awaiting_approval'
  | 'awaiting_input'
  | 'failed'

/** A handoff sent to an outside agent over A2A: its remote task's state, and the question it
 * asked when it waits for the owner's answer (the agent's own words, shown as plain text). */
export type HandoffRemote = {
  task_id: string
  state: string
  question: string | null
  push: boolean
  updated_at: string | null
}

/** The plan an agent sent for the owner's yes, and the decision once made. */
export type HandoffApproval = {
  state: 'pending' | 'approved' | 'rejected'
  summary: string
  files: string[]
  commands: string[]
  /** What the plan would do outside the role's allowlists. */
  breaches: string[]
  note?: string | null
}

/** A step Orin handed to one of the owner's agents; its answer arrives later. */
export type HandoffView = {
  id: string
  agentId: string
  name: string
  status: HandoffStatus
  result: string | null
  approval?: HandoffApproval | null
  /** What the finished work did outside the role's allowlists or the approved plan. */
  breaches?: string[]
  remote?: HandoffRemote | null
  /** The owner's view of the finished work. */
  rating?: HandoffRating | null
}

export type HandoffRating = 'good' | 'poor'

/** GET /api/handoffs/{id}, the fields the board uses. */
export type HandoffDetail = {
  id: string
  agent_id: string
  status: HandoffStatus
  result: string | null
  approval?: HandoffApproval | null
  outcome?: { breaches?: string[] } | null
  remote?: HandoffRemote | null
  rating?: HandoffRating | null
}

export type StepView = {
  id: string
  target: string
  servedBy: string | null
  text: string
  imageUrl: string | null
  fallbacks: Fallback[]
  error: string | null
  handoff: HandoffView | null
}

export type Turn = {
  key: string
  number: number | null
  prompt: string
  route: Route | null
  steps: StepView[]
  status: 'routing' | 'answering' | 'done'
}

export type ChatEvent =
  | ({ type: 'route' } & Route)
  | {
      type: 'step_start'
      index: number
      target: string
      name: string
      cost: 'paid' | 'free'
      served_by: string
    }
  | { type: 'token'; index: number; text: string }
  | { type: 'image'; index: number; url: string }
  | ({ type: 'fallback'; index: number } & Fallback)
  | { type: 'step_error'; index: number; reason: string }
  | {
      type: 'handoff'
      index: number
      handoff_id: string
      agent_id: string
      name: string
      status: HandoffStatus
    }
  | { type: 'done'; conversation_id: string; number: number }

export type StoredConversation = {
  id: string
  number: number
  prompt: string
  response: string
  route: Route
  steps: {
    target: string
    served_by: string | null
    output: string
    image_url: string | null
    fallbacks?: Fallback[] | null
    error: string | null
    handoff_id?: string | null
  }[]
  created_at: string
}

export type FactKind = 'note' | 'task'

export type Fact = {
  id: string
  kind: FactKind
  text: string
  source: string
  updated_at: string
  /** `health` keeps the fact from every model and agent unless `shared` is true. */
  category: 'health' | null
  shared: boolean
  /** An outside agent's note, kept from models and agents until the owner accepts it. */
  held?: boolean
}

/** A conversation an outside agent logged, or its handoff result, waiting for review. */
export type HeldConversation = {
  id: string
  source: string
  prompt: string
  response: string
  created_at: string
}

export type Held = { facts: Fact[]; conversations: HeldConversation[]; count: number }

export type Memory = {
  profile: Record<string, string>
  facts: Fact[]
  /** Notes and conversations from outside agents waiting for the owner's review. */
  held_count?: number
}

/** The last time a scheduled job ran. */
export type JobRun = {
  slot: string
  ran_at: string
  ok: boolean
  summary: string
  conversation_id: string | null
  handoff_id: string | null
  sent_to_telegram: boolean
}

/** What a job does: answer (or hand off) its prompt, or run the job search. */
export type JobKind = 'prompt' | 'job_search'

/** GET /api/jobs: a prompt Orin runs on a cron schedule or hands to an agent, or a job search. */
export type Job = {
  id: string
  name: string
  schedule: string
  kind: JobKind
  prompt: string
  timezone: string
  agent_id: string | null
  telegram: boolean
  paused: boolean
  created_at: string
  last_run: JobRun | null
}

export type NewJob = {
  name: string
  schedule: string
  kind: JobKind
  /** Left out for a job search. */
  prompt?: string
  timezone?: string
  telegram: boolean
}

/** One version of the master CV: accepted, or proposed and waiting for the owner's review. */
export type CVVersion = {
  /** Names this version, so an accept or discard acts on the proposal the owner reviewed. */
  id: string
  markdown: string
  source: 'upload' | 'edit' | 'google_docs' | 'gmail'
  /** Where it came from: a file name, a doc's name, or how much mail. */
  detail: string
  created_at: string
  /** What the owner should know before accepting it, such as lines left out. */
  note: string
}

/** GET /api/cv */
export type CV = {
  accepted: CVVersion | null
  proposal: CVVersion | null
  /** Which Google sources a build can use now. */
  sources: { google_docs: boolean; gmail: boolean }
}

export type ApplicationStatus = 'new' | 'drafted' | 'applied' | 'dismissed'

/** GET /api/applications: an opening the job search found, with its score and status. */
export type Application = {
  id: string
  source: string
  external_id: string
  title: string
  company: string
  location: string
  remote: boolean
  url: string
  posted_at: string
  employment_type: string
  created_at: string
  updated_at: string
  /** 0 to 100; null until scored. */
  score: number | null
  reason: string
  status: ApplicationStatus
}

export type ApplicationDraft = { cv: string; cover_letter: string }

/** GET /api/applications/{id}: the opening with its posting text and tailored drafts. */
export type ApplicationDetail = Application & {
  posting: string
  draft: ApplicationDraft | null
}

export type AgentSkill = { name: string; description: string; tags: string[] }

export type CardSignature = 'valid' | 'invalid' | 'unsigned'

/** An outside agent's A2A Agent Card as Orin read it. Every word in it is its publisher's. */
export type AgentCard = {
  url: string
  name: string
  description: string
  version: string
  provider: string | null
  endpoint: string | null
  binding: string | null
  skills: AgentSkill[]
  security: string[]
  push: boolean
  signed: CardSignature
  signature_note: string | null
  warnings: string[]
  sha256: string
  checked_at: string
}

/** GET /api/agents: an agent connected to Orin (mcp) or one Orin calls over A2A (a2a). */
export type Agent = {
  id: string
  name: string
  scopes: string[]
  subscribed: boolean
  revoked: boolean
  last_seen_at: string | null
  limited_until: string | null
  limited_reason: string | null
  available: boolean
  reason: string | null
  role: string | null
  kind: 'mcp' | 'a2a'
  strengths: string[]
  style: string | null
  created_at: string
  card_url: string | null
  endpoint: string | null
  provider: string | null
  description: string | null
  card_signed: CardSignature | null
  card_checked_at: string | null
  skills: AgentSkill[]
  /** A re-read card that differs from the accepted one; nothing changes until accepted. */
  card_change: { card: AgentCard; changes: string[] } | null
  /** `own`: trusted like the owner. `outside`: writes held, reads only what is shared. */
  trust: 'own' | 'outside'
  sharing: ShareKey[]
  expires_at: string | null
  rate_per_minute: number | null
  monthly_cap_usd: number | null
  spent_this_month: number
  /** The credential an outside agent's card asks for ("Bearer token"), and when it was set;
   * the credential itself is never sent back. */
  credential: string | null
  credential_at: string | null
  /** Its track record over the last 90 days, counted by Orin. */
  record: AgentRecord
  /** Why it is flagged (several poor outcomes in a row), or null. */
  flag: string | null
}

export type AgentRecord = {
  finished: number
  failed: number
  timed_out: number
  over_budget: number
  cancelled: number
  moved: number
  breaches: number
  plans_rejected: number
  good: number
  poor: number
  median_minutes: number | null
  total_cost_usd: number
  average_cost_usd: number | null
  poor_in_a_row: number
  window_days: number
  summary: string
}

/** One line of an agent's activity, in Orin's own words. */
export type ActivityItem = {
  cursor: number
  kind: string
  created_at: string
  text: string
  handoff_id: string | null
}

export type ActivityPage = { items: ActivityItem[]; next: number | null }

export type ShareKey = 'memory' | 'profile' | 'conversations' | 'vault'

export type NewCardAgent = {
  name: string
  card_url: string
  strengths: string[]
  allow_other_host: boolean
  style?: string
}

/** What the owner changes on an agent; leave a field out to keep it. */
export type AgentChange = {
  name?: string
  strengths?: string[]
  style?: string
  role?: string | null
  trust?: 'own' | 'outside'
  sharing?: ShareKey[]
  rate_per_minute?: number | null
  monthly_cap_usd?: number | null
  /** Renew the token for this many days; null for one that never runs out. */
  expires_in_days?: number | null
}
