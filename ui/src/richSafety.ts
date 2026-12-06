import { MarkdownManager } from '@tiptap/markdown'
import { parse, postprocess, preprocess } from 'micromark'
import { gfmFootnote } from 'micromark-extension-gfm-footnote'
import { richExtensions } from './richExtensions'

export type RichBlock = 'html' | 'frontMatter' | 'footnote'

let manager: MarkdownManager | undefined
const frontMatter = /^---[ \t]*\n(?:[^\n]*\n)*?(?:---|\.\.\.)[ \t]*(?=\n|$)/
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
  if (!manager) {
    const { extensions, markdownOptions } = richExtensions()
    manager = new MarkdownManager({ ...markdownOptions, extensions })
  }
  const normalized = text.replace(/\r\n?/g, '\n')
  // Tiptap's private lexer includes the table tokenizer, which fills cell.tokens before parse.
  const tokens = manager['createLexer']().lex(normalized)
  const blocks: RichBlock[] = []
  if (hasHtml(tokens)) blocks.push('html')
  if (frontMatter.test(normalized)) blocks.push('frontMatter')
  if (Object.keys(tokens.links).some(key => key.startsWith('^')) || hasGfmFootnote(normalized)) blocks.push('footnote')
  return blocks
}
