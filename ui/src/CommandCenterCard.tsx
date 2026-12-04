// Codex's full-screen "Agent command center" (/agents, or ← in an empty message box), read from the screen by
// server/codex_command_center.py. The card only reads: every control opens the terminal view, where Codex takes the
// key. tmux cannot check the screen and send a key in one step, and what a key does depends on the screen and on the
// live keymap (Codex 0.172.0's /cd installs a new folder's keymap at once), so no key Tether sent could be proven
// harmless (B832 rounds 13-16). B871 (Open by thread id) and B880 (New, Show more, Fork) bring keys back through a
// channel that does not use the screen.
import { useEffect, useId, useRef } from 'react'
import { SquareTerminal } from 'lucide-react'
import type { CenterRow, CommandCenter } from './api'
import { Linked } from './Messages'
import { rovingRows, useRovingStop } from './rovingRows'

const TONES: Record<string, string> = { 'Needs you': 'warn', Working: 'run', Ready: 'ok', Inactive: 'off' }
const rowKey = (section: string | null, row: CenterRow) => `${section ?? ''}\0${row.name}\0${row.occurrence}`
// A button shows a key only when the key does the button's action wherever Codex's cursor is (N, Esc, G, R, F).
// Keys that depend on the cursor (Enter, arrows, how many Tabs) would be a guess: the screen may not prove the mark,
// and Codex's scrolling moves the cursor in ways the card cannot follow (B832 round 17).
const keys = (list: string[]) => list.map(item => <kbd key={item}>{item}</kbd>)

