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

import React, { useState, useRef, useEffect, useLayoutEffect } from 'react';
import Icon from './Icon.jsx';

export default function DropdownFilter({ id, label, items, activeItems, onToggle }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  const panelRef = useRef(null);
  const [panelPosition, setPanelPosition] = useState({});
  const count = activeItems ? activeItems.size : 0;

  // Keep long menus reachable on small screens and near the viewport edges.
  useLayoutEffect(() => {
    if (!open) return;
    function positionPanel() {
      const rect = ref.current.getBoundingClientRect();
      const width = window.innerWidth <= 760 ? window.innerWidth - 32 : 260;
      const desiredHeight = Math.min(panelRef.current.scrollHeight, 360);
      const below = window.innerHeight - rect.bottom - 14;
      const above = rect.top - 14;
      const opensAbove = below < Math.min(desiredHeight, 200) && above > below;
      const maxHeight = Math.max(0, Math.min(360, opensAbove ? above : below));
      setPanelPosition({
        position: 'fixed',
        left: Math.max(16, Math.min(rect.left, window.innerWidth - width - 16)),
        top: opensAbove ? rect.top - Math.min(desiredHeight, maxHeight) - 6 : rect.bottom + 6,
        width,
        maxWidth: width,
        maxHeight,
        right: 'auto',
        margin: 0,
      });
    }
    positionPanel();
    window.addEventListener('resize', positionPanel);
    window.addEventListener('scroll', positionPanel, true);
    return () => {
      window.removeEventListener('resize', positionPanel);
      window.removeEventListener('scroll', positionPanel, true);
    };
  }, [open, items.length]);

  // Close on click outside
  useEffect(() => {
    if (!open) return;
    function onMouseDown(e) {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    }
    document.addEventListener('mousedown', onMouseDown);
    return () => document.removeEventListener('mousedown', onMouseDown);
  }, [open]);

  // Close on Escape
  useEffect(() => {
    if (!open) return;
    function onKey(e) { if (e.key === 'Escape') setOpen(false); }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open]);

  return (
    <div className={`dropdown-filter${open ? ' is-open' : ''}`} ref={ref} id={id}>
      <button
        className={`dropdown-filter-btn outline secondary${count > 0 ? ' has-active' : ''}`}
        onClick={() => setOpen(o => !o)}
        aria-expanded={open}
        aria-controls={`${id}-options`}
      >
        {label}
        {count > 0 && <span className="filter-badge">{count}</span>}
        <Icon name="chevron" className="dropdown-arrow" />
      </button>
      {open && (
        <div className="dropdown-filter-panel" ref={panelRef} id={`${id}-options`} role="group" aria-label={`${label} filters`} style={panelPosition}>
          {items.map(item => (
            <label
              key={item.key}
              className={`dropdown-filter-item${item.disabled ? ' disabled' : ''}`}
              title={item.tooltip || undefined}
            >
              <input
                type="checkbox"
                checked={activeItems ? activeItems.has(item.key) : false}
                onChange={() => !item.disabled && onToggle(item.key)}
                disabled={item.disabled}
              />
              <span>{item.label}</span>
            </label>
          ))}
        </div>
      )}
    </div>
  );
}
