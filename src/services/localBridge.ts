// Client for the QUALIA local engine (qualia_local_bridge.py): outfit slicing, Trellis 3D,
// pattern SVGs, night shift and the live Blender link. When the studio runs inside the
// desktop window it is served by the engine itself, so every call is same-origin.
import { useEffect, useRef, useState } from 'react';

export function engineBase(): string {
  if (typeof location !== 'undefined' && /^https?:$/.test(location.protocol) && location.port === '8765') return location.origin;
  return 'http://127.0.0.1:8765';
}

export async function engine<T = any>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(engineBase() + path, init);
  const t = await r.text();
  let j: any;
  try {
    j = JSON.parse(t);
  } catch {
    j = { detail: t };
  }
  if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : r.statusText || 'request failed');
  return j as T;
}

export const postJSON = <T = any>(path: string, body: unknown) =>
  engine<T>(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

export function assetUrl(u?: string | null): string {
  if (!u) return '';
  return u.startsWith('http') ? u : engineBase() + u;
}

export interface EngineStatus {
  status: string;
  comfy: { url: string; online: boolean };
  workflows: { edit: string | null; t2i: string | null; trellis: string | null };
  trellis_workflow: string;
  blender: { connected: number; exe: string | null; state: any };
  night_shift: NightState;
  styles: Record<string, string>;
  export_dir: string;
}

export interface NightState {
  running: boolean;
  message: string;
  queued: number;
  done: number;
  failed: number;
  total: number;
}

export interface Job<R = any> {
  id: string;
  status: 'queued' | 'running' | 'done' | 'error';
  progress: number;
  message: string;
  log: string[];
  result: R | null;
  error: string | null;
}

/** Polls the engine status every 3 s. `null` means the engine is not running. */
export function useEngineStatus(): EngineStatus | null {
  const [st, setSt] = useState<EngineStatus | null>(null);
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const s = await engine<EngineStatus>('/api/v1/status');
        if (alive) setSt(s);
      } catch {
        if (alive) setSt(null);
      }
    };
    tick();
    const t = setInterval(tick, 3000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);
  return st;
}

export async function followJob<R>(id: string, onTick: (j: Job<R>) => void): Promise<Job<R>> {
  for (;;) {
    await new Promise((r) => setTimeout(r, 900));
    const j = await engine<Job<R>>('/api/v1/jobs/' + id);
    onTick(j);
    if (j.status === 'done' || j.status === 'error') return j;
  }
}

/** Live link to Blender through the engine's WebSocket; falls back to HTTP commands. */
export function useBlenderLink(onMessage?: (m: any) => void) {
  const ws = useRef<WebSocket | null>(null);
  const cb = useRef(onMessage);
  cb.current = onMessage;
  const pending = useRef<Record<string, unknown>>({});
  const timer = useRef<number | null>(null);
  useEffect(() => {
    let closed = false;
    const connect = () => {
      const url = engineBase().replace(/^http/, 'ws') + '/api/v1/blender-live';
      let s: WebSocket;
      try {
        s = new WebSocket(url);
      } catch {
        setTimeout(connect, 3000);
        return;
      }
      ws.current = s;
      s.onopen = () => s.send(JSON.stringify({ type: 'hello', role: 'ui', name: 'qualia-studio' }));
      s.onmessage = (e) => {
        try {
          cb.current?.(JSON.parse(e.data));
        } catch {
          /* ignore */
        }
      };
      s.onclose = () => {
        if (!closed) setTimeout(connect, 2500);
      };
    };
    connect();
    return () => {
      closed = true;
      ws.current?.close();
    };
  }, []);
  const send = (m: Record<string, unknown>) => {
    if (ws.current && ws.current.readyState === 1) ws.current.send(JSON.stringify(m));
    else void postJSON('/api/v1/blender/command', m).catch(() => undefined);
  };
  /** Coalesces rapid slider moves into one message every ~70 ms. */
  const sendParam = (name: string, value: unknown) => {
    pending.current[name] = value;
    if (timer.current) return;
    timer.current = window.setTimeout(() => {
      timer.current = null;
      const v = pending.current;
      pending.current = {};
      send({ type: 'set_params', values: v });
    }, 70);
  };
  return { send, sendParam };
}
