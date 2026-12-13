export function mergeChatHistory<T extends {id: number}>(
  previous: T[], latestIds: number[], incoming: T[],
  oldCursor: number | null, newCursor: number | null, older: boolean,
) {
  const incomingIds = new Set(incoming.map(row => row.id))
  const firstOverlap = previous.findIndex(row => incomingIds.has(row.id))
  const overlap = incoming.some(row => latestIds.includes(row.id))
  const retained = older ? previous : overlap && firstOverlap >= 0 ? previous.slice(0, firstOverlap) : []
  const ordered = older ? [...incoming, ...retained] : [...retained, ...incoming]
  const unique = new Map(ordered.map(row => [row.id, row]))
  return {
    messages: [...unique.values()],
    cursor: older || !retained.length ? newCursor : oldCursor,
    latestIds: older ? latestIds : incoming.map(row => row.id),
  }
}
