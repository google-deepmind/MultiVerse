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

const AVATAR_PALETTE = [
  '#0A66C2',
  '#7B1FA2',
  '#2E7D32',
  '#D84315',
  '#C2185B',
  '#00838F',
  '#5D4037',
  '#EF6C00',
  '#455A64',
  '#AD1457',
  '#558B2F',
  '#B71C1C',
] as const

export function getAvatarColor(seed: string | null | undefined): string {
  if (!seed) return AVATAR_PALETTE[0]
  let hash = 5381
  for (let i = 0; i < seed.length; i++) {
    hash = ((hash << 5) + hash + seed.charCodeAt(i)) | 0
  }
  const idx = Math.abs(hash) % AVATAR_PALETTE.length
  return AVATAR_PALETTE[idx]
}
