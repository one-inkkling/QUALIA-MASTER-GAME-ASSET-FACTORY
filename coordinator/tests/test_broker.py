"""Tests for the Coordinator & App Broker. Run: python -m pytest coordinator/tests -q"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import broker_server_v2 as B  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    return B.build_app(data_dir=tmp_path, broker_port=8700, token="", cloud_bus_url="", start_background=False)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


def test_port_map_is_collision_free():
    pm = B.load_port_map()
    ports = [s["port"] for s in pm["services"]]
    assert len(ports) == len(set(ports)) == 18
    assert ports == list(range(8700, 8718))
    assert 8765 not in ports
    factory = next(s for s in pm["services"] if s["slug"] == "factory")
    assert factory["port"] == 8717 and factory["cloud_path"] == "/svc/factory"


def test_validator_rejects_collisions():
    pm = B.load_port_map()
    for key, value in (("port", 8700), ("slug", "broker"), ("cloud_path", "/svc/broker")):
        bad = json.loads(json.dumps(pm))
        bad["services"][3][key] = value
        with pytest.raises(ValueError):
            B.validate_port_map(bad)
    bad = json.loads(json.dumps(pm))
    bad["services"][3]["port"] = 8765
    with pytest.raises(ValueError):
        B.validate_port_map(bad)


def test_health_and_topology(client):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["services_total"] == 18
    topo = client.get("/api/v1/topology").json()
    slugs = [s["slug"] for s in topo["services"]]
    assert slugs[0] == "broker" and "factory" in slugs
    assert client.get("/api/v1/route/factory").json()["local_url"] == "http://127.0.0.1:8717/"
    assert client.get("/api/v1/route/nope").status_code == 404


def test_register_enforces_locked_ports(client):
    r = client.post("/api/v1/register", json={"slug": "factory", "port": 8717, "pid": 1, "capabilities": ["slice"]})
    assert r.status_code == 200 and r.json()["port"] == 8717
    r = client.post("/api/v1/register", json={"slug": "factory", "port": 8765})
    assert r.status_code == 409 and "locked to :8717" in r.json()["detail"]
    # a new app may not take a mapped port, and gets a dynamic one when it asks for none
    assert client.post("/api/v1/register", json={"slug": "my-tool", "port": 8703}).status_code == 409
    r = client.post("/api/v1/register", json={"slug": "my-tool"})
    assert r.status_code == 200 and 8718 <= r.json()["port"] <= 8799
    assert client.post("/api/v1/register", json={"slug": "Bad Slug!"}).status_code == 400


def test_registration_survives_restart(tmp_path):
    a1 = B.build_app(data_dir=tmp_path, broker_port=8700, token="", cloud_bus_url="", start_background=False)
    with TestClient(a1) as c:
        port = c.post("/api/v1/register", json={"slug": "sidecar"}).json()["port"]
    a2 = B.build_app(data_dir=tmp_path, broker_port=8700, token="", cloud_bus_url="", start_background=False)
    with TestClient(a2) as c:
        assert c.get("/api/v1/route/sidecar").json()["port"] == port


def test_bus_pubsub_and_http_publish(client):
    with client.websocket_connect("/bus") as a, client.websocket_connect("/bus") as b:
        assert a.receive_json()["op"] == "hello" and b.receive_json()["op"] == "hello"
        a.send_json({"op": "sub", "topics": ["factory.*"]})
        assert a.receive_json()["op"] == "subscribed"
        b.send_json({"op": "pub", "topic": "factory.asset.ready", "data": {"id": "blade"}})
        m = a.receive_json()
        assert m["op"] == "msg" and m["topic"] == "factory.asset.ready" and m["data"] == {"id": "blade"}
        assert client.post("/api/v1/publish", json={"topic": "other.thing", "data": 1}).status_code == 200
        client.post("/api/v1/publish", json={"topic": "factory.job.done", "data": 2})
        assert a.receive_json()["topic"] == "factory.job.done"  # other.thing was filtered out
    recent = client.get("/api/v1/bus/recent", params={"topic": "factory.*"}).json()["messages"]
    assert [m["topic"] for m in recent][-2:] == ["factory.asset.ready", "factory.job.done"]


def test_bus_drops_duplicates_and_marks_via(app):
    bus = app.state.bus

    async def go():
        m = bus.make("x.y", 1)
        assert await bus.publish(dict(m)) is True
        assert await bus.publish(dict(m)) is False
        return bus.store.recent(5)

    msgs = asyncio.run(go())
    assert len([m for m in msgs if m["topic"] == "x.y"]) == 1
    assert msgs[-1]["via"] == [bus.node_id]


def test_webhook_factory(client):
    h = client.post("/api/v1/webhooks", json={"topic": "render.request", "name": "comfy"}).json()
    assert h["url"].endswith("/hooks/" + h["id"])
    with client.websocket_connect("/bus") as ws:
        ws.receive_json()
        ws.send_json({"op": "sub", "topics": ["render.*"]})
        ws.receive_json()
        assert client.post(f"/hooks/{h['id']}", json={"shot": 3}).status_code == 200
        m = ws.receive_json()
        assert m["topic"] == "render.request" and m["data"] == {"shot": 3} and m["origin"] == "webhook:comfy"
    assert client.get("/api/v1/webhooks").json()["webhooks"][0]["hits"] == 1
    assert client.post("/hooks/missing", json={}).status_code == 404
    assert client.delete(f"/api/v1/webhooks/{h['id']}").status_code == 200


def test_mcp_roundtrip(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": B.MCP_PROTOCOL, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    assert r.status_code == 200 and r.headers.get("mcp-session-id")
    assert r.json()["result"]["protocolVersion"] == B.MCP_PROTOCOL
    assert client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]
    assert {"list_services", "get_route", "publish", "launch_service"} <= {t["name"] for t in tools}
    res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_route", "arguments": {"slug": "axiom"}}}).json()["result"]
    assert res["isError"] is False and json.loads(res["content"][0]["text"])["port"] == 8702
    res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_route", "arguments": {}}}).json()
    assert res["error"]["code"] == -32602
    res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "launch_service", "arguments": {"slug": "axiom"}}}).json()["result"]
    assert res["isError"] is True  # no launch command for that app
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "nope"}).json()["error"]["code"] == -32601
    assert client.post("/mcp", content=b"{not json").json()["error"]["code"] == -32700
    batch = client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}]).json()
    assert batch == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


def test_a2a_card_and_message(client):
    card = client.get("/.well-known/agent.json").json()
    assert card["name"] == "Coordinator & App Broker" and card["url"].endswith("/a2a") and card["skills"]
    assert client.get("/.well-known/agent-card.json").json() == card
    r = client.post("/a2a", json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
                                  "params": {"message": {"role": "user", "messageId": "m1", "parts": [{"kind": "text", "text": "route factory"}]}}}).json()
    assert r["result"]["role"] == "agent" and "8717" in r["result"]["parts"][0]["text"]


def test_command_engine(client):
    assert "Commands" in client.post("/api/v1/command", json={"text": "help"}).json()["text"]
    st = client.post("/api/v1/command", json={"text": "status"}).json()
    assert st["ok"] and len(st["data"]) == 18
    assert "unknown service" in client.post("/api/v1/command", json={"text": "route zzz"}).json()["text"]
    assert client.post("/api/v1/command", json={"text": 'publish a.b {"k": 1}'}).json()["ok"]


def test_token_protects_mutations(tmp_path):
    app = B.build_app(data_dir=tmp_path, broker_port=8700, token="s3cret", cloud_bus_url="", start_background=False)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200  # read-only stays open
        assert c.post("/api/v1/publish", json={"topic": "a"}).status_code == 401
        assert c.post("/api/v1/publish", json={"topic": "a"}, headers={"Authorization": "Bearer s3cret"}).status_code == 200
        assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
        with pytest.raises(Exception):
            with c.websocket_connect("/bus") as ws:
                ws.receive_json()
        with c.websocket_connect("/bus?token=s3cret") as ws:
            assert ws.receive_json()["op"] == "hello"


def test_sdk_and_dashboard_served(client):
    js = client.get("/sdk/broker-host-ai.js")
    assert js.status_code == 200 and "BrokerHostAI" in js.text and "javascript" in js.headers["content-type"]
    assert client.get("/sdk/nexus-host-ai.js").text == js.text
    assert "Coordinator &amp; App Broker" in client.get("/").text


def test_bind_legacy_html(client, tmp_path):
    page = tmp_path / "legacy" / "Old Tool.html"
    page.parent.mkdir()
    page.write_text("<html><body><h1>old</h1></body></html>")
    (page.parent / "style.css").write_text("h1{}")
    r = client.post("/api/v1/bind", json={"path": str(page)}).json()
    assert r["slug"] == "old-tool"
    html = client.get("/apps/old-tool/").text
    assert "<h1>old</h1>" in html and "/sdk/broker-host-ai.js" in html
    assert client.get("/apps/old-tool/style.css").text == "h1{}"
    assert client.get("/apps/old-tool/../../etc/passwd").status_code == 404
    assert client.post("/api/v1/bind", json={"path": str(tmp_path / "missing.html")}).status_code == 400


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/api/v1/ping" else 404)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def test_watchdog_sees_service_come_up_and_go_down(app):
    reg, bus = app.state.registry, app.state.bus
    srv = HTTPServer(("127.0.0.1", 0), _Health)
    port = srv.server_address[1]
    reg.services["factory"]["spec"] = {**reg.services["factory"]["spec"], "port": port}
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def go():
        await reg.check("factory")
        up = reg.services["factory"]["status"]
        srv.shutdown()
        srv.server_close()
        await reg.check("factory")
        await reg.check("factory")
        return up, reg.services["factory"]["status"]

    up, down = asyncio.run(go())
    assert up == "up" and down == "down"
    topics = [m["topic"] for m in bus.store.recent(20)]
    assert "broker.service.up" in topics and "broker.service.down" in topics


def test_probe_reports_closed_port():
    ok, ms, note = asyncio.run(B.probe_http("127.0.0.1", 1, "/health"))
    assert not ok and ms < 1000


def test_never_seen_service_is_offline_not_down(app):
    reg = app.state.registry
    reg.services["axiom"]["spec"] = {**reg.services["axiom"]["spec"], "port": 1}
    asyncio.run(reg.check("axiom"))
    asyncio.run(reg.check("axiom"))
    assert reg.services["axiom"]["status"] == "offline"
    assert not [m for m in app.state.bus.store.recent(20) if m["topic"].startswith("broker.service.")]
