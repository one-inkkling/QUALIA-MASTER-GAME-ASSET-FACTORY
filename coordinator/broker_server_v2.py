#!/usr/bin/env python3
"""
Coordinator & App Broker v2.0
=============================
The central spine of the ecosystem. One process on http://127.0.0.1:8700 (cloud: /svc/broker) that gives
every app a fixed, non-colliding port, watches their health once a second, restarts the ones it launched,
and links them on one message bus.

    GET  /                              live topology dashboard
    GET  /health                        broker health
    GET  /api/v1/topology               every service: port, cloud path, status, latency
    POST /api/v1/register               an app announces itself (call it again as a heartbeat)
    POST /api/v1/ports/allocate         a free port for an app that is not in the port map
    GET  /api/v1/route/{slug}           local + cloud URL of a service
    POST /api/v1/launch/{slug}          start a service the broker knows how to run (and keep it alive)
    POST /api/v1/stop/{slug}            stop a service the broker started
    POST /api/v1/publish                put a message on the bus
    GET  /api/v1/bus/recent             last bus messages
    POST /api/v1/webhooks               webhook factory: a URL that publishes whatever is POSTed to it
    POST /hooks/{id}                    the generated webhook
    POST /api/v1/bind                   1-click binder for a legacy single-file .html app
    POST /api/v1/command                plain-text command (same engine as the Host-AI panel)
    WS   /bus                           pub/sub bus (local apps, browser panels, cloud replica)
    POST /mcp                           Model Context Protocol (JSON-RPC 2.0, streamable HTTP, JSON responses)
    GET  /.well-known/agent.json        Agent2Agent card (also /.well-known/agent-card.json)
    POST /a2a                           A2A JSON-RPC: message/send
    GET  /sdk/broker-host-ai.js         collapsible right-edge Host-AI panel for any web app

Cloud sync: set CLOUD_BUS_URL=wss://<domain>/svc/broker/bus (and CLOUD_BUS_TOKEN) and this broker
mirrors its bus with the cloud broker in both directions.

Run:  python broker_server_v2.py              (dashboard opens in the browser)
      python broker_server_v2.py --no-browser
      python broker_server_v2.py --selftest
Env:  BROKER_HOST, BROKER_PORT, BROKER_TOKEN, BROKER_DATA_DIR, BROKER_PUBLIC_ORIGIN, SERVICE_HOST,
      CLOUD_BUS_URL, CLOUD_BUS_TOKEN, BROKER_MODE=cloud (in containers)
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Optional

try:
    from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
except ImportError:  # pragma: no cover - only --selftest works without the web stack
    FastAPI = None  # type: ignore

VERSION = "2.0.0"
ROOT = Path(__file__).resolve().parent
PORT_MAP_PATH = ROOT / "port_map.json"
SDK_PATH = ROOT / "sdk" / "broker-host-ai.js"
DASHBOARD_PATH = ROOT / "dashboard.html"
MCP_PROTOCOL = "2025-06-18"
WATCHDOG_HZ = 1.0
PROBE_TIMEOUT_S = 0.8
STARTUP_GRACE_S = 30.0
HUNG_AFTER_FAILS = 10


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ─────────────────────────────────────────────────────────────────────────────
# Port map
# ─────────────────────────────────────────────────────────────────────────────

def load_port_map(path: Path = PORT_MAP_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_port_map(data)
    return data


def validate_port_map(data: dict[str, Any]) -> None:
    """Raise ValueError on any collision: duplicate slug, port or cloud path, or a port outside its block."""
    lo, hi = data["reserved_range"]
    dlo, dhi = data["dynamic_range"]
    if not hi < dlo:
        raise ValueError("dynamic range overlaps the reserved range")
    seen: dict[str, set] = {"slug": set(), "port": set(), "cloud_path": set()}
    for s in data["services"]:
        for key in seen:
            if s[key] in seen[key]:
                raise ValueError(f"port map collision on {key}={s[key]!r}")
            seen[key].add(s[key])
        if not lo <= s["port"] <= hi:
            raise ValueError(f"{s['slug']}: port {s['port']} is outside the reserved range {lo}-{hi}")
        if s["port"] in data.get("legacy_ports", []):
            raise ValueError(f"{s['slug']}: port {s['port']} is a retired legacy port")
        if not re.fullmatch(r"/svc/[a-z0-9-]+", s["cloud_path"]) or s["cloud_path"] != f"/svc/{s['slug']}":
            raise ValueError(f"{s['slug']}: cloud path must be /svc/{s['slug']}")


# ─────────────────────────────────────────────────────────────────────────────
# Topic matching
# ─────────────────────────────────────────────────────────────────────────────

def topic_matches(pattern: str, topic: str) -> bool:
    """'*' matches everything, 'a.b.*' matches 'a.b' and anything below it, otherwise exact."""
    if pattern == "*" or pattern == topic:
        return True
    if pattern.endswith(".*"):
        base = pattern[:-2]
        return topic == base or topic.startswith(base + ".")
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Persistent state (SQLite, WAL)
# ─────────────────────────────────────────────────────────────────────────────

class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS registrations (slug TEXT PRIMARY KEY, data TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS webhooks (id TEXT PRIMARY KEY, topic TEXT NOT NULL, name TEXT NOT NULL, created REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS bus_log (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, ts REAL NOT NULL, topic TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS bindings (slug TEXT PRIMARY KEY, path TEXT NOT NULL, created REAL NOT NULL);
            """
        )
        self.db.commit()

    def q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self.lock:
            cur = self.db.execute(sql, args)
            rows = cur.fetchall()
            self.db.commit()
            return rows

    # registrations
    def save_registration(self, slug: str, data: dict[str, Any]) -> None:
        self.q("INSERT OR REPLACE INTO registrations VALUES (?,?,?)", (slug, json.dumps(data), time.time()))

    def registrations(self) -> dict[str, dict[str, Any]]:
        return {r[0]: json.loads(r[1]) for r in self.q("SELECT slug, data FROM registrations")}

    # bus log
    def log_message(self, msg: dict[str, Any]) -> None:
        self.q("INSERT INTO bus_log (id, ts, topic, data) VALUES (?,?,?,?)", (msg["id"], msg["ts"], msg["topic"], json.dumps(msg)))
        self.q("DELETE FROM bus_log WHERE seq <= (SELECT MAX(seq) FROM bus_log) - 2000")

    def recent(self, limit: int = 50, topic: str = "*") -> list[dict[str, Any]]:
        rows = self.q("SELECT data FROM bus_log ORDER BY seq DESC LIMIT ?", (max(1, min(limit, 2000)) * (1 if topic == "*" else 10),))
        out = [json.loads(r[0]) for r in rows]
        out = [m for m in out if topic_matches(topic, m["topic"])][:limit]
        return list(reversed(out))

    # webhooks
    def add_webhook(self, topic: str, name: str) -> dict[str, Any]:
        hid = uuid.uuid4().hex
        self.q("INSERT INTO webhooks VALUES (?,?,?,?,0)", (hid, topic, name, time.time()))
        return {"id": hid, "topic": topic, "name": name}

    def webhook(self, hid: str) -> Optional[dict[str, Any]]:
        rows = self.q("SELECT id, topic, name, created, hits FROM webhooks WHERE id=?", (hid,))
        if not rows:
            return None
        r = rows[0]
        return {"id": r[0], "topic": r[1], "name": r[2], "created": r[3], "hits": r[4]}

    def webhooks(self) -> list[dict[str, Any]]:
        return [{"id": r[0], "topic": r[1], "name": r[2], "created": r[3], "hits": r[4]}
                for r in self.q("SELECT id, topic, name, created, hits FROM webhooks ORDER BY created")]

    def hit_webhook(self, hid: str) -> None:
        self.q("UPDATE webhooks SET hits = hits + 1 WHERE id=?", (hid,))

    def delete_webhook(self, hid: str) -> bool:
        before = len(self.q("SELECT id FROM webhooks WHERE id=?", (hid,)))
        self.q("DELETE FROM webhooks WHERE id=?", (hid,))
        return before > 0

    # legacy html bindings
    def add_binding(self, slug: str, path: str) -> None:
        self.q("INSERT OR REPLACE INTO bindings VALUES (?,?,?)", (slug, path, time.time()))

    def bindings(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.q("SELECT slug, path FROM bindings")}


