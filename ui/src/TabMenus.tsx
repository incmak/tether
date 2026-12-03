import { Check } from 'lucide-react'
import type { TabFit } from './prefs'

export function MenuRadios<T extends string>({ label, options, value, onChange }: {
  label: string; options: [T, string][]; value: T; onChange: (value: T) => void
}) {
  return <div role="group" aria-label={label} className="tab-menu-radios">
    <div aria-hidden="true">{label}</div>
    {options.map(([key, text]) => <button key={key} type="button" role="menuitemradio" aria-checked={key === value} onClick={() => onChange(key)}>
      <Check size={16} aria-hidden="true" style={{ visibility: key === value ? 'visible' : 'hidden' }} />{text}
    </button>)}
  </div>
}

export interface TabFitChoice {
  fit: TabFit
  onFit: (fit: TabFit) => void
}

export const TAB_FIT_LABEL = 'When tabs do not fit'

export function TabFitMenu({ fit, onFit }: TabFitChoice) {
  return <MenuRadios label={TAB_FIT_LABEL} options={[[ 'squeeze', 'Squeeze to fit' ], [ 'scroll', 'Scroll sideways' ]]} value={fit} onChange={onFit} />
}
