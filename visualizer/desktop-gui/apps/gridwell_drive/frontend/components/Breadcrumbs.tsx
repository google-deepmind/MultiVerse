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

import type { Breadcrumb } from './types'

interface BreadcrumbsProps {
  breadcrumbs: Breadcrumb[]
  onNavigate: (index: number) => void
}

export function Breadcrumbs({ breadcrumbs, onNavigate }: BreadcrumbsProps) {
  if (breadcrumbs.length === 0) return null
  return (
    <div className="mb-4 flex items-center space-x-2 text-sm">
      {breadcrumbs.map((crumb, index) => (
        <div key={index} className="flex items-center">
          {index > 0 && (
            <svg className="w-4 h-4 text-[#5f6368] mx-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
            </svg>
          )}
          <button
            onClick={() => onNavigate(index)}
            className={`px-2 py-1 rounded hover:bg-[#F0FDFA] transition-colors ${
              index === breadcrumbs.length - 1
                ? 'text-[#202124] font-medium'
                : 'text-[#5f6368] hover:text-[#202124]'
            }`}
          >
            {crumb.name}
          </button>
        </div>
      ))}
    </div>
  )
}
