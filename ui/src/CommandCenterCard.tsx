// Codex's full-screen "Agent command center" (/agents, or ← in an empty message box), read from the screen by
// server/codex_command_center.py. Every tap is one action that the server checks against a fresh screen first.
import { useEffect, useId, useRef, useState } from 'react'
import type { CenterAction, CenterRequest, CenterRow, CommandCenter } from './api'
import { Linked } from './Messages'
import { rovingRows, useRovingStop } from './rovingRows'

const TONES: Record<string, string> = { 'Needs you': 'warn', Working: 'run', Ready: 'ok', Inactive: 'off' }
const rowKey = (section: string | null, row: CenterRow) => `${section ?? ''}\0${row.name}\0${row.occurrence}`

export function CommandCenterCard({ center, disabled, onAction }: { center: CommandCenter; disabled: boolean; onAction: (action: CenterRequest) => Promise<string | null> }) {
  const [busy, setBusy] = useState('')
  const [failed, setFailed] = useState('')
  const roving = useRovingStop()
  const list = useRef<HTMLUListElement>(null)
  const act = async (id: string, action: CenterAction) => {
    if (busy || disabled) return
    setBusy(id); setFailed('')
    try { setFailed(await onAction({ ...action, state: center.state }) ?? '') } finally { setBusy('') }
  }
  // A control that is off for a moment keeps the keyboard focus: a real `disabled` would drop the focus to the page.
  const off = disabled || !!busy
  const selected = center.sections.flatMap(section => section.rows.filter(row => row.selected).map(row => ({ section: section.title, row })))[0]
  const selectedKey = selected ? rowKey(selected.section, selected.row) : center.show_more?.selected ? 'more' : ''
  // The server opens a task only when the screen proves which task it is (the whole list on screen, a full and
  // unique name). It says why not, and the card shows that instead of offering a key that always fails.
  // With the cursor on Show more, the first row says why Open is off (B832: it is off on every row until B871).
  const refusal = (selected ? selected.row.open_refusal : center.sections.flatMap(section => section.rows)[0]?.open_refusal) ?? null
  // Keep the marked row in view inside the list only: scrollIntoView would also scroll the dock past the filters.
  useEffect(() => {
    const box = list.current, row = box?.querySelector<HTMLElement>('[aria-current="true"]')?.closest('li')
    if (!box || !row) return
    if (row.offsetTop < box.scrollTop) box.scrollTop = row.offsetTop
    else if (row.offsetTop + row.offsetHeight > box.scrollTop + box.clientHeight) box.scrollTop = row.offsetTop + row.offsetHeight - box.clientHeight
  }, [selectedKey])

  // A null action shows the key but does nothing: Open with no marked task.
  const why = useId()
  // A key that cannot act loses its primary look and points at the note that says why.
  const button = (id: string, label: string, kbd: string, action: CenterAction | null, primary = false, note?: string) =>
    <button key={id} type="button" className={primary && action ? 'primary' : ''} aria-disabled={off || !action || undefined} aria-busy={busy === id || undefined}
      aria-describedby={!action && note ? note : undefined}
      onClick={() => { if (action) void act(id, action) }}><span>{busy === id ? `${label}…` : label}</span><kbd>{kbd}</kbd></button>
  const error = failed && <p className="info-error dlg-error" role="alert">{failed}</p>

  if (center.state === 'locked') return <div className="dlg-card cc-card">
    <p className="dlg-text">{center.message || 'This conversation is open in another app.'}</p>
    <p className="dlg-text dim">Close it in the other tab, then try again. Or fork it: Codex copies it into a new task here.</p>
    <div className="info-actions dlg-actions" role="group" aria-label="Conversation actions">
      {button('retry', 'Try again', 'R', { action: 'retry' }, true)}
      {button('fork', 'Fork as a new task', 'F', { action: 'fork' })}
      {button('center', 'Back to tasks', 'Esc', { action: 'center' })}
    </div>
    {error}
  </div>

  // Codex ignores the filter keys while its shortcut list is open: show the counts there as text, not as controls.
  const counts = <p className="perm-tabs cc-filters cc-static" aria-label="Tasks by status">
    {center.filters.map(filter => <span key={filter.name} className={filter.selected ? 'current' : ''}>{filter.name} <span className="cc-count">{filter.count}</span></span>)}
  </p>
  const filters = <div className="perm-tabs cc-filters" role="tablist" aria-label="Filter tasks">
    {center.filters.map(filter => <button key={filter.name} type="button" role="tab" aria-selected={filter.selected} aria-disabled={off || undefined} aria-busy={busy === `filter-${filter.name}` || undefined}
      onClick={() => { if (!filter.selected) void act(`filter-${filter.name}`, { action: 'filter', name: filter.name }) }}>
      {filter.name} <span className="cc-count">{filter.count}</span></button>)}
  </div>

  if (center.state === 'help') return <div className="dlg-card cc-card">
    {counts}
    <p className="dlg-text">Codex shows its list of keyboard shortcuts. Close it to get back to the tasks.</p>
    <div className="info-actions dlg-actions" role="group" aria-label="Shortcut list actions">
      {button('close', 'Close shortcuts', 'Esc', { action: 'close' }, true)}
    </div>
    {error}
  </div>

  const filter = center.filters.find(item => item.selected)?.name
  const keys = [...center.more_above ? ['up'] : [], ...center.sections.flatMap(section => section.rows.map(row => rowKey(section.title, row))), ...center.more_below ? ['down'] : [], ...center.show_more ? ['more'] : []]
  const tab = (key: string) => roving.tabFor(key, keys, selectedKey || keys[0])
  const empty = !center.sections.some(section => section.rows.length)
  const row = (section: string | null, item: CenterRow) => {
    const key = rowKey(section, item)
    const target = { section, name: item.name, occurrence: item.occurrence }
    const tone = item.status ? TONES[item.status] ?? '' : ''
    // A click on the marked row opens it, so opening a task is two clicks at most and never an arrow key.
    return <li key={key}>
      <button type="button" data-row={key} tabIndex={tab(key)} className={item.selected ? 'current' : ''} aria-current={item.selected || undefined} aria-disabled={off || undefined} aria-busy={busy === key || undefined}
        aria-label={item.selected && !item.open_refusal ? `Open ${item.name}` : undefined}
        onClick={() => { if (!(item.selected && item.open_refusal)) void act(key, item.selected ? { action: 'open', row: target, digest: center.digest, identity: center.details?.identity ?? null } : { action: 'select', row: target }) }}>
        <span className={`dlg-mark ${tone}`} aria-hidden="true">{item.mark}</span>
        <span className="dlg-row-text"><strong>{item.name}</strong>{(item.status || item.updated) && <small>{[item.status, item.updated].filter(Boolean).join(' · ')}</small>}</span>
        {item.selected && !item.open_refusal && <span className="dlg-row-go" aria-hidden="true">{busy === key ? '…' : 'Open'}</span>}
      </button>
    </li>
  }
  const scroll = (direction: 'Up' | 'Down') => <li className="dlg-more"><button type="button" data-row={direction === 'Up' ? 'up' : 'down'} tabIndex={tab(direction === 'Up' ? 'up' : 'down')}
    aria-disabled={off || undefined} aria-busy={busy === `scroll-${direction}` || undefined} onClick={() => void act(`scroll-${direction}`, { action: 'scroll', direction })}>
    {busy === `scroll-${direction}` ? 'Loading…' : direction === 'Up' ? '↑ More tasks above' : '↓ More tasks below'}</button></li>
  const details = center.details
  // Codex starts a new task in the marked task's folder (checked live on 0.172.0). The details pane names it.
  const project = selected ? details?.blocks.find(block => block.label === 'Project')?.text ?? null : null
  const folder = project?.replace(/\/+$/, '').split('/').pop()
  return <div className="dlg-card cc-card">
    {filters}
    {center.group && <p className="dlg-text dim cc-group">Grouped by {center.group.toLowerCase()}
      <button type="button" className="cc-link" aria-disabled={off || undefined} aria-busy={busy === 'group' || undefined} onClick={() => void act('group', { action: 'group' })}>{busy === 'group' ? 'Changing…' : 'Change'}</button></p>}
    {/* The keys come before the list: the dock is short, and Back to chat must show without scrolling. */}
    <div className="info-actions dlg-actions cc-actions" role="group" aria-label="Task actions">
      {button('open', selected ? `Open “${selected.row.name}”` : 'Open task', 'Enter', selected && !refusal ? { action: 'open', row: { section: selected.section, name: selected.row.name, occurrence: selected.row.occurrence }, digest: center.digest, identity: details?.identity ?? null } : null, true, refusal ? `${why}-open` : undefined)}
      {button('new', folder ? `New task in ${folder}` : 'New task', 'N', project ? { action: 'new', folder: project } : null, false, `${why}-new`)}
      {center.back && button('back', 'Back to chat', 'Esc', { action: 'back' })}
    </div>
    {/* Why a key is off, next to the keys. */}
    {refusal && <p id={`${why}-open`} className="dlg-text dim cc-why">{refusal}</p>}
    {!project && <p id={`${why}-new`} className="dlg-text dim cc-why">Codex does not show which folder a new task starts in. Mark a task, or widen the terminal so Codex shows its details.</p>}
    {error}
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
        {center.show_more && <li className="dlg-more"><button type="button" data-row="more" tabIndex={tab('more')} className={center.show_more.selected ? 'current' : ''} aria-current={center.show_more.selected || undefined}
          aria-disabled={off || center.show_more.loading || undefined} aria-busy={busy === 'more' || center.show_more.loading || undefined} onClick={() => { if (!center.show_more?.loading) void act('more', { action: 'more' }) }}>{busy === 'more' || center.show_more.loading ? 'Loading…' : 'Show more tasks'}</button></li>}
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
    <p className="dlg-text dim dlg-help">{center.back ? 'Click a task to see it. Click it again to open it in this tab.' : 'This tab has no open conversation yet. Open a task, or start a new one.'}{selected ? ' A new task starts in the folder of the marked task.' : ''}</p>
  </div>
}