# ─────────────────────────────────────────────────────────────────────────────
# Bus
# ─────────────────────────────────────────────────────────────────────────────

class Bus:
    """Topic pub/sub over WebSockets. Every message has a unique id and a `via` list of broker nodes it has
    passed through, so local <-> cloud replication never loops and never delivers twice."""

    def __init__(self, node_id: str, store: Store) -> None:
        self.node_id = node_id
        self.store = store
        self.clients: dict[Any, dict[str, Any]] = {}
        self.seen: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self.listeners: list[asyncio.Queue] = []

    def make(self, topic: str, data: Any, origin: str = "broker") -> dict[str, Any]:
        return {"id": uuid.uuid4().hex, "ts": time.time(), "topic": topic, "data": data, "origin": origin, "via": []}

    async def publish(self, msg: dict[str, Any]) -> bool:
        mid = str(msg.get("id") or uuid.uuid4().hex)
        if mid in self.seen:
            return False
        self.seen[mid] = None
        while len(self.seen) > 5000:
            self.seen.popitem(last=False)
        topic = str(msg.get("topic") or "")
        if not topic:
            raise ValueError("topic is required")
        via = [str(v) for v in (msg.get("via") or [])]
        if self.node_id not in via:
            via.append(self.node_id)
        clean = {"id": mid, "ts": float(msg.get("ts") or time.time()), "topic": topic, "data": msg.get("data"),
                 "origin": str(msg.get("origin") or "unknown"), "via": via}
        self.store.log_message(clean)
        frame = json.dumps({"op": "msg", **clean})
        for ws, meta in list(self.clients.items()):
            if any(topic_matches(p, topic) for p in meta["topics"]):
                try:
                    await ws.send_text(frame)
                except Exception:
                    self.clients.pop(ws, None)
        for q in list(self.listeners):
            q.put_nowait(clean)
        return True

    def summary(self) -> dict[str, Any]:
        roles: dict[str, int] = {}
        for meta in self.clients.values():
            roles[meta["role"]] = roles.get(meta["role"], 0) + 1
        return {"clients": len(self.clients), "roles": roles, "node": self.node_id}


# ─────────────────────────────────────────────────────────────────────────────
# Registry, watchdog and supervisor
# ─────────────────────────────────────────────────────────────────────────────

