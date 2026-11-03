import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App';
import './styles.css';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);

if (import.meta.env.DEV) {
  // debugging/automation hook (dev server only)
  void Promise.all([import('./store/store'), import('./lib/pipeline')]).then(([s, p]) => {
    (window as unknown as Record<string, unknown>).__qualia = { useStore: s.useStore, runWorkAll: p.runWorkAll };
  });
}
