// The server only removes old notes or appends new ones. Fit the longest refreshed prefix
// onto the old list to follow a note through those changes. When twins allow several fits,
// prefer one that keeps the wanted note nearest its old place.
export type FitNote = { at: number; text: string }

const sameNote = (first: FitNote, second: FitNote) => first.at === second.at && first.text === second.text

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
