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

const flaskPort = process.env.FLASK_PORT || 5000
const devPort = parseInt(process.env.VITE_PORT || 5173)
const previewPort = parseInt(process.env.VITE_PREVIEW_PORT || 4173)

export default defineConfig({
  plugins: [react()],
  base: '/static/',
  server: {
    port: devPort,
    proxy: {
      '/api': `http://localhost:${flaskPort}`,
      '/static/results': `http://localhost:${flaskPort}`,
      '/assertion-code': `http://localhost:${flaskPort}`,
      '/db-diff': `http://localhost:${flaskPort}`,
    }
  },
  preview: {
    port: previewPort,
  },
  build: {
    outDir: '../static',
    emptyOutDir: false,  // CRITICAL: preserve assertion_code.html and db_diff_3way.html
  }
})
