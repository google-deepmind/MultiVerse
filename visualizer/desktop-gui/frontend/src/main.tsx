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

import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './index.css'
import { initTimeOverride } from './timeOverride'
import { installSnapshotReadBackend } from './snapshotReadBackend'

// Patch Date before React renders so every component sees the overridden time.
installSnapshotReadBackend().then(initTimeOverride).then(() => {
  ReactDOM.createRoot(document.getElementById('root')!).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  )
}).catch((error) => {
  const root = document.getElementById('root')!
  root.setAttribute('role', 'alert')
  root.textContent = `Desktop could not load: ${error instanceof Error ? error.message : String(error)}`
})
