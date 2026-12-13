// ─── Global app state (zustand + IndexedDB persistence) ────────────────────
import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import type { Asset, BridgeConfig, BridgeId, BridgeState, InboxItem, Job, Tag, TagGroup } from '../types';
import { defaultTagBank, groupColor } from '../data/tagBank';
import { DEFAULT_BRIDGES, api, migrateBridgeConfig, type BridgeLogEntry } from '../services/AssetPipelineAPI';
import { PROJECT_KEY, debouncedIdbStorage } from './idbStorage';
import { nowIso, snake, uid } from '../lib/util';
import { defaultPbr } from '../lib/pbr';

export type Tab = 'pipeline' | 'concept' | 'forge' | 'weaver' | 'vault' | 'graph' | 'outfit' | 'avatar' | 'mesh' | 'bridges';

export interface Toast {
  id: string;
  text: string;
  kind: 'info' | 'ok' | 'warn' | 'err';
}

interface State {
  assets: Asset[];
  inbox: InboxItem[];
  tags: Tag[];
  jobs: Job[];
  bridges: BridgeConfig;
  bridgeState: Record<BridgeId, BridgeState>;
  bridgeLog: BridgeLogEntry[];
  selectedId: string | null;
  tab: Tab;
  toasts: Toast[];
  running: boolean;
  hydrated: boolean;
  seeded: boolean;
  /** Image handed from the sketch canvas / reference board to the extruder */
  transferImage: string | null;

  setTab: (t: Tab) => void;
  select: (id: string | null) => void;
  toast: (text: string, kind?: Toast['kind']) => void;
  dismissToast: (id: string) => void;

  addInbox: (item: Omit<InboxItem, 'id' | 'status' | 'createdAt'>) => string;
  updateInbox: (id: string, patch: Partial<InboxItem>) => void;
  removeInbox: (id: string) => void;
  clearDoneInbox: () => void;

  upsertAsset: (a: Asset) => void;
  updateAsset: (id: string, patch: Partial<Asset> | ((a: Asset) => Partial<Asset>)) => void;
  removeAsset: (id: string) => void;
  commitAsset: (id: string) => void;
  setStatus: (id: string, status: Asset['status']) => void;
  renameAssetId: (oldId: string, newId: string) => boolean;

  addTagToAsset: (assetId: string, tagUid: string) => void;
  removeTagFromAsset: (assetId: string, tagUid: string) => void;
  addTag: (key: string, group: TagGroup, description?: string, meta?: Tag['meta']) => Tag;
  renameTag: (uid: string, newKey: string) => number;
  deleteTag: (uid: string) => void;

  upsertJob: (j: Job) => void;
  clearJobs: () => void;
  setRunning: (r: boolean) => void;

  setBridges: (b: Partial<BridgeConfig>) => void;
  setBridgeState: (id: BridgeId, s: BridgeState) => void;
  pushBridgeLog: (e: BridgeLogEntry) => void;

  setTransferImage: (img: string | null) => void;
  markSeeded: () => void;
  resetProject: () => void;
}

