#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Generate a single OpenClaw skill for MultiVerse API access.

Creates one skill that teaches the agent the discover → inspect → call workflow.
The selected mode uses either a complete audited toolset catalog or a bounded
exact-tool record before POSTing the actual tool call.

Discovery/inspect calls are NOT logged in the call_log (autorater won't see them).
Only actual tool calls (step 3) are logged for evaluation.

Usage:
    python multiverse/harnesses/openclaw/generate_skills.py --harness-url http://localhost:7018 --output /tmp/openclaw-skills
"""

import argparse
import os
import textwrap


def generate_skill_md(
    harness_url: str, discovery_mode: str = "exact-tool"
) -> str:
  """Generate SKILL.md for the MultiVerse API skill."""
  if discovery_mode == "whole-toolset":
    detail_heading = "Get toolset details"
    detail_explanation = (
        "Once you know which API you need, retrieve that toolset's complete"
        " catalog of tool descriptions and parameter schemas:"
    )
    detail_path = "/discover/<toolset>"
    detail_example = "/discover/contacts"
    detail_result = (
        "This returns every tool in that toolset, including each tool's name,"
        " description, endpoint, and complete parameter schema (types,"
        " required fields, and descriptions). Fetch a toolset once and reuse"
        " that catalog."
    )
    repeat_guidance = "fetch each relevant toolset catalog at most once."
  elif discovery_mode == "exact-tool":
    detail_heading = "Get exact tool details"
    detail_explanation = (
        "The first response lists every tool name. Once you choose a tool,"
        " inspect its exact description and parameter schema:"
    )
    detail_path = "/discover/<toolset>/<tool_name>"
    detail_example = "/discover/contacts/list_contacts"
    detail_result = (
        "This returns that tool's name, description, endpoint, and complete"
        " parameter schema (types, required fields, and descriptions)."
        " Inspect only the tools you need."
    )
    repeat_guidance = "inspect only the exact tools you need."
  else:
    raise ValueError(f"unsupported OpenClaw discovery mode: {discovery_mode}")

  return textwrap.dedent(f"""\
---
name: multiverse
description: Access MultiVerse APIs to manage emails, contacts, calendars, files, notes, reminders, and more.
---

# MultiVerse APIs

You have access to a set of MultiVerse APIs via HTTP. Use these APIs to complete user requests.

## Base URL

All requests go to: `{harness_url}`

## Workflow

### Step 1: Discover available APIs

```bash
curl -s {harness_url}/discover
```

This returns a list of available API toolsets (e.g., gridwell_mail, contacts, gridwell_drive, gridwell_calendar, notes_and_lists, slick, etc.) and the tools in each.

### Step 2: {detail_heading}

{detail_explanation}

```bash
curl -s {harness_url}{detail_path}
```

For example:
```bash
curl -s {harness_url}{detail_example}
```

{detail_result}

### Step 3: Call a tool

Execute a tool by POSTing JSON to its endpoint:

```bash
curl -s -X POST {harness_url}/<toolset>/<tool_name> \\
  -H "Content-Type: application/json" \\
  -d '<json_arguments>'
```

For example:
```bash
curl -s -X POST {harness_url}/contacts/list_contacts \\
  -H "Content-Type: application/json" \\
  -d '{{}}'
```

### Response format

Tool calls return:
```json
{{"status": "success", "result": ...}}
```

On error (HTTP 500):
```json
{{"detail": "error message"}}
```

## Important

- Always discover tools first before guessing endpoint names or parameters.
- Use the parameter schemas from step 2 to construct the correct JSON body.
- Only include parameters you need. Omit optional parameters if not relevant.
- Do NOT repeat discovery calls you already made. Call `/discover` once, then
  {repeat_guidance}

## File handoff

MultiVerse file-upload arguments can read files only from the per-task scratch
directory `/tmp/multiverse-agent-files`. This is different from your normal
shell working directory.

- Create any file you intend to upload inside that directory.
- Pass its absolute scratch path to arguments such as `file_path`,
  `media_path`, `file`, or `media_body.filePath`.
- Files downloaded by MultiVerse into the current directory are placed in this
  same scratch directory and may be passed to a later MultiVerse call.
- Paths outside this directory and path traversal are rejected.

For example:
```bash
printf '%s\n' 'status report' > /tmp/multiverse-agent-files/report.txt
curl -s -X POST {harness_url}/slick/upload_file \
  -H "Content-Type: application/json" \
  -d '{{"file_path":"/tmp/multiverse-agent-files/report.txt"}}'
```
""")


def main():
  parser = argparse.ArgumentParser(
      description="Generate OpenClaw skill for MultiVerse"
  )
  parser.add_argument(
      "--harness-url",
      default="http://localhost:7018",
      help="Harness server REST URL",
  )
  parser.add_argument(
      "--output",
      default="/tmp/openclaw-skills",
      help="Output directory for skills",
  )
  parser.add_argument(
      "--discovery-mode",
      choices=("exact-tool", "whole-toolset"),
      default="exact-tool",
      help="Schema-discovery workflow advertised to OpenClaw",
  )
  args = parser.parse_args()

  skill_dir = os.path.join(args.output, "multiverse")
  os.makedirs(skill_dir, exist_ok=True)

  skill_md = generate_skill_md(args.harness_url, args.discovery_mode)
  skill_path = os.path.join(skill_dir, "SKILL.md")
  with open(skill_path, "w") as f:
    f.write(skill_md)

  print(f"Generated skill: {skill_path}")


if __name__ == "__main__":
  main()
