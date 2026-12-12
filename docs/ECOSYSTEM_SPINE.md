# Ecosystem spine: Coordinator & App Broker (Wave 1)

This is Wave 1 of the *Master Ecosystem Production & Cloud Execution Dossier*: the central spine every other app plugs into,
the zero-collision port map, and the cloud stack. It lives in this repository because this is the only one of the
dossier's systems with code here; the broker itself carries no QUALIA branding (brand rule, dossier §1).

![Broker dashboard](broker_dashboard.png)

## What runs where

| Piece | Local | Cloud | Code |
|---|---|---|---|
| Coordinator & App Broker | `127.0.0.1:8700` | `/svc/broker/` | `coordinator/broker_server_v2.py` |
| QUALIA Master Game Asset Factory (engine + studio) | `127.0.0.1:8717` | `/svc/factory/` | `qualia_local_bridge.py`, `studio_dist/` |
| TLS gateway | – | `https://$DOMAIN` | `deploy/Caddyfile` (generated) |

## Port map (`coordinator/port_map.json`)

The single source of truth. Local port and cloud path are locked together; the broker refuses a registration on the wrong
port (HTTP 409), and `deploy/Caddyfile` is generated from this file so they cannot drift.

| # | Port | Cloud path | System | Brand |
|---|---|---|---|---|
| 01 | 8700 | `/svc/broker` | Coordinator & App Broker v2.0 | – |
| 02 | 8701 | `/svc/capsules` | Aurora-3D Capsule & QR Forge | – |
| 03 | 8702 | `/svc/axiom` | Axiom-Node v2.0 + Blender Bridge | QUALIA |
| 04 | 8703 | `/svc/meddling` | Meddling Kids v5.0 | – |
| 05 | 8704 | `/svc/synapse` | Pro-Slate & Pro-Synapse Studio | – |
| 06 | 8705 | `/svc/trinity` | CC-Trinity Cloud Creative Suite | – |
| 07 | 8706 | `/svc/cad` | Plasticity-Maya Hybrid CAD | – |
| 08 | 8707 | `/svc/citygen` | City & Signage Architect + Mutual GeoNodes | World Seed |
| 09 | 8708 | `/svc/motion` | Polaroid-Wire Forge & MotionBricks | QUALIA |
| 10 | 8709 | `/svc/brawler` | QUALIA AR Holo-Brawler & Toy Forge | QUALIA |
| 11 | 8710 | `/svc/genome` | World Seed // Genome-Sigil Unwrapper | World Seed |
| 12 | 8711 | `/svc/relief` | 2.5D Stereoscopic Half-Print & Wearable Forge | – |
| 13 | 8712 | `/svc/soma` | Soma-Provision v1.0 | – |
| 14 | 8713 | `/svc/neuro` | Neuro-Leap Telekinesis & OS Deck | – |
| 15 | 8714 | `/svc/aegis` | Aegis-Pulse & Stratagem-Forge | – |
| 16 | 8715 | `/svc/hq` | 3D Autonomous Business HQ & Rapid Video Director | – |
| 17 | 8716 | `/svc/archdoc` | Floorplan-to-3D v4.0 & MD-Lite v3.0 | – |
| 18 | 8717 | `/svc/factory` | QUALIA Master Game Asset Factory (this repo) | QUALIA |

Ports 8700–8716 come from the dossier's table (§2). The directive text in §6 of the PDF stops after `:8708`, so the rest
were taken from the table. 8717 is the last slot of the dossier's reserved 8701–8717 block. It went to this factory, which
used to sit on the colliding 8765. Apps that are not in the map get a free port from 8718–8799 (`POST /api/v1/ports/allocate`).

## Broker features

| Feature | Where |
|---|---|
| Live topology dashboard (SVG graph, port table, bus feed, Launch/Stop) | `GET /` |
| 1.0 Hz watchdog: probes every app's health URL once a second; `offline` = never seen, `down` = was up and stopped answering | built in |
| Self-healing: apps the broker launched are restarted when they exit, or when they stop answering after a 30 s start-up grace (back-off 1 s → 60 s) | `POST /api/v1/launch/{slug}`, `--launch factory` |
| Registration + heartbeat, locked ports, persisted in SQLite (WAL) | `POST /api/v1/register` |
| Pub/sub bus with topic patterns (`*`, `factory.*`) | `WS /bus`, `POST /api/v1/publish`, `GET /api/v1/bus/recent` |
| Local ⇄ cloud replication, loop-free (`via` node list + id de-duplication) | `CLOUD_BUS_URL`, `CLOUD_BUS_TOKEN` |
| Webhook factory: a URL that publishes whatever is POSTed to it | `POST /api/v1/webhooks` → `POST /hooks/{id}` |
| MCP server (JSON-RPC 2.0, streamable HTTP, JSON responses): `list_services`, `get_route`, `launch_service`, `stop_service`, `publish`, `recent_messages`, `create_webhook`, `allocate_port` | `POST /mcp` |
| A2A agent card + `message/send` | `GET /.well-known/agent.json` (also `agent-card.json`), `POST /a2a` |
| Host-AI panel SDK for any web app (collapsible right-edge panel, bus client, command line) | `GET /sdk/broker-host-ai.js` (alias `nexus-host-ai.js`) |
| 1-click binder for legacy single-file `.html` apps: served at `/apps/{slug}/` with the panel injected (only from this computer) | `POST /api/v1/bind` |
| Plain-text commands (panel, A2A, MCP share one engine; no LLM needed): `status`, `route`, `launch`, `stop`, `publish`, `recent`, `ports` | `POST /api/v1/command` |

