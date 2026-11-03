import { useState } from 'react';
import { ReferenceBoard } from './ReferenceBoard';
import { SketchCanvas } from './SketchCanvas';

export function ConceptStudio() {
  const [mode, setMode] = useState<'board' | 'sketch'>('board');
  return (
    <div className="concept-studio">
      <div className="subtabs">
        <button className={`subtab ${mode === 'board' ? 'active' : ''}`} onClick={() => setMode('board')}>
          Reference Board + Box-Sheet Auto-Slicer
        </button>
        <button className={`subtab ${mode === 'sketch' ? 'active' : ''}`} onClick={() => setMode('sketch')}>
          Fast Concept Drawing Canvas
        </button>
      </div>
      {/* both stay mounted so work isn't lost when switching */}
      <div style={{ display: mode === 'board' ? 'contents' : 'none' }}>
        <ReferenceBoard />
      </div>
      <div style={{ display: mode === 'sketch' ? 'contents' : 'none' }}>
        <SketchCanvas />
      </div>
    </div>
  );
}
