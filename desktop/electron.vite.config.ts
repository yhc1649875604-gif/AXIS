import { resolve } from 'node:path'
import { defineConfig } from 'electron-vite'
import vue from '@vitejs/plugin-vue'

const port = Number(process.env.AXIS_DEV_PORT || 5186)
// Only an explicitly supplied public origin can become the package default.
const releaseOrigin = process.env.AXIS_RELEASE_ORIGIN?.replace(/\/$/, '')
if (releaseOrigin !== undefined && (!releaseOrigin.startsWith('https://') ||
    !URL.canParse(releaseOrigin) || new URL(releaseOrigin).origin !== releaseOrigin)) {
  throw new Error('AXIS_RELEASE_ORIGIN 只能是 HTTPS 源地址，不得包含凭据、路径或查询参数。')
}

export default defineConfig({
  main: {
    define: { __AXIS_RELEASE_ORIGIN__: JSON.stringify(releaseOrigin ?? '') },
    build: { rollupOptions: { input: resolve('desktop/main/index.ts') } },
  },
  preload: {
    build: {
      rollupOptions: {
        input: resolve('desktop/preload/index.ts'),
        output: { format: 'cjs', entryFileNames: '[name].cjs' },
      },
    },
  },
  renderer: {
    root: '.',
    plugins: [vue()],
    server: {
      host: '127.0.0.1',
      port,
      strictPort: true,
      hmr: { protocol: 'ws', host: '127.0.0.1', clientPort: port },
    },
    build: { rollupOptions: { input: resolve('index.html') } },
  },
})
