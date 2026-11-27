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

import React from 'react';
import ModelColumn from './ModelColumn.jsx';
import GoldColumn from './GoldColumn.jsx';

export default function SampleDetail({ sample, visibleModels, csvData, modelsMeta, evalNames, hasMixedEvaluators, showGold }) {
  const models = Array.from(visibleModels);

  return (
    <div className="sample-detail">
      <div className="comparison-grid">
        {showGold && sample.gold && <GoldColumn gold={sample.gold} />}
        {models.map(m => {
          const modelData = sample.models[m];
          if (!modelData) return null;
          const csvMetrics = (csvData[sample.sample_id] && csvData[sample.sample_id][m]) || {};
          const meta = (modelsMeta || {})[m] || {};

          return (
            <ModelColumn
              key={m}
              modelName={m}
              modelDisplayName={meta.model_name || m}
              evalName={(evalNames || []).length > 1 ? meta.eval_name : null}
              evalNames={evalNames}
              modelData={modelData}
              csvMetrics={csvMetrics}
              sampleId={sample.sample_id}
              sample={sample}
              csvData={csvData}
              hasMixedEvaluators={hasMixedEvaluators}
            />
          );
        })}
      </div>
    </div>
  );
}