async def probe_http(host: str, port: int, path: str, timeout: float = PROBE_TIMEOUT_S) -> tuple[bool, float, str]:
    """GET http://host:port/path with the standard library only. Returns (ok, latency_ms, note)."""
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        try:
            writer.write(f"GET {path} HTTP/1.0\r\nHost: {host}:{port}\r\nUser-Agent: broker-watchdog\r\n\r\n".encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        ms = (time.perf_counter() - t0) * 1000
        m = re.match(rb"HTTP/\d\.\d (\d{3})", line)
        if not m:
            return False, ms, "not an HTTP server"
        code = int(m.group(1))
        return code < 500, ms, f"HTTP {code}"
    except asyncio.TimeoutError:
        return False, (time.perf_counter() - t0) * 1000, "timeout"
    except OSError as e:
        return False, (time.perf_counter() - t0) * 1000, e.__class__.__name__


def port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


class Registry:
    def __init__(self, port_map: dict[str, Any], store: Store, bus: Bus, *, service_host: str, public_origin: str,
                 broker_port: int) -> None:
        self.map = port_map
        self.store = store
        self.bus = bus
        self.service_host = service_host
        self.public_origin = public_origin.rstrip("/")
        self.broker_port = broker_port
        self.cloud = env("BROKER_MODE") == "cloud"  # containers are started and restarted by the platform, not by the broker
        self.services: dict[str, dict[str, Any]] = {}
        self.procs: dict[str, dict[str, Any]] = {}
        for spec in port_map["services"]:
            self.services[spec["slug"]] = self._fresh(spec, mapped=True)
        for slug, reg in store.registrations().items():
            if slug not in self.services:
                self.services[slug] = self._fresh({"slug": slug, "port": reg["port"], "cloud_path": f"/svc/{slug}",
                                                   "name": reg.get("name", slug), "domain": "dynamic", "brand": "standalone"}, mapped=False)
            self.services[slug]["registration"] = reg
        self.services[self.slug_for_port(broker_port) or "broker"]["status"] = "up"

    @staticmethod
    def _fresh(spec: dict[str, Any], mapped: bool) -> dict[str, Any]:
        return {"spec": spec, "mapped": mapped, "status": "unknown", "latency_ms": None, "last_ok": None, "last_check": None,
                "fails": 0, "note": "", "registration": None, "last_seen": None}

    def slug_for_port(self, port: int) -> Optional[str]:
        for slug, s in self.services.items():
            if s["spec"]["port"] == port:
                return slug
        return None

    def health_path(self, slug: str) -> str:
        s = self.services[slug]
        reg = s["registration"] or {}
        return str(reg.get("health_path") or s["spec"].get("health_path") or "/health")

    def host_for(self, slug: str) -> str:
        return self.service_host.replace("{slug}", slug)

    def route(self, slug: str) -> dict[str, Any]:
        s = self.services.get(slug)
        if s is None:
            raise KeyError(slug)
        spec = s["spec"]
        return {"slug": slug, "port": spec["port"], "cloud_path": spec["cloud_path"],
                "local_url": f"http://127.0.0.1:{spec['port']}/",
                "cloud_url": f"{self.public_origin}{spec['cloud_path']}/" if self.public_origin else None}

    def view(self, slug: str) -> dict[str, Any]:
        s = self.services[slug]
        spec = s["spec"]
        proc = self.procs.get(slug)
        reg = s["registration"] or {}
        return {**self.route(slug), "n": spec.get("n"), "name": spec["name"], "domain": spec.get("domain", ""),
                "brand": spec.get("brand", "standalone"), "mapped": s["mapped"], "status": s["status"],
                "latency_ms": None if s["latency_ms"] is None else round(s["latency_ms"], 1), "last_ok": s["last_ok"],
                "last_check": s["last_check"], "fails": s["fails"], "note": s["note"], "registered": bool(reg),
                "capabilities": reg.get("capabilities", []), "version": reg.get("version"),
                "launchable": bool(spec.get("command")) and not self.cloud,
                "supervised": None if not proc else {"pid": proc["proc"].pid, "restarts": proc["restarts"], "alive": proc["proc"].poll() is None}}

    def topology(self) -> list[dict[str, Any]]:
        return sorted((self.view(slug) for slug in self.services), key=lambda v: (v["port"]))

    # registration ------------------------------------------------------------
    def register(self, body: dict[str, Any]) -> dict[str, Any]:
        slug = str(body.get("slug") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", slug):
            raise ValueError("slug must be lowercase letters, digits and dashes")
        port = body.get("port")
        if slug in self.services and self.services[slug]["mapped"]:
            locked = self.services[slug]["spec"]["port"]
            if port is not None and int(port) != locked:
                raise PermissionError(f"port collision: '{slug}' is locked to :{locked}, not :{port}")
            port = locked
        else:
            if port is None:
                port = self.allocate(slug)["port"]
            port = int(port)
            owner = self.slug_for_port(port)
            if owner and owner != slug:
                raise PermissionError(f"port collision: :{port} belongs to '{owner}'")
            dlo, dhi = self.map["dynamic_range"]
            if not dlo <= port <= dhi:
                raise PermissionError(f"apps outside the port map must use the dynamic range {dlo}-{dhi}")
            if slug not in self.services:
                self.services[slug] = self._fresh({"slug": slug, "port": port, "cloud_path": f"/svc/{slug}",
                                                   "name": str(body.get("name") or slug), "domain": "dynamic", "brand": "standalone"}, mapped=False)
        reg = {"slug": slug, "port": port, "name": str(body.get("name") or self.services[slug]["spec"]["name"]),
               "version": body.get("version"), "pid": body.get("pid"), "health_path": body.get("health_path"),
               "capabilities": [str(c) for c in (body.get("capabilities") or [])][:64],
               "agent_card": body.get("agent_card") if isinstance(body.get("agent_card"), dict) else None}
        s = self.services[slug]
        first = s["registration"] is None or s["registration"].get("pid") != reg["pid"]
        s["registration"] = reg
        s["last_seen"] = time.time()
        self.store.save_registration(slug, reg)
        return {"ok": True, "first": first, **self.route(slug)}

    def allocate(self, slug: str) -> dict[str, Any]:
        if slug in self.services:
            return self.route(slug)
        dlo, dhi = self.map["dynamic_range"]
        taken = {s["spec"]["port"] for s in self.services.values()}
        for port in range(dlo, dhi + 1):
            if port not in taken and port_is_free(port):
                return {"slug": slug, "port": port, "cloud_path": f"/svc/{slug}",
                        "local_url": f"http://127.0.0.1:{port}/", "cloud_url": None}
        raise RuntimeError("the dynamic port range is full")

    # supervisor --------------------------------------------------------------
    def launch(self, slug: str) -> dict[str, Any]:
        s = self.services.get(slug)
        if s is None:
            raise KeyError(slug)
        cmd = s["spec"].get("command")
        if self.cloud:
            raise PermissionError("in the cloud the container platform runs the services (see docker-compose.cloud.yml)")
        if not cmd:
            raise PermissionError(f"'{slug}' has no launch command in the port map")
        cur = self.procs.get(slug)
        if cur and cur["proc"].poll() is None:
            return {"ok": True, "already_running": True, "pid": cur["proc"].pid}
        if s["status"] == "up":
            return {"ok": True, "already_running": True, "pid": None, "note": "running outside the broker"}
        proc = self._spawn(slug)
        restarts = cur["restarts"] if cur else 0
        self.procs[slug] = {"proc": proc, "started": time.time(), "restarts": restarts, "backoff": cur["backoff"] if cur else 1.0,
                            "next_restart": 0.0, "wanted": True}
        return {"ok": True, "pid": proc.pid}

    def _spawn(self, slug: str) -> subprocess.Popen:
        spec = self.services[slug]["spec"]
        cwd = (ROOT / spec.get("cwd", ".")).resolve()
        argv = [sys.executable if a == "{python}" else a for a in spec["command"]]
        envv = {**os.environ, "BROKER_URL": f"http://127.0.0.1:{self.broker_port}"}
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0  # type: ignore[attr-defined]
        return subprocess.Popen(argv, cwd=str(cwd), env=envv, creationflags=flags)

    def stop(self, slug: str) -> dict[str, Any]:
        cur = self.procs.get(slug)
        if not cur:
            raise KeyError(slug)
        cur["wanted"] = False
        if cur["proc"].poll() is None:
            cur["proc"].terminate()
            try:
                cur["proc"].wait(timeout=8)
            except subprocess.TimeoutExpired:
                cur["proc"].kill()
        self.procs.pop(slug, None)
        return {"ok": True}

    def stop_all(self) -> None:
        for slug in list(self.procs):
            try:
                self.stop(slug)
            except Exception:
                pass

    async def heal(self, slug: str) -> None:
        """Restart a supervised process that died, or that stopped answering after its start-up grace period."""
        cur = self.procs.get(slug)
        if not cur or not cur["wanted"]:
            return
        now = time.time()
        dead = cur["proc"].poll() is not None
        hung = (not dead and now - cur["started"] > STARTUP_GRACE_S and self.services[slug]["fails"] >= HUNG_AFTER_FAILS)
        if not (dead or hung) or now < cur["next_restart"]:
            return
        if hung:
            cur["proc"].kill()
        cur["restarts"] += 1
        cur["next_restart"] = now + cur["backoff"]
        cur["backoff"] = min(cur["backoff"] * 2, 60.0)
        await self.bus.publish(self.bus.make("broker.service.restart", {"slug": slug, "reason": "exited" if dead else "not responding",
                                                                         "restarts": cur["restarts"]}))
        cur["proc"] = self._spawn(slug)
        cur["started"] = time.time()
        self.services[slug]["fails"] = 0

    # watchdog ----------------------------------------------------------------
    async def check(self, slug: str) -> None:
        s = self.services[slug]
        if s["spec"]["port"] == self.broker_port:
            s.update(status="up", latency_ms=0.0, last_ok=time.time(), last_check=time.time(), fails=0, note="self")
            return
        ok, ms, note = await probe_http(self.host_for(slug), s["spec"]["port"], self.health_path(slug))
        before = s["status"]
        s["last_check"] = time.time()
        s["note"] = note
        if ok:
            s.update(status="up", latency_ms=ms, last_ok=s["last_check"], fails=0)
        else:
            s["fails"] += 1
            s["latency_ms"] = None
            # "offline": never seen running (e.g. not built yet). "down": it ran before and stopped answering.
            # One missed beat is noise; two in a row is down.
            if s["last_ok"] is None and not s["registration"]:
                s["status"] = "offline"
            elif s["fails"] >= 2 or before in ("unknown", "offline"):
                s["status"] = "down"
        if s["status"] != before and s["status"] in ("up", "down"):
            await self.bus.publish(self.bus.make(f"broker.service.{s['status']}", {"slug": slug, "port": s["spec"]["port"], "note": note}))
        await self.heal(slug)

    async def watchdog(self) -> None:
        period = 1.0 / WATCHDOG_HZ
        while True:
            t0 = time.perf_counter()
            await asyncio.gather(*(self.check(slug) for slug in list(self.services)), return_exceptions=True)
            await asyncio.sleep(max(0.05, period - (time.perf_counter() - t0)))


# ─────────────────────────────────────────────────────────────────────────────
# Cloud replicator
# ─────────────────────────────────────────────────────────────────────────────

class Replicator:
    """Mirrors this broker's bus with an upstream (cloud) broker in both directions."""

    def __init__(self, bus: Bus, url: str, token: str) -> None:
        self.bus = bus
        self.url = url
        self.token = token
        self.state = "off" if not url else "connecting"
        self.upstream_node: Optional[str] = None
        self.sent = 0
        self.received = 0
        self.last_error = ""
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=5000)

    def full_url(self) -> str:
        if not self.token:
            return self.url
        return self.url + ("&" if "?" in self.url else "?") + "token=" + self.token

    async def run(self) -> None:
        if not self.url:
            return
        import websockets  # shipped with uvicorn[standard]
        self.bus.listeners.append(self.queue)
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(self.full_url(), open_timeout=10, ping_interval=20, max_size=8 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"op": "hello", "role": "replica", "app": "broker", "node": self.bus.node_id}))
                    await ws.send(json.dumps({"op": "sub", "topics": ["*"]}))
                    self.state, backoff, self.last_error = "online", 1.0, ""
                    await self.bus.publish(self.bus.make("broker.cloud.online", {"url": self.url}))
                    await asyncio.gather(self._reader(ws), self._writer(ws))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network down, cloud redeploying, bad token...
                self.last_error = f"{e.__class__.__name__}: {e}"[:300]
            if self.state == "online":
                self.state = "connecting"
                await self.bus.publish(self.bus.make("broker.cloud.offline", {"error": self.last_error}))
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _reader(self, ws) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("op") == "hello":
                self.upstream_node = msg.get("node")
            elif msg.get("op") == "msg":
                msg.pop("op", None)
                if await self.bus.publish(msg):
                    self.received += 1
        raise ConnectionError("upstream closed the connection")

    async def _writer(self, ws) -> None:
        while True:
            msg = await self.queue.get()
            if self.upstream_node and self.upstream_node in msg.get("via", []):
                continue  # came from (or already went through) the cloud
            await ws.send(json.dumps({"op": "pub", **msg}))
            self.sent += 1

    def summary(self) -> dict[str, Any]:
        return {"state": self.state, "url": self.url or None, "upstream_node": self.upstream_node, "sent": self.sent,
                "received": self.received, "last_error": self.last_error}


