import { getAuthSessionVersion } from './auth'

export const projectDevice = window.axis?.platform === 'mac' || window.axis?.platform === 'windows'
  ? window.axis.device : undefined

// The native picker grants access. Only saving a project binds it to a conversation group.
export async function pickProjectFolder() {
  if (!projectDevice) return null
  const session = getAuthSessionVersion()
  const status = await projectDevice.status()
  if (session !== getAuthSessionVersion()) return null
  if (!status.online) await projectDevice.connect()
  if (session !== getAuthSessionVersion()) return null
  const grant = await projectDevice.pickProject()
  return session === getAuthSessionVersion() ? grant : null
}
