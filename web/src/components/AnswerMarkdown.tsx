import { useId, useMemo } from 'react'
import Markdown, { type Components } from 'react-markdown'
import remarkBreaks from 'remark-breaks'
import remarkGfm from 'remark-gfm'

// GitHub-flavoured Markdown gives replies tables, strikethrough and task lists. Models often
// separate lines with single newlines; keep them as line breaks.
const REMARK_PLUGINS = [remarkGfm, remarkBreaks]
// A model's image link would load by itself and could carry data out in its URL. Orin's own
// generated images arrive as `step.imageUrl`, never through Markdown.
const BLOCKED_MARKDOWN = ['img']

/** Markdown from a model or the owner, rendered safely: no images, footnote IDs kept unique. */
export function AnswerMarkdown({ text }: { text: string }) {
  const id = useId()
  const prefix = `user-content-orin-${id}-`
  const labelId = `${prefix}footnote-label`
  // remark-rehype prefixes the definitions and backlinks, but always emits this label ID.
  const components = useMemo<Components>(
    () => ({
      a({ node: _node, 'aria-describedby': describedBy, ...props }) {
        return (
          <a
            {...props}
            aria-describedby={describedBy === 'footnote-label' ? labelId : describedBy}
          />
        )
      },
      h2({ node: _node, id, ...props }) {
        return <h2 {...props} id={id === 'footnote-label' ? labelId : id} />
      },
      table({ node: _node, ...props }) {
        return (
          <div className="answer-table-scroll" role="group" aria-label="Scrollable table" tabIndex={0}>
            <table {...props} />
          </div>
        )
      },
    }),
    [labelId],
  )

  return (
    <div className="answer-text">
      <Markdown
        remarkPlugins={REMARK_PLUGINS}
        disallowedElements={BLOCKED_MARKDOWN}
        remarkRehypeOptions={{ clobberPrefix: prefix }}
        components={components}
      >
        {text}
      </Markdown>
    </div>
  )
}