# ─────────────────────────────────────────────────────────────────────────────
# Plain-text command engine (Host-AI panel, A2A, MCP all use this; works offline, no LLM needed)
# ─────────────────────────────────────────────────────────────────────────────

HELP = (
    "Commands:\n"
    "  status                 every service and whether it is up\n"
    "  route <slug>           local and cloud address of a service\n"
    "  launch <slug>          start a service the broker can run\n"
    "  stop <slug>            stop a service the broker started\n"
    "  publish <topic> <json> put a message on the bus\n"
    "  recent [n]             last bus messages\n"
    "  ports                  the full port map\n"
    "  help                   this list"
)


async def run_command(text: str, reg: Registry, bus: Bus) -> dict[str, Any]:
    parts = text.strip().split(None, 2)
    if not parts:
        return {"ok": False, "text": HELP}
    cmd = parts[0].lower()
    try:
        if cmd in ("help", "?"):
            return {"ok": True, "text": HELP}
        if cmd in ("status", "list", "ls"):
            rows = reg.topology()
            up = [r for r in rows if r["status"] == "up"]
            lines = [f"{'●' if r['status'] == 'up' else '○'} :{r['port']}  {r['slug']:<9} {r['name']}  [{r['status']}]" for r in rows]
            return {"ok": True, "text": f"{len(up)}/{len(rows)} up\n" + "\n".join(lines), "data": rows}
        if cmd == "ports":
            lines = [f":{s['port']}  {s['cloud_path']:<15} {s['name']}" for s in reg.map["services"]]
            return {"ok": True, "text": "\n".join(lines), "data": reg.map["services"]}
        if cmd == "route" and len(parts) > 1:
            r = reg.route(parts[1].lower())
            return {"ok": True, "text": f"{r['slug']}: {r['local_url']}" + (f"  |  {r['cloud_url']}" if r["cloud_url"] else ""), "data": r}
        if cmd == "launch" and len(parts) > 1:
            r = reg.launch(parts[1].lower())
            return {"ok": True, "text": f"{parts[1]}: " + ("already running" if r.get("already_running") else f"started (pid {r['pid']})"), "data": r}
        if cmd == "stop" and len(parts) > 1:
            reg.stop(parts[1].lower())
            return {"ok": True, "text": f"{parts[1]}: stopped"}
        if cmd == "publish" and len(parts) > 1:
            raw = parts[2] if len(parts) > 2 else "null"
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = raw
            msg = bus.make(parts[1], data, origin="command")
            await bus.publish(msg)
            return {"ok": True, "text": f"published {parts[1]} ({msg['id'][:8]})", "data": {"id": msg["id"]}}
        if cmd == "recent":
            n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10
            msgs = bus.store.recent(n)
            return {"ok": True, "text": "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(m['ts']))} {m['topic']} {json.dumps(m['data'])[:80]}" for m in msgs) or "(no messages yet)", "data": msgs}
    except KeyError as e:
        return {"ok": False, "text": f"unknown service {e}. Try: status"}
    except (PermissionError, RuntimeError, ValueError, OSError) as e:
        return {"ok": False, "text": str(e)}
    return {"ok": False, "text": f"unknown command '{cmd}'.\n{HELP}"}


