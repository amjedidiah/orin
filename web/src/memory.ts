/** The profile as editable text: one `key: value` per line. */
export function profileToText(profile: Record<string, string>): string {
  return Object.entries(profile)
    .map(([key, value]) => `${key}: ${value}`)
    .join('\n')
}

export type ParsedProfile = { profile: Record<string, string> } | { error: string }

export function parseProfile(text: string): ParsedProfile {
  // No prototype, so a key such as `__proto__` is kept as an ordinary entry.
  const profile: Record<string, string> = Object.create(null)
  const lines = text.split('\n')
  for (const [index, line] of lines.entries()) {
    const trimmed = line.trim()
    if (!trimmed) continue
    const colon = trimmed.indexOf(':')
    const key = colon === -1 ? '' : trimmed.slice(0, colon).trim()
    if (!key) return { error: `Line ${index + 1} needs the form "key: value".` }
    if (key.startsWith('#')) return { error: `Line ${index + 1}: a key can't start with #.` }
    if (key.length > 64) return { error: `Line ${index + 1}: keep the key under 65 characters.` }
    profile[key] = trimmed.slice(colon + 1).trim()
  }
  if (Object.keys(profile).length > 100) return { error: 'Keep the profile to 100 lines.' }
  return { profile }
}
