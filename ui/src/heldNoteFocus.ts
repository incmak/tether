// The server only removes old notes or appends new ones. Fit the longest refreshed prefix
// onto the old list to follow a note through those changes. Each id fits at one position.
export type FitNote = { id: string; at: number; text: string }

const sameNote = (first: FitNote, second: FitNote) => first.id === second.id

// The length of the longest refreshed prefix that fits onto the old list.
function fitLength(before: FitNote[], after: FitNote[]) {
  let length = 0
  for (let k = 0; k < before.length && length < after.length; k++) {
    if (sameNote(before[k], after[length])) length++
  }
  return length
}

// Keep the old positions and add only the notes after the fitted prefix.
export function withAppended(before: FitNote[], list: FitNote[]): FitNote[] {
  return before.concat(list.slice(fitLength(before, list)))
}

// The lists are for the same topic. Try the old indices in wanted order, or return -1.
export function followNote(before: FitNote[], after: FitNote[], wanted: number[]): number {
  const left: number[] = []
  for (let k = 0; k < before.length && left.length < after.length; k++) {
    if (sameNote(before[k], after[left.length])) left.push(k)
  }

  const prefix = left.length
  const right = Array<number>(prefix)
  for (let k = before.length - 1, j = prefix - 1; j >= 0; k--) {
    if (sameNote(before[k], after[j])) right[j--] = k
  }

  for (const k of wanted) {
    for (let j = Math.min(k, prefix - 1); j >= 0; j--) {
      if (sameNote(before[k], after[j]) && (j === 0 || left[j - 1] < k)
        && (j === prefix - 1 || right[j + 1] > k)) return j
    }
  }
  return -1
}

// Where focus goes after a drop of the note at `tapped`: its place in `after`, or -1.
// After a refusal, try the tapped note first. Then try the nearest later note, then the nearest earlier one.
export function placeAfterDrop(before: FitNote[], after: FitNote[], tapped: number, dropped: boolean): number {
  // A stale list can still show the tapped id after a successful drop. Skip it as a focus target.
  const order = dropped ? [] : [tapped]
  for (let k = tapped + 1; k < before.length; k++) order.push(k)
  for (let k = tapped - 1; k >= 0; k--) order.push(k)
  return followNote(before, after, order)
}

export function otherTopics(ids: string[], id: string, old: string[] = []): string[] {
  const index = ids.indexOf(id)
  // Try later topics, then earlier topics from nearest to farthest.
  // If the dropped topic is gone, keep the order of the topics that remain and append new ones.
  const shown = index >= 0 ? [...ids.slice(index + 1), ...ids.slice(0, index).reverse()]
    : [...old.filter(item => ids.includes(item)), ...ids.filter(item => !old.includes(item))]
  // A topic the user saw in an earlier list stays a fallback, after the topics on screen.
  return [...shown, ...old.filter(item => !ids.includes(item))]
}