export const useStore = create<State>()(
  persist(
    (set, get) => ({
      assets: [],
      inbox: [],
      tags: defaultTagBank(),
      jobs: [],
      bridges: DEFAULT_BRIDGES,
      bridgeState: { comfy: 'unknown', unreal: 'unknown', llm: 'unknown', compiler: 'unknown' },
      bridgeLog: [],
      selectedId: null,
      tab: 'pipeline',
      toasts: [],
      running: false,
      hydrated: false,
      seeded: false,
      transferImage: null,

      setTab: (tab) => set({ tab }),
      select: (selectedId) => set({ selectedId }),
      toast: (text, kind = 'info') => {
        const id = uid('t');
        set((s) => ({ toasts: [...s.toasts.slice(-4), { id, text, kind }] }));
        setTimeout(() => get().dismissToast(id), 4200);
      },
      dismissToast: (id) => set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) })),

      addInbox: (item) => {
        const id = uid('inbox');
        set((s) => ({ inbox: [...s.inbox, { ...item, id, status: 'queued', createdAt: nowIso() }] }));
        return id;
      },
      updateInbox: (id, patch) => set((s) => ({ inbox: s.inbox.map((i) => (i.id === id ? { ...i, ...patch } : i)) })),
      removeInbox: (id) => set((s) => ({ inbox: s.inbox.filter((i) => i.id !== id) })),
      clearDoneInbox: () => set((s) => ({ inbox: s.inbox.filter((i) => i.status !== 'done') })),

      upsertAsset: (a) =>
        set((s) => {
          const exists = s.assets.some((x) => x.id === a.id);
          return { assets: exists ? s.assets.map((x) => (x.id === a.id ? a : x)) : [...s.assets, a] };
        }),
      updateAsset: (id, patch) =>
        set((s) => ({
          assets: s.assets.map((a) => {
            if (a.id !== id) return a;
            const p = typeof patch === 'function' ? patch(a) : patch;
            return { ...a, ...p, updatedAt: nowIso() };
          }),
        })),
      removeAsset: (id) => set((s) => ({ assets: s.assets.filter((a) => a.id !== id), selectedId: s.selectedId === id ? null : s.selectedId })),
      commitAsset: (id) => {
        get().updateAsset(id, (a) => ({ status: 'Engine_Committed', version: a.version + 1, log: [...a.log, `${nowIso()} committed to Game DB (v${a.version + 1})`] }));
        get().toast(`Committed ${id} to Game DB`, 'ok');
      },
      setStatus: (id, status) => get().updateAsset(id, (a) => ({ status, log: [...a.log, `${nowIso()} status → ${status}`] })),
      renameAssetId: (oldId, newIdRaw) => {
        const newId = snake(newIdRaw);
        if (!newId || get().assets.some((a) => a.id === newId)) return false;
        set((s) => ({
          assets: s.assets.map((a) => (a.id === oldId ? { ...a, id: newId, updatedAt: nowIso(), log: [...a.log, `${nowIso()} renamed from ${oldId}`] } : a)),
          selectedId: s.selectedId === oldId ? newId : s.selectedId,
        }));
        return true;
      },

      addTagToAsset: (assetId, tagUid) => {
        const a = get().assets.find((x) => x.id === assetId);
        const t = get().tags.find((x) => x.uid === tagUid);
        if (!a || !t || a.tags.includes(tagUid)) return;
        get().updateAsset(assetId, (x) => {
          const next: Partial<Asset> = { tags: [...x.tags, tagUid], log: [...x.log, `${nowIso()} +tag ${t.key}`] };
          // material tags re-skin the asset
          if (t.group === 'Materials' && t.meta?.preset && x.syntax && !x.pbr.sourceImage) next.pbr = { ...defaultPbr(t.meta.preset, x.pbr.seed), maps: undefined };
          if (t.group === 'Mechanical_Hooks' && x.syntax) {
            next.syntax = {
              ...x.syntax,
              hooks: [...x.syntax.hooks.filter((h) => h.tagUid !== tagUid), { tagUid, trigger: t.meta?.trigger ?? 'on_hit', chance: t.meta?.chance ?? 1, magnitude: t.meta?.magnitude ?? 10, duration_s: t.meta?.duration_s ?? 5 }],
            };
          }
          if (x.status === 'Engine_Committed') next.status = 'In_Staging';
          return next;
        });
      },
      removeTagFromAsset: (assetId, tagUid) =>
        get().updateAsset(assetId, (x) => ({
          tags: x.tags.filter((t) => t !== tagUid),
          syntax: x.syntax ? { ...x.syntax, hooks: x.syntax.hooks.filter((h) => h.tagUid !== tagUid) } : x.syntax,
          log: [...x.log, `${nowIso()} -tag ${get().tags.find((t) => t.uid === tagUid)?.key ?? tagUid}`],
        })),
      addTag: (keyRaw, group, description = '', meta) => {
        const key = snake(keyRaw);
        const existing = get().tags.find((t) => t.key === key);
        if (existing) return existing;
        const t: Tag = { uid: uid('tag'), key, group, color: groupColor(group), description: description || key.replace(/_/g, ' '), aliases: [], meta };
        set((s) => ({ tags: [...s.tags, t] }));
        return t;
      },
      renameTag: (tagUid, newKeyRaw) => {
        const newKey = snake(newKeyRaw);
        const tag = get().tags.find((t) => t.uid === tagUid);
        if (!tag || !newKey || newKey === tag.key) return 0;
        if (get().tags.some((t) => t.key === newKey && t.uid !== tagUid)) {
          get().toast(`Tag key "${newKey}" already exists`, 'warn');
          return 0;
        }
        const oldKey = tag.key;
        const re = new RegExp(`\\b${oldKey.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`, 'g');
        let touched = 0;
        set((s) => ({
          tags: s.tags.map((t) => (t.uid === tagUid ? { ...t, key: newKey, aliases: [...new Set([...t.aliases, oldKey])] } : t)),
          assets: s.assets.map((a) => {
            const linked = a.tags.includes(tagUid);
            const replaceStr = (v?: string) => (v ? v.replace(re, newKey) : v);
            const syntax = a.syntax
              ? { ...a.syntax, flavor_text: replaceStr(a.syntax.flavor_text)!, lore: a.syntax.lore.map((l) => ({ ...l, node: l.node === oldKey ? newKey : l.node, text: replaceStr(l.text)! })) }
              : a.syntax;
            const changed = linked || JSON.stringify(syntax) !== JSON.stringify(a.syntax) || (a.overrides.flavor_text ?? '').match(re);
            if (!changed) return a;
            touched++;
            return {
              ...a,
              syntax,
              overrides: { ...a.overrides, flavor_text: replaceStr(a.overrides.flavor_text) },
              updatedAt: nowIso(),
              log: [...a.log, `${nowIso()} alias ${oldKey} → ${newKey}`],
            };
          }),
        }));
        get().toast(`Global alias: ${oldKey} → ${newKey} (${touched} assets updated)`, 'ok');
        return touched;
      },
      deleteTag: (tagUid) =>
        set((s) => ({ tags: s.tags.filter((t) => t.uid !== tagUid), assets: s.assets.map((a) => (a.tags.includes(tagUid) ? { ...a, tags: a.tags.filter((t) => t !== tagUid) } : a)) })),

      upsertJob: (j) =>
        set((s) => {
          const exists = s.jobs.some((x) => x.id === j.id);
          return { jobs: exists ? s.jobs.map((x) => (x.id === j.id ? j : x)) : [...s.jobs, j].slice(-60) };
        }),
      clearJobs: () => set((s) => ({ jobs: s.jobs.filter((j) => j.stage !== 'done' && j.stage !== 'error') })),
      setRunning: (running) => set({ running }),

      setBridges: (b) => {
        const bridges = { ...get().bridges, ...b };
        api.setConfig(bridges);
        set({ bridges });
      },
      setBridgeState: (id, st) => set((s) => ({ bridgeState: { ...s.bridgeState, [id]: st } })),
      pushBridgeLog: (e) => set((s) => ({ bridgeLog: [...s.bridgeLog.slice(-99), e] })),

      setTransferImage: (transferImage) => set({ transferImage }),
      markSeeded: () => set({ seeded: true }),
      resetProject: () => set({ assets: [], inbox: [], jobs: [], tags: defaultTagBank(), seeded: false, selectedId: null }),
    }),
    {
      name: PROJECT_KEY,
      storage: debouncedIdbStorage<Partial<State>>(1200),
      partialize: (s) => ({ assets: s.assets, inbox: s.inbox, tags: s.tags, bridges: s.bridges, jobs: s.jobs.slice(-30), seeded: s.seeded }),
      onRehydrateStorage: () => (state) => {
        const patch: Partial<State> = { hydrated: true };
        if (state) {
          const bridges = migrateBridgeConfig({ ...DEFAULT_BRIDGES, ...state.bridges });
          api.setConfig(bridges);
          patch.bridges = bridges;
          // any items interrupted mid-run go back to the queue
          patch.inbox = state.inbox.map((i) => (i.status === 'processing' ? { ...i, status: 'queued' as const } : i));
          patch.jobs = state.jobs.map((j) => (j.stage === 'done' || j.stage === 'error' ? j : { ...j, stage: 'error' as const, error: 'Interrupted by reload' }));
        }
        setTimeout(() => useStore.setState(patch), 0);
      },
    },
  ),
);

api.onLog((e) => useStore.getState().pushBridgeLog(e));
