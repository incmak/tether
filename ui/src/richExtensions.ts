import { TaskItem, TaskList } from '@tiptap/extension-list'
import { TableKit } from '@tiptap/extension-table'
import { Markdown } from '@tiptap/markdown'
import StarterKit from '@tiptap/starter-kit'

/** Links may be web addresses, mail, anchors or paths. Script and data URLs are refused. */
export const unsafeLink = (href: string) => /^\s*(javascript|data|vbscript|file):/i.test(href)

export function richExtensions() {
  const markdown = Markdown.configure({ indentation: { style: 'space', size: 2 } })
  const extensions = [
    StarterKit.configure({ underline: false, link: { openOnClick: false, autolink: true, isAllowedUri: (url, ctx) => !unsafeLink(url) && ctx.defaultValidate(url) } }),
    markdown,
    TableKit.configure({ table: { resizable: false } }),
    TaskList, TaskItem.configure({ nested: true }),
  ]
  return { extensions, markdownOptions: markdown.options }
}
