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

// Type definitions for Notifications App

export interface MessageSender {
  type: 'user' | 'group'
  name: string
}

export interface MessageNotification {
  sender_name: string
  content: string
  content_type: 'text' | 'image' | 'audio' | 'video'
  date: string
  time_of_day: string
}

export interface BundledNotification {
  key: string
  localized_app_name: string
  app_package_name: string
  sender: MessageSender
  message_count: number
  message_notifications: MessageNotification[]
  supported_actions: string[]
  sender_id: string
}

export interface NotificationsResponse {
  bundled_message_notifications: BundledNotification[]
  total_message_count: number
  status_code: string
  is_permission_denied: boolean
  action_card_content_passthrough?: string | null
  card_id?: string | null
  skip_reply_disclaimer?: boolean | null
}

export interface ReplyResponse {
  action_card_content_passthrough: string
  card_id?: string | null
  emitted_action_count: number
}
