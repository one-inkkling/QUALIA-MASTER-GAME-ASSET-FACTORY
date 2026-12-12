import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { importLegacyProject } from './services/legacyProject';
import './styles.css';

// The project must be in place before the store module loads and hydrates, so App is imported afterwards.
void importLegacyProject().then(async () => {
  const { default: App } = await import('./App');
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
});

if (import.meta.env.DEV) {
  // debugging/automation hook (dev server only)
  void Promise.all([import('./store/store'), import('./lib/pipeline')]).then(([s, p]) => {
    (window as unknown as Record<string, unknown>).__qualia = { useStore: s.useStore, runWorkAll: p.runWorkAll };
  });
}
