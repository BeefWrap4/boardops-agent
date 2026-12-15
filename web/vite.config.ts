import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

export default defineConfig({
  plugins: [react()],
  base: '/static/studio/',
  build: {
    outDir: path.resolve(__dirname, '../ui/static/studio'),
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    assetsInlineLimit: 0,
  },
  server: {
    port: 5173,
    proxy: {
      '/auth': 'http://127.0.0.1:8008',
      '/chat': 'http://127.0.0.1:8008',
      '/plugins': 'http://127.0.0.1:8008',
      '/models': 'http://127.0.0.1:8008',
      '/integrations': 'http://127.0.0.1:8008',
      '/oam': 'http://127.0.0.1:8008',
      '/health': 'http://127.0.0.1:8008',
    },
  },
});
