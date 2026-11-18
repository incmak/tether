import { ApiError, errorText } from './api'
import type { Api } from './api'
import type { Prefs } from './prefs'
import type { Session } from './Sidebar'

type GroupPrefs = Pick<Prefs, 'groups' | 'groupOf'>
type Membership = Pick<Session, 'id' | 'area'>

function knownGroup(id: string | undefined, groups: Prefs['groups']) {
  if (id && id !== '-' && groups.filter(group => group.id === id).length === 1) return id
}

export function confirmedGroupOf(session: Membership, prefs: Pick<Prefs, 'groups'>) {
  return knownGroup(session.area, prefs.groups)
}

export function groupOfSession(session: Membership, prefs: GroupPrefs) {
  return session.area ? confirmedGroupOf(session, prefs) : knownGroup(prefs.groupOf[session.id], prefs.groups)
}

export async function assignSessionGroup(api: Api, session: Pick<Session, 'id' | 'name'>, group: string) {
  try {
    await api('areas/assign', { session: session.id, name: session.name, group })
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      throw new Error('This session changed. Refresh and try again.', { cause: error })
    }
    throw error
  }
}

export async function assignSessionGroups(api: Api, entries: { session: Pick<Session, 'id' | 'name'>; group: string }[]) {
  const failures: string[] = []
  for (const { session, group } of entries) {
    try { await assignSessionGroup(api, session, group) }
    catch (error) { failures.push(`${session.name}: ${errorText(error)}`) }
  }
  return failures
}
