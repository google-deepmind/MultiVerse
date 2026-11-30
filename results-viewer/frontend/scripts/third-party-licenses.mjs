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

// Writes ../static/THIRD_PARTY_LICENSES.txt: the license of every package
// that the production bundle in ../static/assets is built from. It runs as
// the last step of `npm run build`.

import { readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const lock = JSON.parse(readFileSync(join(root, "package-lock.json"), "utf8"));

const sections = [];
for (const [path, entry] of Object.entries(lock.packages).sort()) {
  // The root package and build-time tools are not part of the bundle.
  if (path === "" || entry.dev) continue;
  const directory = join(root, path);
  const manifest = JSON.parse(
    readFileSync(join(directory, "package.json"), "utf8"),
  );
  const licenseFile = readdirSync(directory)
    .sort()
    .find((name) => /^licen[cs]e(\.(md|txt))?$/i.test(name));
  if (!licenseFile) {
    throw new Error(`${manifest.name} ships no license file`);
  }
  const text = readFileSync(join(directory, licenseFile), "utf8").trim();
  sections.push(
    `${manifest.name} ${manifest.version} (${manifest.license})\n\n${text}\n`,
  );
}

const separator = `\n${"-".repeat(72)}\n\n`;
const header =
  "Third-party software in assets/index-*.js, with the license of each " +
  "package.\n";
writeFileSync(
  join(root, "..", "static", "THIRD_PARTY_LICENSES.txt"),
  header + separator + sections.join(separator),
);
console.log(`THIRD_PARTY_LICENSES.txt: ${sections.length} packages`);
