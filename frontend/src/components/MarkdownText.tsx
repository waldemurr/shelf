import { memo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";

/**
 * R12: sanitized markdown for every LLM-originated free text (agent rationale,
 * assistant messages, supplier description, offer notes).
 *
 * Policy:
 *  - structural markdown only: headings, lists, emphasis, links, code, tables;
 *  - no raw HTML (never passed to the sanitizer, so it is always stripped);
 *  - no images (untrusted remote content);
 *  - hrefs restricted to http(s)/mailto — `javascript:` and friends die here;
 *  - links get `rel="noopener noreferrer"` and `target="_blank"` (http(s) only).
 */

/** GitHub schema minus everything we did not explicitly allow. */
const sanitizeSchema: typeof defaultSchema = {
  ...defaultSchema,
  tagNames: [
    // headings + paragraphs
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "blockquote",
    // emphasis & inline
    "strong", "em", "del", "s", "code", "pre",
    // lists
    "ul", "ol", "li",
    // tables (GFM)
    "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    // links (img deliberately absent)
    "a",
  ],
  protocols: { href: ["http", "https", "mailto"] },
  attributes: {
    ...defaultSchema.attributes,
    a: ["href", "title", "target", "rel"],
    // fenced-code language hints survive; everything else on class is dropped
    code: [["className", /^language-/]],
    span: [["className", /^language-/]],
    th: ["align"],
    td: ["align"],
    // no global attributes: ids/classes from the LLM cannot leak through
  },
  clobber: [...(defaultSchema.clobber ?? []), "name"],
};

/** Render a link safely: new tab only for real web links, never for mailto. */
function SafeLink({
  href,
  children,
}: {
  href?: string;
  children?: React.ReactNode;
}) {
  const isHttp = !!href && /^https?:\/\//i.test(href);
  return (
    <a
      href={href}
      target={isHttp ? "_blank" : undefined}
      rel="noopener noreferrer"
      className="text-sky-700 underline hover:underline dark:text-sky-400"
    >
      {children}
    </a>
  );
}

/**
 * Shared markdown renderer. Plain text stays plain (newlines preserved via
 * soft-break paragraphs); markdown syntax is rendered; anything dangerous is
 * stripped by the schema above, not by string rewriting.
 */
function MarkdownTextBase({
  text,
  className = "",
}: {
  text: string;
  className?: string;
}) {
  if (!text) return null;
  return (
    <div className={`markdown-text ${className}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[[rehypeSanitize, sanitizeSchema]]}
        components={{
          a: SafeLink,
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

const MarkdownText = memo(MarkdownTextBase);
export default MarkdownText;
