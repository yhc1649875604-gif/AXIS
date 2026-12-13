const maximum = '9223372036854775807'
export function isUserId(value: unknown): value is string {
  return typeof value === 'string' && /^[1-9][0-9]{0,18}$/.test(value)
    && (value.length < maximum.length || value <= maximum)
}

export function readUserId(value: unknown, legacy: unknown): string | undefined {
  if (value !== undefined) return isUserId(value) ? value : undefined
  return typeof legacy === 'number' && Number.isSafeInteger(legacy) && legacy > 0
    ? String(legacy) : undefined
}
