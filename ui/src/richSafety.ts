import type { MarkdownToken } from '@tiptap/core'
import { MarkdownManager } from '@tiptap/markdown'
import { parse, postprocess, preprocess } from 'micromark'
import { gfmFootnote } from 'micromark-extension-gfm-footnote'
import { richExtensions } from './richExtensions'

export type RichBlock = 'html' | 'frontMatter' | 'footnote'

let manager: MarkdownManager | undefined
let check: { parsedHtml: boolean; lexed?: { html: boolean; footnote: boolean } } = { parsedHtml: false }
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
    // In the pinned 3.32.2 dist, only parseHTMLToken calls generateJSON. Its callers
    // are parseFallbackToken (block HTML) and parseInlineTokens (inline HTML).
    // The cold tests guard the internal method names and the mixed-list re-lex.
    manager['parseHTMLToken'] = (token: MarkdownToken) => {
      const html = token.text || token.raw || ''
      if (!html.trim()) return null
      check.parsedHtml = true
      // Use literal text so this check can discard the result without parsing a DOM.
      const literal = { type: 'text', text: html }
      return token.block ? [{ type: 'paragraph', content: [literal] }] : literal
    }
    const parseTokens = manager['parseTokens'].bind(manager)
    manager['parseTokens'] = (tokens: ReturnType<MarkdownManager['instance']['lexer']>, implicitParagraphs: boolean) => {
      // parse() passes the initial lexer tree here before any nested calls.
      check.lexed ??= {
        html: hasHtml(tokens),
        footnote: Object.keys(tokens.links).some(key => key.startsWith('^')),
      }
      return parseTokens(tokens, implicitParagraphs)
    }
  }
  const normalized = text.replace(/\r\n?/g, '\n')
  check = { parsedHtml: false }
  // Mixed lists can re-lex task content during parse. On throw, chooseEditView
  // falls back to Source with the generic check failure message.
  manager.parse(normalized)
  const { parsedHtml, lexed } = check
  if (!lexed) throw new Error('Tiptap did not pass the lexer tokens to the safety check')
  const blocks: RichBlock[] = []
  if (parsedHtml || lexed.html) blocks.push('html')
  if (frontMatter.test(normalized)) blocks.push('frontMatter')
  if (lexed.footnote || hasGfmFootnote(normalized)) blocks.push('footnote')
  return blocks
}
