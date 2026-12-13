import type { DesktopBridge } from '../desktop/shared/bridge'

declare global {
  interface Window { axis?: DesktopBridge }
}
export {}
