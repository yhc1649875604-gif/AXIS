// ali-oss 6.23 未随包提供浏览器入口的类型，只声明本项目使用的接口。
declare module 'ali-oss' {
  export default class OSS {
    constructor(options: {
      region: string
      bucket: string
      accessKeyId: string
      accessKeySecret: string
      stsToken: string
      secure: boolean
      authorizationV4: boolean
      timeout: number
      retryMax: number
      refreshSTSTokenInterval: number
    })
    put(key: string, file: File | Buffer, options: { mime: string; headers: Record<string, string> }): Promise<unknown>
  }
}
