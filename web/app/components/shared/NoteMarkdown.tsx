import Markdown, { type Components } from "react-markdown"

// Note text is model output over transcripts that recorded speakers control,
// so nothing in it may make the browser fetch or navigate to an address.
// Unlisted elements are unwrapped to their text.
const ALLOWED_ELEMENTS = [
  "p",
  "br",
  "strong",
  "em",
  "del",
  "h1",
  "h2",
  "h3",
  "h4",
  "h5",
  "h6",
  "ul",
  "ol",
  "li",
  "blockquote",
  "code",
  "pre",
  "hr",
  "a",
  "img",
]

export function MarkdownImageText({ alt }: { alt?: string }) {
  return alt ? <span>{alt}</span> : null
}

const components: Components = {
  img: ({ alt }) => <MarkdownImageText alt={alt} />,
  a: ({ href, children }) => (
    <span>
      {children}
      {href && href !== children ? ` (${href})` : null}
    </span>
  ),
}

export function NoteMarkdown({ children }: { children: string }) {
  return (
    <Markdown
      skipHtml
      allowedElements={ALLOWED_ELEMENTS}
      unwrapDisallowed
      components={components}
    >
      {children}
    </Markdown>
  )
}
