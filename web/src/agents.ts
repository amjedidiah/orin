import type { Agent, AgentCard } from './types'

/** The card's skill names, then their tags, once each: what the owner picks strengths from. */
export function strengthChoices(card: AgentCard): string[] {
  const picks = [...card.skills.map((s) => s.name), ...card.skills.flatMap((s) => s.tags)]
  return [...new Set(picks.filter((pick) => pick.trim()))]
}

export function splitList(text: string): string[] {
  return [...new Set(text.split(',').map((item) => item.trim()).filter(Boolean))]
}

/** Whether the card puts its endpoint on another host than the card itself. */
export function otherHost(card: AgentCard): boolean {
  if (!card.endpoint) return false
  try {
    return new URL(card.endpoint).hostname !== new URL(card.url).hostname
  } catch {
    return false
  }
}

/** An agent's trust, what it may read and its limits, in one line. */
/** The track record in a line: Orin's counts, the median time and the cost. */
export function recordLine(agent: Agent): string {
  const record = agent.record
  const parts = [`Last ${record.window_days} days: ${record.summary}`]
  if (record.median_minutes !== null) parts.push(`median ${record.median_minutes} min to finish`)
  if (record.total_cost_usd > 0) parts.push(`$${record.total_cost_usd.toFixed(2)} spent`)
  if (record.breaches > 0) parts.push(`${record.breaches} outside its guardrails`)
  if (record.plans_rejected > 0) parts.push(`${record.plans_rejected} plans rejected`)
  return parts.join(' · ')
}

export function trustLine(agent: Agent): string {
  const parts = [agent.trust === 'outside' ? 'Outside' : 'Your own, trusted like you']
  if (agent.trust === 'outside') {
    parts.push(agent.sharing.length ? `reads your ${agent.sharing.join(', ')}` : 'reads nothing of yours')
  }
  if (agent.rate_per_minute) parts.push(`${agent.rate_per_minute} calls a minute`)
  if (agent.monthly_cap_usd !== null) {
    const spent = agent.spent_this_month.toFixed(2)
    parts.push(`$${spent} of $${agent.monthly_cap_usd.toFixed(2)} spent this month`)
  }
  if (agent.expires_at) parts.push(`token until ${new Date(agent.expires_at).toLocaleDateString()}`)
  return parts.join(' · ')
}
