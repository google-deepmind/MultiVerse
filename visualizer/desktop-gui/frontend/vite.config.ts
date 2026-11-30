// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

// Allow configurable ports via environment variables (useful for E2E testing)
const backendPort = process.env.GYM_GUI_BACKEND_PORT || '8000'
const frontendPort = parseInt(process.env.GYM_GUI_FRONTEND_PORT || '3000', 10)

export default defineConfig({
  base: './',
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
      '@shared': path.resolve(__dirname, './src'),
      // Ensure modules can be resolved from the frontend node_modules
      // even when imported from app files outside the frontend directory
      'react': path.resolve(__dirname, './node_modules/react'),
      'react-dom': path.resolve(__dirname, './node_modules/react-dom'),
      'lucide-react': path.resolve(__dirname, './node_modules/lucide-react'),
      '@date-fns/utc': path.resolve(__dirname, './node_modules/@date-fns/utc'),
    },
  },
  server: {
    host: '127.0.0.1',
    port: frontendPort,
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${backendPort}`,
        changeOrigin: true,
      },
      '/admin': {
        target: `http://127.0.0.1:${backendPort}`,
        changeOrigin: true,
      },
    },
    fs: {
      // Service frontends and shared branding live outside the desktop shell.
      allow: [
        __dirname,
        path.resolve(__dirname, '../apps'),
        path.resolve(__dirname, '../../branding'),
      ],
    },
  },
})
