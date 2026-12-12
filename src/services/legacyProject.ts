// One-time carry-over of the studio project after the engine moved from 127.0.0.1:8765 to :8717.
// Browsers keep IndexedDB per address, so the engine's migration page (served once on the old address)
// reads the old project and hands it to the engine; here the new address picks it up before the store loads.
import { engineBase, servedByEngine } from './enginePort';
import { PROJECT_KEY, idbStorage } from '../store/idbStorage';

export async function importLegacyProject(): Promise<boolean> {
  if (!servedByEngine()) return false;
  try {
    if (await idbStorage.getItem(PROJECT_KEY)) return false; // this address already has its own project
    const r = await fetch(engineBase() + '/api/v1/project/legacy');
    if (!r.ok) return false;
    const raw = await r.text();
    JSON.parse(raw); // never store something the store cannot read back
    await idbStorage.setItem(PROJECT_KEY, raw);
    if (!(await idbStorage.getItem(PROJECT_KEY))) return false;
    await fetch(engineBase() + '/api/v1/project/legacy/ack', { method: 'POST' });
    return true;
  } catch {
    return false;
  }
}
