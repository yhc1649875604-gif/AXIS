import { safeStorage } from 'electron'
import { createPrivateKey, createPublicKey, generateKeyPairSync, randomUUID, sign } from 'node:crypto'
import type { KeyObject } from 'node:crypto'
import { mkdir, open, readFile, unlink } from 'node:fs/promises'
import { join } from 'node:path'

const prefix = Buffer.from('axis:p3-device:v1\0', 'utf8')
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const nonce = /^[A-Za-z0-9_-]{43}$/

export class DeviceIdentity {
  private constructor(private readonly key: KeyObject, readonly publicKey: string) {}

  static async load(directory: string): Promise<DeviceIdentity> {
    if (!safeStorage.isEncryptionAvailable() ||
        (process.platform === 'linux' && safeStorage.getSelectedStorageBackend() === 'basic_text')) {
      throw new Error('当前设备没有可用的系统凭证存储。')
    }
    const filename = join(directory, 'device-identity.ed25519')
    await mkdir(directory, { mode: 0o700, recursive: true })
    let encrypted: Buffer
    try {
      encrypted = await readFile(filename)
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
      const { privateKey } = generateKeyPairSync('ed25519')
      const protection = safeStorage.encryptString(privateKey.export({ type: 'pkcs8', format: 'pem' }).toString())
      const draft = join(directory, `.device-identity-${randomUUID()}`)
      const file = await open(draft, 'wx', 0o600)
      try {
        try {
          await file.writeFile(protection)
          await file.sync()
        } finally {
          await file.close()
        }
        // Publishing by link avoids overwriting an identity if Electron is started twice.
        const { link } = await import('node:fs/promises')
        try {
          await link(draft, filename)
        } catch (linkError) {
          if ((linkError as NodeJS.ErrnoException).code !== 'EEXIST') throw linkError
        }
      } finally {
        await unlink(draft)
      }
      encrypted = await readFile(filename)
    }
    const key = createPrivateKey(safeStorage.decryptString(encrypted))
    if (key.asymmetricKeyType !== 'ed25519') throw new Error('设备密钥格式无效。')
    const publicKey = createPublicKey(key).export({ format: 'jwk' }).x
    if (typeof publicKey !== 'string' || !nonce.test(publicKey)) throw new Error('设备公钥格式无效。')
    return new DeviceIdentity(key, publicKey)
  }

  signChallenge(deviceId: string, challenge: string): string {
    if (!uuid.test(deviceId) || !nonce.test(challenge)) throw new Error('设备验证请求无效。')
    const bytes = Buffer.from(challenge, 'base64url')
    if (bytes.length !== 32 || bytes.toString('base64url') !== challenge) {
      throw new Error('设备验证请求无效。')
    }
    return sign(null, Buffer.concat([prefix, Buffer.from(deviceId.toLowerCase(), 'ascii'), bytes]), this.key).toString('base64url')
  }
}
