import { MarkdownManager } from '@tiptap/markdown'
import { parse, postprocess, preprocess } from 'micromark'
import { gfmFootnote } from 'micromark-extension-gfm-footnote'

export type RichBlock = 'html' | 'frontMatter' | 'footnote'

const manager = new MarkdownManager()
const frontMatter = /^---[ \t]*\r?\n(?:[^\n]*\n)*?(?:---|\.\.\.)[ \t]*(?=\r?\n|$)/
const footnoteSyntax = { extensions: [gfmFootnote()] }

function hasHtml(value: unknown): boolean {
  return value !== null && typeof value === 'object' && (
    ('type' in value && value.type === 'html') || Object.values(value).some(hasHtml)
  )
}

function hasGfmFootnote(text: string): boolean {
  if (!text.includes('[^')) return false
  // Marked leaves definitions such as "[^1]: a full sentence" in paragraph tokens.
  const chunks = preprocess()(text, undefined, true)
  const events = postprocess(parse(footnoteSyntax).document().write(chunks))
  return events.some(([event, token]) => event === 'enter' && token.type === 'gfmFootnoteDefinition')
}

export function richBlocks(text: string): RichBlock[] {
  // Tiptap declares this method private. It uses the same marked defaults and tokenizers as Rich.
  const tokens = manager['createLexer']().lex(text)
  const blocks: RichBlock[] = []
  if (hasHtml(tokens)) blocks.push('html')
  if (frontMatter.test(text)) blocks.push('frontMatter')
  if (Object.keys(tokens.links).some(key => key.startsWith('^')) || hasGfmFootnote(text)) blocks.push('footnote')
  return blocks
}
