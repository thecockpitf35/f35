import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import path from 'path';
import {fileURLToPath} from 'node:url';
import {defineConfig} from 'vite';
import {aviatorApiPlugin} from './vite-api-plugin.ts';

export default defineConfig(() => {
  const projectRoot = path.dirname(fileURLToPath(import.meta.url));
  return {
    root: projectRoot,
    plugins: [react(), tailwindcss(), aviatorApiPlugin(projectRoot)],
    resolve: {
      alias: {
        '@': projectRoot,
      },
    },
    server: {
      host: process.env.F35_DASH_HOST || '0.0.0.0',
      port: Number(process.env.F35_VITE_PORT || 3000),
      // HMR is disabled in AI Studio via DISABLE_HMR env var.
      // Do not modify—file watching is disabled to prevent flickering during agent edits.
      hmr: process.env.DISABLE_HMR !== 'true',
      // Disable file watching when DISABLE_HMR is true to save CPU during agent edits.
      watch: process.env.DISABLE_HMR === 'true' ? null : {
        ignored: [
          /profile/,
          /\.venv/,
          /\.git/,
          /round_data/,
          /\.log$/,
          /\.sqlite/,
          /\.db$/,
          /__pycache__/,
          /dashboard_sessions\.jsonl/,
          /dashboard_acks\.jsonl/,
          /Default/,
          /Sessions/,
        ],
      },
    },
  };
});
