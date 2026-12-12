// Where the QUALIA local engine (qualia_local_bridge.py) lives.
// Its fixed slot in the ecosystem port map is 127.0.0.1:8717, and /svc/factory behind the cloud gateway.
// 8765 is the retired address: several apps used to collide on it.
export const ENGINE_PORT = '8717';
export const LEGACY_ENGINE_PORT = '8765';
export const CLOUD_PREFIX = '/svc/factory';
export const BROKER_LOCAL = 'http://127.0.0.1:8700';

const isHttp = () => typeof location !== 'undefined' && /^https?:$/.test(location.protocol);
const underCloudPrefix = () => isHttp() && (location.pathname === CLOUD_PREFIX || location.pathname.startsWith(CLOUD_PREFIX + '/'));

/** True when the studio page itself is served by the engine (desktop window, local engine, or cloud gateway). */
export function servedByEngine(): boolean {
  return isHttp() && (location.port === ENGINE_PORT || underCloudPrefix());
}

export function engineBase(): string {
  if (isHttp() && location.port === ENGINE_PORT) return location.origin;
  if (underCloudPrefix()) return location.origin + CLOUD_PREFIX;
  return `http://127.0.0.1:${ENGINE_PORT}`;
}

/** Saved settings that still point at the retired loopback port are moved to the new one. */
export function migrateLegacyUrl(url: string): string {
  return url.replace(new RegExp(`^(https?://(?:127\\.0\\.0\\.1|localhost)):${LEGACY_ENGINE_PORT}(?=/|$)`), `$1:${ENGINE_PORT}`);
}
