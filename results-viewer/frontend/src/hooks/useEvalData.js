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

import { useState, useEffect, useCallback } from 'react';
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
  // run name -> {seconds, cases}: the time a running evaluation needs for its
  // cases left, estimated by the server at each load.
  const [timeLeft, setTimeLeft] = useState({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // The state of the Refresh button: a load that is going, why the last one
  // failed, when the results on the page were loaded, and a number that
  // changes with every load.
  const [refreshing, setRefreshing] = useState(false);
  const [refreshError, setRefreshError] = useState(null);
  const [loadedAt, setLoadedAt] = useState(null);
  const [dataVersion, setDataVersion] = useState(0);

  // The server reads the result files again for every request, so loading
  // again shows the cases that an evaluation has finished since.
  const load = useCallback(async () => {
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
    setTimeLeft(payload.time_left || {});
    setError(null);
    setLoadedAt(new Date());
    setDataVersion(version => version + 1);
  }, []);

  useEffect(() => {
    load()
      .catch(e => {
        console.error(e);
        setError(e.message);
      })
      .finally(() => setLoading(false));
  }, [load]);

  // Loads the results again without loading the page again, so the filters,
  // the search and the open case stay. The page keeps what it shows until the
  // new results are there, and keeps it when they cannot be loaded.
  const refresh = useCallback(async () => {
    setRefreshing(true);
    setRefreshError(null);
    try {
      await load();
    } catch (e) {
      console.error(e);
      setRefreshError(e.message);
    } finally {
      setRefreshing(false);
    }
  }, [load]);

  return { allData, setAllData, csvData, evalName, evalNames, modelsMeta, evalsMeta, defaultVerifierModel, notStartedRuns, timeLeft, loading, error, refresh, refreshing, refreshError, loadedAt, dataVersion };
}
