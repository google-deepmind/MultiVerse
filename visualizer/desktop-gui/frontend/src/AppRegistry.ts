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

import type { ComponentType, ReactNode } from 'react'

export interface AppManifest {
  id: string
  name: string
  icon: string
  iconBackground?: string  // CSS gradient or color for the dock icon background
  description?: string
  backendService: string
  badge?: number  // Badge count to display on dock icon
  defaultWindow?: {
    width: number
    height: number
  }
}

export interface LoadedApp extends AppManifest {
  component: ComponentType<AppProps>
}

export interface OpenWindowConfig {
  id: string
  title: string
  content: ReactNode
  width?: number
  height?: number
}

export interface AppProps {
  onClose: () => void
  setRefreshHandler?: (handler: (() => void) | null) => void  // Register refresh button click handler
  openWindow?: (config: OpenWindowConfig) => void  // Open a new window with custom content
  // Note: Admin functionality is handled by Desktop.tsx, not individual apps
}

// App module loaders - dynamically import app components
// This map is populated by the discovery mechanism
const appLoaders: Record<string, () => Promise<{ default: ComponentType<AppProps> }>> = {}

// Register app loaders from gui/apps/*/frontend
// Uses Vite's import.meta.glob for dynamic discovery
const appModules = import.meta.glob<{ default: ComponentType<AppProps> }>(
  '../../apps/*/frontend/App.tsx'
)

const manifestModules = import.meta.glob<AppManifest>(
  '../../apps/*/frontend/manifest.json',
  { eager: true, import: 'default' }
)

export class AppRegistry {
  private static instance: AppRegistry
  private apps: Map<string, AppManifest> = new Map()
  private loadedComponents: Map<string, ComponentType<AppProps>> = new Map()

  private constructor() {}

  static getInstance(): AppRegistry {
    if (!AppRegistry.instance) {
      AppRegistry.instance = new AppRegistry()
    }
    return AppRegistry.instance
  }

  async discoverApps(): Promise<void> {
    console.log('Manifest modules:', Object.keys(manifestModules))
    console.log('App modules:', Object.keys(appModules))

    // Load manifests from all apps
    for (const [path, manifest] of Object.entries(manifestModules)) {
      if (manifest && manifest.id) {
        // Initialize badge from localStorage for notifications app
        let appManifest = manifest
        if (manifest.id === 'notifications') {
          const storedBadge = localStorage.getItem('notifications_badge')
          if (storedBadge) {
            const badgeCount = parseInt(storedBadge, 10)
            appManifest = { ...manifest, badge: badgeCount }
            console.log('[AppRegistry] Loaded badge from localStorage:', badgeCount)
          }
        }

        this.apps.set(manifest.id, appManifest)

        // Register the corresponding app loader
        const appPath = path.replace('manifest.json', 'App.tsx')
        if (appModules[appPath]) {
          appLoaders[manifest.id] = appModules[appPath]
        }
      }
    }

    console.log(`Discovered ${this.apps.size} apps:`, Array.from(this.apps.keys()))
  }

  getApps(): AppManifest[] {
    return Array.from(this.apps.values())
  }

  getApp(id: string): AppManifest | undefined {
    return this.apps.get(id)
  }

  async loadAppComponent(id: string): Promise<ComponentType<AppProps> | null> {
    // Return cached component if already loaded
    if (this.loadedComponents.has(id)) {
      return this.loadedComponents.get(id)!
    }

    // Load the component
    const loader = appLoaders[id]
    if (!loader) {
      console.error(`No loader found for app: ${id}`)
      return null
    }

    try {
      const module = await loader()
      const component = module.default
      this.loadedComponents.set(id, component)
      return component
    } catch (error) {
      console.error(`Failed to load app component: ${id}`, error)
      return null
    }
  }

  setBadge(id: string, count: number | undefined): void {
    const app = this.apps.get(id)
    if (app) {
      app.badge = count
      this.apps.set(id, { ...app })
    }
  }
}