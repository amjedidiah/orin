import { expect, it } from 'vitest'
import { exchangeMarkdown, tidyMarkdown } from './copy'

it('keeps the indent of a reply that opens with a code block', () => {
  const reply = '\n    const x = 1\n    const y = 2\n\n'
  expect(tidyMarkdown(reply)).toBe('    const x = 1\n    const y = 2')
  expect(exchangeMarkdown('synthetic call', reply)).toBe(
    '## Call\n\nsynthetic call\n\n## Reply\n\n    const x = 1\n    const y = 2\n',
  )
})

it('drops blank lines at the start and whitespace at the end', () => {
  expect(tidyMarkdown('\n\n  \nHello **there**  \n\n')).toBe('Hello **there**')
})