# ─────────────────────────────────────────────────────────────────────────────
# MCP tools
# ─────────────────────────────────────────────────────────────────────────────

def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


SLUG = {"type": "string", "description": "service slug, e.g. factory, axiom, meddling"}
MCP_TOOLS: list[dict[str, Any]] = [
    {"name": "list_services", "description": "Every service in the ecosystem with its port, cloud path and live status.", "inputSchema": _obj({}, [])},
    {"name": "get_route", "description": "Local and cloud URL of one service.", "inputSchema": _obj({"slug": SLUG}, ["slug"])},
    {"name": "launch_service", "description": "Start a service the broker knows how to run, and keep it alive.", "inputSchema": _obj({"slug": SLUG}, ["slug"])},
    {"name": "stop_service", "description": "Stop a service the broker started.", "inputSchema": _obj({"slug": SLUG}, ["slug"])},
    {"name": "publish", "description": "Publish a message on the ecosystem bus.",
     "inputSchema": _obj({"topic": {"type": "string"}, "data": {"description": "any JSON value"}}, ["topic"])},
    {"name": "recent_messages", "description": "Most recent bus messages, optionally filtered by topic pattern ('a.b.*').",
     "inputSchema": _obj({"limit": {"type": "integer", "minimum": 1, "maximum": 500}, "topic": {"type": "string"}}, [])},
    {"name": "create_webhook", "description": "Create a URL that publishes whatever is POSTed to it on a bus topic.",
     "inputSchema": _obj({"topic": {"type": "string"}, "name": {"type": "string"}}, ["topic"])},
    {"name": "allocate_port", "description": "A free, non-colliding port for an app that is not in the port map.", "inputSchema": _obj({"slug": SLUG}, ["slug"])},
]


# ─────────────────────────────────────────────────────────────────────────────
# App
# ─────────────────────────────────────────────────────────────────────────────

def agent_card(base: str, reg: Registry) -> dict[str, Any]:
    return {
        "protocolVersion": "0.3.0",
        "name": "Coordinator & App Broker",
        "description": "Central spine of the ecosystem: port routing, health watchdog, process supervision, pub/sub bus and cloud sync for every app.",
        "url": f"{base}/a2a",
        "preferredTransport": "JSONRPC",
        "version": VERSION,
        "provider": {"organization": "Ecosystem", "url": base},
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "additionalInterfaces": [{"url": f"{base}/mcp", "transport": "MCP"}],
        "skills": [
            {"id": "status", "name": "Service status", "description": "Which apps are running and where.", "tags": ["topology", "health"], "examples": ["status"]},
            {"id": "route", "name": "Route lookup", "description": "Local and cloud address of an app.", "tags": ["ports"], "examples": ["route factory"]},
            {"id": "launch", "name": "Launch app", "description": "Start an app and keep it alive.", "tags": ["process"], "examples": ["launch factory"]},
            {"id": "publish", "name": "Publish to bus", "description": "Send a message to every subscribed app.", "tags": ["bus"], "examples": ['publish factory.asset.ready {"id": "blade_01"}']},
        ],
    }