export function CommandCenterCard({ center, onTerminal }: { center: CommandCenter; onTerminal: () => void }) {
  const roving = useRovingStop()
  const list = useRef<HTMLUListElement>(null)
  const selected = center.sections.flatMap(section => section.rows.filter(row => row.selected).map(row => ({ section: section.title, row })))[0]
  const selectedKey = selected ? rowKey(selected.section, selected.row) : center.show_more?.selected ? 'more' : ''
  // Keep the marked row in view inside the list only: scrollIntoView would also scroll the dock past the filters.
  useEffect(() => {
    const box = list.current, row = box?.querySelector<HTMLElement>('[aria-current="true"]')?.closest('li')
    if (!box || !row) return
    if (row.offsetTop < box.scrollTop) box.scrollTop = row.offsetTop
    else if (row.offsetTop + row.offsetHeight > box.scrollTop + box.clientHeight) box.scrollTop = row.offsetTop + row.offsetHeight - box.clientHeight
  }, [selectedKey])

  const how = useId()
  const key = (id: string, label: string, kbd: string[]) =>
    <button key={id} type="button" className="cc-term" aria-describedby={how} onClick={onTerminal}>
      <SquareTerminal size={14} aria-hidden="true" /><span>{label}</span>{keys(kbd)}</button>
  const note = <p id={how} className="dlg-text dim cc-why">These buttons open the terminal view. Where a button shows a key, press it there (Codex’s default keys).</p>

  if (center.state === 'locked') return <div className="dlg-card cc-card">
    <p className="dlg-text">{center.message || 'This conversation is open in another app.'}</p>
    <p className="dlg-text dim">Close it in the other app, then try again. Or fork it: Codex copies it into a new task.</p>
    <div className="info-actions dlg-actions" role="group" aria-label="Conversation actions">
      {key('retry', 'Try again', ['R'])}
      {key('fork', 'Fork as a new task', ['F'])}
      {key('center', 'Back to tasks', ['Esc'])}
    </div>
    {note}
  </div>

  // Codex ignores the filter keys while its shortcut list is open: show the counts there as text, not as controls.
  const counts = <p className="perm-tabs cc-filters cc-static" aria-label="Tasks by status">
    {center.filters.map(filter => <span key={filter.name} className={filter.selected ? 'current' : ''}>{filter.name} <span className="cc-count">{filter.count}</span></span>)}
  </p>
  // Tab and Shift+Tab step through the filters. How many presses depends on the current filter: the note says how.
  const filters = <div className="perm-tabs cc-filters" role="group" aria-label="Filter tasks in the terminal view" aria-describedby={`${how}-filters`}>
    {center.filters.map(filter => <button key={filter.name} type="button" aria-current={filter.selected || undefined} aria-describedby={how} onClick={onTerminal}>
      {filter.name} <span className="cc-count">{filter.count}</span></button>)}
  </div>
  const filterNote = <p id={`${how}-filters`} className="dlg-text dim cc-why">In the terminal view, Tab and Shift+Tab step through the filters.</p>

  if (center.state === 'help') return <div className="dlg-card cc-card">
    {counts}
    <p className="dlg-text">Codex shows its list of keyboard shortcuts. Close it to get back to the tasks.</p>
    <div className="info-actions dlg-actions" role="group" aria-label="Shortcut list actions">
      {key('close', 'Close shortcuts', ['Esc'])}
    </div>
    {note}
  </div>

  const filter = center.filters.find(item => item.selected)?.name
  const ids = [...center.more_above ? ['up'] : [], ...center.sections.flatMap(section => section.rows.map(row => rowKey(section.title, row))), ...center.more_below ? ['down'] : [], ...center.show_more ? ['more'] : []]
  const tab = (id: string) => roving.tabFor(id, ids, selectedKey || ids[0])
  const empty = !center.sections.some(section => section.rows.length)
  const row = (section: string | null, item: CenterRow) => {
    const id = rowKey(section, item)
    const tone = item.status ? TONES[item.status] ?? '' : ''
    return <li key={id}>
      <button type="button" data-row={id} tabIndex={tab(id)} className={item.selected ? 'current' : ''} aria-current={item.selected || undefined} aria-describedby={how} onClick={onTerminal}>
        <span className={`dlg-mark ${tone}`} aria-hidden="true">{item.mark}</span>
        <span className="dlg-row-text"><strong>{item.name}</strong>{(item.status || item.updated) && <small>{[item.status, item.updated].filter(Boolean).join(' · ')}</small>}</span>
      </button>
    </li>
  }
  const scroll = (direction: 'Up' | 'Down') => <li className="dlg-more"><button type="button" className="cc-term" data-row={direction === 'Up' ? 'up' : 'down'} tabIndex={tab(direction === 'Up' ? 'up' : 'down')}
    aria-describedby={how} onClick={onTerminal}><SquareTerminal size={14} aria-hidden="true" /><span>{direction === 'Up' ? 'More tasks above' : 'More tasks below'}</span></button></li>
  const details = center.details
  return <div className="dlg-card cc-card">
    {filters}
    {filterNote}
    {center.group && <p className="dlg-text dim cc-group">Grouped by {center.group.toLowerCase()}
      <button type="button" className="cc-link" aria-describedby={how} onClick={onTerminal}>Change <kbd>G</kbd></button></p>}
    {/* The keys come before the list: the dock is short, and Back to chat must show without scrolling. */}
    <div className="info-actions dlg-actions cc-actions" role="group" aria-label="Task actions">
      {/* Names the task only when the capture proves the mark. */}
      {empty ? <button type="button" aria-disabled="true" aria-describedby={`${how}-open`}><span>Open task</span></button>
        : key('open', selected ? `Open “${selected.row.name}”` : 'Open task', [])}
      {key('new', 'New task', ['N'])}
      {center.back && key('back', 'Back to chat', ['Esc'])}
    </div>
    {note}
    {empty && <p id={`${how}-open`} className="dlg-text dim cc-why">No task here to open.</p>}
    <div className={details ? "cc-body" : "cc-body solo"}>
      <ul ref={list} className="dlg-list cc-list" aria-label={filter ? `Tasks: ${filter}` : 'Tasks'} onKeyDown={rovingRows} onFocus={roving.onFocus}>
        {center.more_above && scroll('Up')}
        {empty && <li className="dlg-group cc-empty">No tasks{filter && filter !== 'All' ? ` in “${filter}”` : ''}.</li>}
        {center.sections.map(section => [
          // A group whose header is scrolled above the visible rows has no title: its rows continue from above.
          <li key={`h-${section.title ?? ''}`} className="dlg-group">{section.title === null ? <span className="cc-section">Continued from above</span>
            : <><span className="cc-section">{section.title}</span> <span className="cc-count">{section.total !== section.count ? `${section.count} of ${section.total}` : section.count}</span></>}</li>,
          ...section.rows.map(item => row(section.title, item))])}
        {center.more_below && scroll('Down')}
        {/* The row stays a button while Codex loads: it can hold the list's Tab stop (the cursor may sit on it). */}
        {center.show_more && <li className="dlg-more"><button type="button" data-row="more" tabIndex={tab('more')} className={`cc-term${center.show_more.selected ? ' current' : ''}`}
          aria-current={center.show_more.selected || undefined} aria-busy={center.show_more.loading || undefined} aria-describedby={how} onClick={onTerminal}>
          <SquareTerminal size={14} aria-hidden="true" /><span aria-live="polite">{center.show_more.loading ? 'Codex is loading more tasks…' : 'Show more tasks'}</span></button></li>}
      </ul>
      {details && <section className="cc-details" aria-label="Task details">
        <h3 className="dlg-heading">{details.title}</h3>
        <dl className="dlg-facts">
          {details.status && <div><dt>Status</dt><dd>{details.status}</dd></div>}
          {[...details.fields.map(field => ({ label: field.label, text: field.value })), ...details.blocks].map((fact, index) =>
            <div key={index}><dt>{fact.label}</dt><dd><Linked text={fact.text} /></dd></div>)}
        </dl>
      </section>}
    </div>
    <p className="dlg-text dim dlg-help">{center.back ? 'The details show the marked task. Click a task to mark it in the terminal view.' : 'This tab has no open conversation yet. Click a task to open or start one in the terminal view.'}</p>
  </div>
}
