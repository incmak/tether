import { terminalText } from './terminalText'

/** Whether a message that starts with "!" runs as a shell command. Antigravity 1.6.4 gets a pasted "!ls" as a normal
 *  message. It has a bash mode, but it saves the output nowhere, so Tether could not show the result (B1887). */
export const hasShellMode = (agent: string | undefined) => agent !== 'shell' && agent !== 'antigravity'

/** The draft that "Check git status" puts in an empty chat. */
export const gitStatusStarter = (agent: string | undefined) => hasShellMode(agent) ? '!git status --short --branch' : 'Show the git status of this folder.'

/** Decode the shell envelope produced by server.display_text, preserving literal command/output text. */
export function shellCommand(text: string): { command: string; output: string; exit: number } | null {
  const inline = /^! (`+) ([^\n]*) \1(?:\n\n([\s\S]*))?$/.exec(text)
  const block = /^!\n\n(`{3,})sh\n([\s\S]*?)\n\1(?:\n\n([\s\S]*))?$/.exec(text)
  const match = inline ?? block
  if (!match) return null
  const result = match[3] ?? ''
  const output = /^(`{3,})text\n([\s\S]*?)\n\1(?:\n\nExit code: (-?\d+))?$/.exec(result)
  const exit = /^Exit code: (-?\d+)$/.exec(result)
  if (result && !output && !exit) return null
  return { command: match[2], output: terminalText(output?.[2] ?? ''), exit: Number(output?.[3] ?? exit?.[1] ?? 0) }
}
