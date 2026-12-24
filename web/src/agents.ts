import type { AgentCard } from './types'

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
