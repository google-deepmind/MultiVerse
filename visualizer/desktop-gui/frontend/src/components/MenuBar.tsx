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

import { useState, useEffect, useRef, useCallback } from 'react'
import { useTheme } from '../contexts/ThemeContext'
import { DATABASE_UPLOADED_EVENT } from '../App'
import brandMark from '../../../../branding/multiverse-service-orbit-mark.svg'
import brandMarkInverse from '../../../../branding/multiverse-service-orbit-mark-inverse.svg'

export function MenuBar({ readOnly = false }: { readOnly?: boolean }) {
  const [currentTime, setCurrentTime] = useState(new Date())
  const [showSettings, setShowSettings] = useState(false)
  const [uploadStatus, setUploadStatus] = useState<'idle' | 'success' | 'error'>('idle')
  const fileInputRef = useRef<HTMLInputElement>(null)
  const { theme, toggleTheme } = useTheme()
  const settingsRef = useRef<HTMLDivElement>(null)

  // Update clock every second
  useEffect(() => {
    const interval = setInterval(() => {
      setCurrentTime(new Date())
    }, 1000)
    return () => clearInterval(interval)
  }, [])

  // Close dropdowns when clicking outside
  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (settingsRef.current && !settingsRef.current.contains(e.target as Node)) {
        setShowSettings(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  // Handle database file upload
  const handleFileUpload = useCallback(async (e: React.ChangeEvent<HTMLInputElement>) => {
    if (readOnly) return
    const file = e.target.files?.[0]
    if (!file) return

    try {
      const text = await file.text()
      const databases = JSON.parse(text)

      if (typeof databases !== 'object' || Array.isArray(databases)) {
        throw new Error('JSON must be an object mapping service names to database objects')
      }

      const response = await fetch('./api/upload-databases', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: text,
      })

      if (!response.ok) {
        throw new Error(`Upload failed: ${response.statusText}`)
      }

      const result = await response.json()
      const loadedApps: string[] = result.loaded_apps || []

      if (loadedApps.length > 0) {
        // Dispatch event so App.tsx can filter the dock
        window.dispatchEvent(new CustomEvent(DATABASE_UPLOADED_EVENT, {
          detail: { loadedApps },
        }))
        setUploadStatus('success')
      } else {
        setUploadStatus('error')
      }
    } catch (err) {
      console.error('Failed to upload database:', err)
      setUploadStatus('error')
    }

    // Reset file input so the same file can be re-uploaded
    if (fileInputRef.current) {
      fileInputRef.current.value = ''
    }

    // Reset status indicator after 2 seconds
    setTimeout(() => setUploadStatus('idle'), 2000)
  }, [readOnly])

  const formatTime = (date: Date) => {
    return date.toLocaleTimeString('en-US', {
      hour: 'numeric',
      minute: '2-digit',
      hour12: true,
    })
  }

  const formatDate = (date: Date) => {
    return date.toLocaleDateString('en-US', {
      weekday: 'short',
      month: 'short',
      day: 'numeric',
    })
  }

  return (
    <div className="h-7 bg-mac-menubar backdrop-blur-xl border-b border-mac flex items-center justify-between px-4 relative z-[10000]">
      {/* Left side - MultiVerse logo and app name */}
      <div className="flex items-center gap-4">
        <img
          src={theme === 'dark' ? brandMarkInverse : brandMark}
          width={20}
          height={20}
          className="w-5 h-5 shrink-0"
          alt=""
          aria-hidden="true"
          draggable={false}
        />
        <span className="text-mac-primary font-semibold text-sm">MultiVerse Desktop</span>
        {readOnly && <span className="text-xs text-mac-secondary">Read-only</span>}
      </div>

      {/* Right side - Status icons */}
      <div className="flex items-center gap-3">
        {/* Database upload button */}
        {!readOnly && <div className="relative">
          <input
            ref={fileInputRef}
            type="file"
            accept=".json"
            className="hidden"
            onChange={handleFileUpload}
          />
          <button
            className={`p-1 rounded transition-colors ${
              uploadStatus === 'success'
                ? 'text-green-500 bg-green-500/10'
                : uploadStatus === 'error'
                ? 'text-red-500 bg-red-500/10'
                : 'hover:bg-black/10 dark:hover:bg-white/10'
            }`}
            onClick={() => fileInputRef.current?.click()}
            title="Upload Database"
          >
            <svg className="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
              <polyline points="17 8 12 3 7 8" />
              <line x1="12" y1="3" x2="12" y2="15" />
            </svg>
          </button>
        </div>}

        {/* Settings dropdown */}
        <div className="relative" ref={settingsRef}>
          <button
            className="p-1 rounded hover:bg-black/10 dark:hover:bg-white/10 transition-colors"
            onClick={() => setShowSettings(!showSettings)}
          >
            <svg className="w-4 h-4 text-mac-primary" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z" />
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
            </svg>
          </button>

          {showSettings && (
            <div
              className="absolute right-0 top-full mt-1 w-48 bg-mac-secondary rounded-lg shadow-mac border border-mac py-1"
              style={{ zIndex: 9999, pointerEvents: 'auto' }}
              onMouseDown={(e) => e.stopPropagation()}
            >
              <div className="px-3 py-2 text-xs text-mac-secondary font-medium uppercase tracking-wider">
                Appearance
              </div>
              <button
                className="w-full px-3 py-2 text-left text-sm text-mac-primary hover:bg-[var(--accent-color)] hover:text-white transition-colors flex items-center justify-between cursor-pointer"
                onClick={() => toggleTheme()}
              >
                <span>{theme === 'dark' ? 'Light Mode' : 'Dark Mode'}</span>
                <span>
                  {theme === 'dark' ? '☀️' : '🌙'}
                </span>
              </button>
              <div className="border-t border-mac my-1" />
              <div className="px-3 py-2 text-xs text-mac-secondary">
                Theme: {theme === 'dark' ? 'Dark' : 'Light'}
              </div>
            </div>
          )}
        </div>

        {/* Date and Time */}
        <div className="flex items-center gap-2 text-sm text-mac-primary">
          <span>{formatDate(currentTime)}</span>
          <span className="font-medium">{formatTime(currentTime)}</span>
        </div>
      </div>
    </div>
  )
}
