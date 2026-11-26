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

import { useEffect, useRef } from 'react'
import { AppRegistry } from '../AppRegistry'

/**
 * Hook for apps to set their badge count on the dock icon
 * @param appId - The app ID from manifest
 * @param count - The badge count (undefined or 0 to hide badge)
 */
export function useBadge(appId: string, count: number | undefined) {
  const prevCountRef = useRef<number | undefined>(undefined)

  useEffect(() => {
    // Only update if count has changed
    if (prevCountRef.current !== count) {
      const registry = AppRegistry.getInstance()
      registry.setBadge(appId, count)
      prevCountRef.current = count

      // Dispatch custom event to notify Desktop to re-render
      window.dispatchEvent(new CustomEvent('app-badge-updated', {
        detail: { appId, count }
      }))
    }
  }, [appId, count])
}