Add the panel to any app:

```html
<script src="http://127.0.0.1:8700/sdk/broker-host-ai.js" data-app="my-app" defer></script>
```

```js
BrokerHostAI.publish('my-app.saved', { id: 1 });
BrokerHostAI.subscribe('factory.*', (msg) => console.log(msg.topic, msg.data));
```

The factory registers itself (`slug: factory`) every 15 s and publishes `factory.job.done` / `factory.job.error` for every
finished job. When the broker is not running the factory works exactly as before.

## Moving the factory from 8765 to 8717

Handled automatically on the first start of this version:

- `qualia_bridge_config.json` with `"port": 8765` is rewritten to 8717 (only that key).
- Bridge URLs saved in the studio that point at `127.0.0.1:8765` are rewritten to 8717.
- `.blend` files whose QUALIA FORGE panel still says port 8765 connect to 8717.
- The studio project (vault, inbox, tags) is stored by the browser per address, so it would look empty at the new address.
  On the first start the engine briefly serves a one-page helper on the old address. The window opens there first, and the
  helper hands the old project to the engine and forwards to the studio on 8717, which loads it before anything else.
  Status is recorded in `legacy_port_migration.json`; the old copy is kept as `legacy_project.imported.json`.

## Run it

Windows: double-click `START_QUALIA_STUDIO.bat` (starts the broker minimized, then the studio) or `START_COORDINATOR.bat`.

Any OS:

```bash
pip install -r coordinator/requirements.txt
python coordinator/broker_server_v2.py              # dashboard on http://127.0.0.1:8700
python coordinator/broker_server_v2.py --launch factory --no-browser
python coordinator/broker_server_v2.py --selftest
python -m pytest coordinator/tests -q
```

## Cloud

```bash
cp .env.example .env        # DOMAIN, BROKER_TOKEN, GATEWAY_PASSWORD_HASH (keep the hash in single quotes)
docker compose -f docker-compose.cloud.yml up -d --build
```

- Caddy gets the TLS certificate for `DOMAIN` and routes `/svc/<slug>/` to the container `<slug>` on its locked port.
- One login (basic auth) covers everything except what machines must reach: the bus (`BROKER_TOKEN`), webhooks, the broker
  health check and the A2A cards.
- The broker's API, bus and MCP need `BROKER_TOKEN` in the cloud (`Authorization: Bearer …`, `X-Broker-Token`, or
  `?token=` for WebSockets). In the panel, type `token <value>` once.
- In the cloud the broker does not launch processes; Docker's restart policy does that.
- To mirror your PC's bus with the cloud, set on the PC (`.env` in the repo root):
  `CLOUD_BUS_URL=wss://<domain>/svc/broker/bus` and `CLOUD_BUS_TOKEN=<BROKER_TOKEN>`.
- Wave 2+ apps: add a compose service named after the slug, listening on its port. The gateway already routes it. After
  editing `port_map.json`, run `python coordinator/gen_gateway.py` (`--check` fails if the Caddyfile is stale).
- The cloud factory has no Blender and no ComfyUI inside. Set `COMFY_URL` to a ComfyUI server it can reach; without one, the
  slicer, SVG tracing, the relief-mesh 3D fallback and the studio still work.

## Not in this wave

- The other 16 systems: none of their source is in this repository yet. Their ports, paths and gateway routes are reserved.
- State lives in SQLite (WAL) on a volume. The dossier's Postgres/Redis state bus is not built; the broker-to-broker bus
  replication covers local ⇄ cloud sync for now.
- No Tauri desktop wrapper and no QR/PWA capsule exporter yet (that is system 02, Aurora-3D Capsule & QR Forge).
- Section 6 of the PDF stops after `:8708`, and the four figures did not come through (only their captions).
