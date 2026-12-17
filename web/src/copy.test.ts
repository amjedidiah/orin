import { expect, it } from 'vitest'
import { closeOpenBlocks, exchangeMarkdown, replyMarkdown } from './copy'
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

function sections(markdown: string): string[] {
  return markdown.split('\n').filter((line) => /^## (Call|Reply)$/.test(line))
}

it('closes a code fence the call leaves open, so Reply stays a heading', () => {
  const prompt = 'Why does this fail?\n\n```ts\nfunction f(x: number) {\n  return x +'
  const both = exchangeMarkdown(prompt, 'It is missing an operand.')
  expect(both).toBe(
    `## Call\n\n${prompt}\n\`\`\`\n\n## Reply\n\nIt is missing an operand.\n`,
  )
  expect(sections(both)).toEqual(['## Call', '## Reply'])
})

it('closes a fence with the same marker and length the call opened it with', () => {
  expect(closeOpenBlocks('~~~~python\nprint(1)\n')).toBe('~~~~python\nprint(1)\n~~~~')
  expect(closeOpenBlocks('````md\n```ts\nx\n```\n')).toBe('````md\n```ts\nx\n```\n````')
})

it('closes a raw HTML block the call leaves open', () => {
  expect(closeOpenBlocks('<pre>\nkeep  this')).toBe('<pre>\nkeep  this\n</pre>')
  expect(closeOpenBlocks('<!-- draft')).toBe('<!-- draft\n-->')
})

it('leaves a call that closes everything exactly as it was', () => {
  for (const text of ['plain', '```ts\nx\n```', '  indented  \n', '- item\n\n  ```ts\n  open in a list', '> ```\n> quoted']) {
    expect(closeOpenBlocks(text)).toBe(text)
  }
})
