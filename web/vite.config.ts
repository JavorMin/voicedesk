import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// Dev server on 5172 proxies the API (8102). Production: `npm run build`, FastAPI serves web/dist.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5172,
    strictPort: true,
    proxy: {
      '/api': 'http://127.0.0.1:8102',
      '/health': 'http://127.0.0.1:8102',
      '/ws': { target: 'ws://127.0.0.1:8102', ws: true },
    },
  },
})
