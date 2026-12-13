import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const proxy = {
    '/backend': {
      target: env.BACKEND_URL || 'http://127.0.0.1:8000',
      changeOrigin: true,
      rewrite: (path: string) => path.replace(/^\/backend/, ''),
      timeout: 125_000,
      proxyTimeout: 125_000,
    },
  }
  return { plugins: [vue()], server: { port: 5173, strictPort: true, proxy }, preview: { port: 4173, proxy } }
})
