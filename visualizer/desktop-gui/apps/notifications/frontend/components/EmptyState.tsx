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

import { Bell } from 'lucide-react'

export function EmptyState() {
  return (
    <div className="flex flex-col items-center justify-center py-20 px-4">
      <div className="w-24 h-24 bg-[var(--accent-color)]/10 rounded-full flex items-center justify-center mb-6">
        <Bell className="w-12 h-12 text-[var(--accent-color)]/60" />
      </div>
      <h2 className="text-2xl font-semibold text-[var(--text-primary)] mb-2">
        All Caught Up!
      </h2>
      <p className="text-[var(--text-secondary)] text-center max-w-sm">
        You have no new notifications. We'll let you know when something arrives.
      </p>
    </div>
  )
}