def build_app(*, port_map: Optional[dict[str, Any]] = None, data_dir: Optional[Path] = None, broker_port: Optional[int] = None,
              token: Optional[str] = None, cloud_bus_url: Optional[str] = None, start_background: bool = True,
              autostart: Optional[list[str]] = None):
    if FastAPI is None:
        raise SystemExit("fastapi / uvicorn are not installed: pip install -r coordinator/requirements.txt")
    pm = port_map or load_port_map()
    data = Path(data_dir or env("BROKER_DATA_DIR") or (ROOT / "data"))
    bport = int(broker_port or env("BROKER_PORT", "8700"))
    tok = env("BROKER_TOKEN") if token is None else token
    store = Store(data / "broker.db")
    node_file = data / "node_id"
    if not node_file.exists():
        node_file.write_text(uuid.uuid4().hex[:12], encoding="utf-8")
    bus = Bus(node_file.read_text(encoding="utf-8").strip(), store)
    reg = Registry(pm, store, bus, service_host=env("SERVICE_HOST", "127.0.0.1"), public_origin=env("BROKER_PUBLIC_ORIGIN"), broker_port=bport)
    rep = Replicator(bus, env("CLOUD_BUS_URL") if cloud_bus_url is None else cloud_bus_url, env("CLOUD_BUS_TOKEN") or tok)
    started = time.time()
    tasks: list[asyncio.Task] = []
    sessions: set[str] = set()

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if start_background:
            tasks.append(asyncio.create_task(reg.watchdog()))
            tasks.append(asyncio.create_task(rep.run()))
        await bus.publish(bus.make("broker.started", {"version": VERSION, "port": bport, "node": bus.node_id}))
        for slug in autostart or []:
            try:
                print(f"  launching {slug}:", reg.launch(slug))
            except Exception as e:
                print(f"  could not launch {slug}: {e}")
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            reg.stop_all()

    app = FastAPI(title="Coordinator & App Broker", version=VERSION, lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"], expose_headers=["Mcp-Session-Id"])
    app.state.registry, app.state.bus, app.state.store, app.state.replicator = reg, bus, store, rep

    def authorized(request_token: str) -> bool:
        return not tok or request_token == tok

    def token_of(headers, query) -> str:
        h = headers.get("authorization", "")
        if h.lower().startswith("bearer "):
            return h[7:].strip()
        return headers.get("x-broker-token", "") or query.get("token", "")

    def require(request: Request) -> None:
        if not authorized(token_of(request.headers, request.query_params)):
            raise HTTPException(401, "broker token required (Authorization: Bearer <BROKER_TOKEN>)")

    def base_url(request: Request) -> str:
        prefix = request.headers.get("x-forwarded-prefix", "").rstrip("/")
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host", request.headers.get("host", f"127.0.0.1:{bport}"))
        return f"{proto}://{host}{prefix}"

    async def body_json(request: Request) -> dict[str, Any]:
        try:
            b = await request.json()
        except Exception:
            raise HTTPException(400, "body must be JSON")
        if not isinstance(b, dict):
            raise HTTPException(400, "body must be a JSON object")
        return b

    # ── status ──
    @app.get("/health")
    def health() -> dict[str, Any]:
        topo = reg.topology()
        return {"status": "ok", "service": "broker", "version": VERSION, "port": bport, "node": bus.node_id,
                "uptime_s": round(time.time() - started, 1), "services_up": sum(t["status"] == "up" for t in topo),
                "services_total": len(topo), "bus": bus.summary(), "cloud": rep.summary(), "auth": bool(tok)}

    @app.get("/api/v1/topology")
    def topology() -> dict[str, Any]:
        return {"broker": {"version": VERSION, "port": bport, "node": bus.node_id, "watchdog_hz": WATCHDOG_HZ},
                "services": reg.topology(), "bus": bus.summary(), "cloud": rep.summary(), "ts": time.time()}

    @app.get("/api/v1/route/{slug}")
    def route(slug: str) -> dict[str, Any]:
        try:
            return reg.route(slug)
        except KeyError:
            raise HTTPException(404, f"unknown service '{slug}'")

    @app.get("/api/v1/port-map")
    def port_map_view() -> dict[str, Any]:
        return pm

    # ── registration / ports / processes ──
    @app.post("/api/v1/register")
    async def register(request: Request) -> dict[str, Any]:
        require(request)
        body = await body_json(request)
        try:
            out = reg.register(body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except PermissionError as e:
            raise HTTPException(409, str(e))
        except RuntimeError as e:
            raise HTTPException(503, str(e))
        if out["first"]:
            await bus.publish(bus.make("broker.service.registered", {"slug": out["slug"], "port": out["port"]}))
        return out

    @app.post("/api/v1/ports/allocate")
    async def allocate(request: Request) -> dict[str, Any]:
        require(request)
        body = await body_json(request)
        try:
            return reg.allocate(str(body.get("slug") or "").lower())
        except RuntimeError as e:
            raise HTTPException(503, str(e))

    @app.post("/api/v1/launch/{slug}")
    async def launch(slug: str, request: Request) -> dict[str, Any]:
        require(request)
        try:
            out = reg.launch(slug)
        except KeyError:
            raise HTTPException(404, f"unknown service '{slug}'")
        except PermissionError as e:
            raise HTTPException(409, str(e))
        except OSError as e:
            raise HTTPException(500, f"could not start: {e}")
        if not out.get("already_running"):
            await bus.publish(bus.make("broker.service.launched", {"slug": slug, "pid": out["pid"]}))
        return out

    @app.post("/api/v1/stop/{slug}")
    async def stop(slug: str, request: Request) -> dict[str, Any]:
        require(request)
        try:
            out = reg.stop(slug)
        except KeyError:
            raise HTTPException(404, f"'{slug}' was not started by the broker")
        await bus.publish(bus.make("broker.service.stopped", {"slug": slug}))
        return out

    # ── bus ──
    @app.post("/api/v1/publish")
    async def publish(request: Request) -> dict[str, Any]:
        require(request)
        body = await body_json(request)
        topic = str(body.get("topic") or "")
        if not topic:
            raise HTTPException(400, "topic is required")
        msg = bus.make(topic, body.get("data"), origin=str(body.get("origin") or "http"))
        await bus.publish(msg)
        return {"ok": True, "id": msg["id"]}

    @app.get("/api/v1/bus/recent")
    def recent(limit: int = 50, topic: str = "*") -> dict[str, Any]:
        return {"messages": store.recent(limit, topic)}

    @app.websocket("/bus")
    async def bus_ws(ws: WebSocket) -> None:
        if not authorized(token_of(ws.headers, ws.query_params)):
            await ws.close(code=4401)
            return
        await ws.accept()
        meta = {"topics": set(), "role": "app", "app": "", "since": time.time()}
        bus.clients[ws] = meta
        await ws.send_text(json.dumps({"op": "hello", "node": bus.node_id, "version": VERSION}))
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    m = json.loads(raw)
                except json.JSONDecodeError:
                    await ws.send_text(json.dumps({"op": "error", "error": "invalid JSON"}))
                    continue
                op = m.get("op")
                if op == "hello":
                    meta["role"] = str(m.get("role") or "app")[:20]
                    meta["app"] = str(m.get("app") or "")[:60]
                elif op == "sub":
                    meta["topics"].update(str(t) for t in (m.get("topics") or []))
                    await ws.send_text(json.dumps({"op": "subscribed", "topics": sorted(meta["topics"])}))
                elif op == "unsub":
                    meta["topics"].difference_update(str(t) for t in (m.get("topics") or []))
                elif op == "pub":
                    if not m.get("topic"):
                        await ws.send_text(json.dumps({"op": "error", "error": "topic is required"}))
                        continue
                    m.pop("op", None)
                    m.setdefault("origin", meta["app"] or meta["role"])
                    await bus.publish(m)
                elif op == "ping":
                    await ws.send_text(json.dumps({"op": "pong", "ts": time.time()}))
        except WebSocketDisconnect:
            pass
        finally:
            bus.clients.pop(ws, None)

    # ── webhook factory ──
    @app.post("/api/v1/webhooks")
    async def create_webhook(request: Request) -> dict[str, Any]:
        require(request)
        body = await body_json(request)
        topic = str(body.get("topic") or "")
        if not topic:
            raise HTTPException(400, "topic is required")
        h = store.add_webhook(topic, str(body.get("name") or topic))
        return {**h, "url": f"{base_url(request)}/hooks/{h['id']}"}

    @app.get("/api/v1/webhooks")
    def list_webhooks(request: Request) -> dict[str, Any]:
        require(request)
        return {"webhooks": [{**h, "url": f"{base_url(request)}/hooks/{h['id']}"} for h in store.webhooks()]}

    @app.delete("/api/v1/webhooks/{hid}")
    def delete_webhook(hid: str, request: Request) -> dict[str, Any]:
        require(request)
        if not store.delete_webhook(hid):
            raise HTTPException(404, "no such webhook")
        return {"ok": True}

    @app.post("/hooks/{hid}")
    async def fire_webhook(hid: str, request: Request) -> dict[str, Any]:
        h = store.webhook(hid)
        if not h:
            raise HTTPException(404, "no such webhook")
        raw = await request.body()
        if len(raw) > 1024 * 1024:
            raise HTTPException(413, "webhook body is limited to 1 MB")
        try:
            data: Any = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = raw.decode("utf-8", errors="replace")
        store.hit_webhook(hid)
        msg = bus.make(h["topic"], data, origin=f"webhook:{h['name']}")
        await bus.publish(msg)
        return {"ok": True, "id": msg["id"], "topic": h["topic"]}

    # ── 1-click binder for legacy single-file .html apps ──
    @app.post("/api/v1/bind")
    async def bind(request: Request) -> dict[str, Any]:
        require(request)
        client = request.client.host if request.client else ""
        if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "binding local files is only allowed from this computer")
        body = await body_json(request)
        p = Path(str(body.get("path") or "")).expanduser()
        if p.suffix.lower() not in (".html", ".htm") or not p.is_file():
            raise HTTPException(400, "path must be an existing .html file")
        slug = str(body.get("slug") or re.sub(r"[^a-z0-9]+", "-", p.stem.lower()).strip("-"))[:40] or "app"
        store.add_binding(slug, str(p.resolve()))
        await bus.publish(bus.make("broker.app.bound", {"slug": slug, "file": p.name}))
        return {"ok": True, "slug": slug, "url": f"{base_url(request)}/apps/{slug}/"}

    @app.get("/api/v1/bindings")
    def bindings() -> dict[str, Any]:
        return {"bindings": [{"slug": s, "file": Path(f).name} for s, f in store.bindings().items()]}

    @app.get("/apps/{slug}/{rest:path}")
    def bound_app(slug: str, rest: str, request: Request):
        f = store.bindings().get(slug)
        if not f:
            raise HTTPException(404, "no app bound under that name")
        main = Path(f)
        folder = main.parent.resolve()
        target = main if rest in ("", "index.html", main.name) else (folder / rest).resolve()
        if folder not in target.parents and target != main or not target.is_file():
            raise HTTPException(404, "not found")
        if target.suffix.lower() in (".html", ".htm"):
            html = target.read_text(encoding="utf-8", errors="replace")
            tag = f'<script src="{base_url(request)}/sdk/broker-host-ai.js" data-app="{slug}" defer></script>'
            html = re.sub(r"</body>", tag + "</body>", html, count=1, flags=re.I) if re.search(r"</body>", html, re.I) else html + tag
            return HTMLResponse(html)
        return FileResponse(str(target))

    # ── plain-text commands ──
    @app.post("/api/v1/command")
    async def command(request: Request) -> dict[str, Any]:
        require(request)
        body = await body_json(request)
        return await run_command(str(body.get("text") or ""), reg, bus)

    # ── MCP (JSON-RPC 2.0 over streamable HTTP, JSON responses) ──
    async def call_tool(name: str, args: dict[str, Any], request: Request) -> Any:
        if name == "list_services":
            return reg.topology()
        if name == "get_route":
            return reg.route(str(args["slug"]))
        if name == "launch_service":
            return reg.launch(str(args["slug"]))
        if name == "stop_service":
            return reg.stop(str(args["slug"]))
        if name == "publish":
            msg = bus.make(str(args["topic"]), args.get("data"), origin="mcp")
            await bus.publish(msg)
            return {"ok": True, "id": msg["id"]}
        if name == "recent_messages":
            return store.recent(int(args.get("limit", 20)), str(args.get("topic", "*")))
        if name == "create_webhook":
            h = store.add_webhook(str(args["topic"]), str(args.get("name") or args["topic"]))
            return {**h, "url": f"{base_url(request)}/hooks/{h['id']}"}
        if name == "allocate_port":
            return reg.allocate(str(args["slug"]))
        raise LookupError(name)

    async def rpc(m: Any, request: Request) -> Optional[dict[str, Any]]:
        if not isinstance(m, dict) or m.get("jsonrpc") != "2.0" or not isinstance(m.get("method"), str):
            return {"jsonrpc": "2.0", "id": m.get("id") if isinstance(m, dict) else None, "error": {"code": -32600, "message": "Invalid Request"}}
        mid, method, params = m.get("id"), m["method"], m.get("params") or {}
        is_note = "id" not in m

        def ok(result: Any) -> Optional[dict[str, Any]]:
            return None if is_note else {"jsonrpc": "2.0", "id": mid, "result": result}

        def err(code: int, msg: str) -> Optional[dict[str, Any]]:
            return None if is_note else {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}

        if method == "initialize":
            return ok({"protocolVersion": MCP_PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "coordinator-app-broker", "title": "Coordinator & App Broker", "version": VERSION},
                       "instructions": "Ecosystem spine. Use list_services to see every app, get_route for addresses, publish to talk to apps."})
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": MCP_TOOLS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            tool = next((t for t in MCP_TOOLS if t["name"] == name), None)
            if tool is None:
                return err(-32602, f"Unknown tool: {name}")
            missing = [r for r in tool["inputSchema"]["required"] if r not in args]
            if missing:
                return err(-32602, f"Missing argument(s): {', '.join(missing)}")
            try:
                result = await call_tool(name, args, request)
                return ok({"content": [{"type": "text", "text": json.dumps(result, default=str)}], "structuredContent": {"result": result}, "isError": False})
            except (KeyError, PermissionError, RuntimeError, ValueError, OSError) as e:
                return ok({"content": [{"type": "text", "text": f"{e.__class__.__name__}: {e}"}], "isError": True})
        return err(-32601, f"Method not found: {method}")

    @app.post("/mcp")
    async def mcp(request: Request):
        require(request)
        try:
            payload = json.loads(await request.body())
        except json.JSONDecodeError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        headers: dict[str, str] = {}
        batch = isinstance(payload, list)
        items = payload if batch else [payload]
        if any(isinstance(i, dict) and i.get("method") == "initialize" for i in items):
            sid = uuid.uuid4().hex
            sessions.add(sid)
            headers["Mcp-Session-Id"] = sid
        out = [r for r in [await rpc(i, request) for i in items] if r is not None]
        if not out:
            return Response(status_code=202, headers=headers)
        return JSONResponse(out if batch else out[0], headers=headers)

    @app.get("/mcp")
    def mcp_get() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.delete("/mcp")
    def mcp_delete(request: Request) -> Response:
        sessions.discard(request.headers.get("mcp-session-id", ""))
        return Response(status_code=204)

    # ── A2A ──
    @app.get("/.well-known/agent.json")
    @app.get("/.well-known/agent-card.json")
    def a2a_card(request: Request) -> dict[str, Any]:
        return agent_card(base_url(request), reg)

    @app.get("/api/v1/agents")
    def agents(request: Request) -> dict[str, Any]:
        cards = [agent_card(base_url(request), reg)]
        for s in reg.services.values():
            r = s["registration"] or {}
            if r.get("agent_card") and s["status"] == "up":
                cards.append(r["agent_card"])
        return {"agents": cards}

    @app.post("/a2a")
    async def a2a(request: Request):
        require(request)
        try:
            m = json.loads(await request.body())
        except json.JSONDecodeError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        mid = m.get("id") if isinstance(m, dict) else None
        if not isinstance(m, dict) or m.get("method") != "message/send":
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found (supported: message/send)"}})
        msg = (m.get("params") or {}).get("message") or {}
        text = " ".join(p.get("text", "") for p in msg.get("parts", []) if p.get("kind", p.get("type")) == "text").strip()
        res = await run_command(text, reg, bus)
        parts: list[dict[str, Any]] = [{"kind": "text", "text": res["text"]}]
        if "data" in res:
            parts.append({"kind": "data", "data": {"result": res["data"]}})
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {
            "kind": "message", "role": "agent", "messageId": uuid.uuid4().hex, "parts": parts,
            "contextId": msg.get("contextId") or uuid.uuid4().hex}})

    # ── SDK + dashboard ──
    @app.get("/sdk/broker-host-ai.js")
    @app.get("/sdk/nexus-host-ai.js")
    def sdk() -> Response:
        return Response(SDK_PATH.read_text(encoding="utf-8"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return DASHBOARD_PATH.read_text(encoding="utf-8")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    return app


# ─────────────────────────────────────────────────────────────────────────────
# Self-test (no network, no web stack needed for the first half)
# ─────────────────────────────────────────────────────────────────────────────

def selftest() -> int:
    ok = True

    def check(name: str, cond: bool, extra: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"  [{'PASS' if cond else 'FAIL'}] {name} {extra}")

    print("Coordinator & App Broker self-test")
    pm = load_port_map()
    ports = [s["port"] for s in pm["services"]]
    check("port map: 18 services, no duplicate port/slug/path", len(ports) == 18 and len(set(ports)) == 18)
    check("port map: every port inside 8700-8717, none on legacy 8765", all(8700 <= p <= 8717 for p in ports) and 8765 not in ports)
    bad = json.loads(json.dumps(pm))
    bad["services"][1]["port"] = bad["services"][0]["port"]
    try:
        validate_port_map(bad)
        check("port map validator rejects a collision", False)
    except ValueError:
        check("port map validator rejects a collision", True)
    names = " ".join(s["name"] for s in pm["services"] if s["brand"] == "standalone")
    check("brand rule: no standalone tool carries QUALIA / World Seed", "QUALIA" not in names.upper() and "WORLD SEED" not in names.upper())
    check("topic matching", topic_matches("*", "a.b") and topic_matches("a.*", "a.b.c") and topic_matches("a.*", "a")
          and not topic_matches("a.*", "ab") and topic_matches("x.y", "x.y") and not topic_matches("x.y", "x.y.z"))
    check("SDK and dashboard files are present", SDK_PATH.is_file() and DASHBOARD_PATH.is_file())
    print("RESULT:", "ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Coordinator & App Broker v2.0")
    ap.add_argument("--host", default=env("BROKER_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(env("BROKER_PORT", "8700")))
    ap.add_argument("--no-browser", action="store_true", help="do not open the dashboard")
    ap.add_argument("--launch", action="append", default=[], metavar="SLUG", help="start and supervise this service (repeatable)")
    ap.add_argument("--selftest", action="store_true", help="run the offline self-test and exit")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(selftest())
    url = f"http://127.0.0.1:{args.port}"
    if not port_is_free(args.port, "127.0.0.1" if args.host in ("127.0.0.1", "localhost") else args.host):
        print(f"Port {args.port} is busy - the broker is probably already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    import uvicorn
    os.environ["BROKER_PORT"] = str(args.port)
    app = build_app(broker_port=args.port, autostart=args.launch)
    print("=" * 66)
    print(f"  Coordinator & App Broker {VERSION}")
    print(f"  Dashboard : {url}")
    print(f"  Bus       : ws://127.0.0.1:{args.port}/bus")
    print(f"  MCP       : {url}/mcp      A2A card: {url}/.well-known/agent.json")
    print(f"  Cloud     : {env('CLOUD_BUS_URL') or 'off (set CLOUD_BUS_URL in .env)'}")
    print("=" * 66)
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


def _load_dotenv() -> None:
    """Read KEY=VALUE lines from .env next to this file or in the repo root (existing env vars win)."""
    for f in (ROOT / ".env", ROOT.parent / ".env"):
        if f.is_file():
            for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
                if m and m.group(1) not in os.environ:
                    os.environ[m.group(1)] = m.group(2).strip().strip('"').strip("'")


if __name__ == "__main__":
    _load_dotenv()
    main()
