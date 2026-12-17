import { expect, it } from 'vitest'
import { exchangeMarkdown, replyMarkdown } from './copy'
import type { Turn } from './types'

function turnWith(text: string, error: string | null = null): Turn {
  return {
    key: 'turn',
    number: 1,
    prompt: 'synthetic call',
    route: null,
    status: 'done',
    steps: [
      { id: 's', target: 't', servedBy: null, text, imageUrl: null, fallbacks: [], error, handoff: null },
    ],
  }
}

it('keeps the call and reply exactly as stored', () => {
  const reply = '\n    const x = 1  \n    const y = 2  \n\n'
  expect(exchangeMarkdown('  synthetic call\n', reply)).toBe(
    `## Call\n\n  synthetic call\n\n\n## Reply\n\n${reply}\n`,
  )
  expect(replyMarkdown(turnWith(reply))).toBe(reply)
})

it('has nothing to copy when the reply is only whitespace', () => {
  expect(replyMarkdown(turnWith(' \n\n '))).toBe('')
})

it('has nothing to copy when the last step ended in an error', () => {
  expect(replyMarkdown(turnWith('partial ```ts\nconst', 'The provider stopped.'))).toBe('')
})
