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

import { useState, useEffect } from 'react';
import { API_BASE } from '../constants.js';

export function useEvalData() {
  const [allData, setAllData] = useState([]);
  const [csvData, setCsvData] = useState({});
  const [evalName, setEvalName] = useState('');
  const [evalNames, setEvalNames] = useState([]);
  const [modelsMeta, setModelsMeta] = useState({});
  const [evalsMeta, setEvalsMeta] = useState({});
  const [defaultVerifierModel, setDefaultVerifierModel] = useState(null);
  const [notStartedRuns, setNotStartedRuns] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    async function init() {
      try {
        const res = await fetch(`${API_BASE}/data`);
        const payload = await res.json();
        if (!res.ok || !Array.isArray(payload.samples)) {
          throw new Error(payload.error || `Unable to load evaluation data (${res.status}).`);
        }
        setAllData(payload.samples);
        setCsvData(payload.csv_summary || {});
        setEvalName(payload.eval_name || 'Unknown Eval');
        setEvalNames(payload.eval_names || []);
        setModelsMeta(payload.models_meta || {});
        setEvalsMeta(payload.evals_meta || {});
        setDefaultVerifierModel(payload.default_verifier_model || null);
        setNotStartedRuns(payload.not_started_runs || []);
      } catch (e) {
        console.error(e);
        setError(e.message);
      } finally {
        setLoading(false);
      }
    }
    init();
  }, []);

  return { allData, setAllData, csvData, evalName, evalNames, modelsMeta, evalsMeta, defaultVerifierModel, notStartedRuns, loading, error };
}
