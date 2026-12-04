// Task files use naive UTC; activity/transcript records usually carry an offset.
function normalize(at: string): string {
  return /^\d{4}-\d\d-\d\dT/.test(at) && !/(?:Z|[+-]\d\d:\d\d)$/i.test(at) ? `${at}Z` : at
}

// Resolve the local zone for each timestamp, never cache today's UTC offset.
export function localTime(at: string | null | undefined, timeZone?: string): string {
  if (!at) return ''
  const date = new Date(normalize(at))
  return Number.isFinite(date.getTime()) ? new Intl.DateTimeFormat(undefined, {
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone,
  }).format(date) : ''
}

// Milliseconds since the epoch, for ordering a steer against its turn; null when unreadable.
export function instant(at: string | null | undefined): number | null {
  const time = at ? new Date(normalize(at)).getTime() : NaN
  return Number.isFinite(time) ? time : null
}
