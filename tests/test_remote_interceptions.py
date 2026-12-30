import asyncio
import base64
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
from pathlib import Path

import h11
import h2.config
import h2.connection
import h2.events
import pytest
import websockets
from mitmproxy import http
from mitmproxy.connection import Client, Server

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import mitmproxy_remote_interceptions as mri  # noqa: E402


def _make_h2_request(url_str: str = "https://example.com/path", body: bytes = b"") -> http.Request:
    req = http.Request.make("GET", url_str, body)
    req.http_version = "HTTP/2.0"
    req.headers.pop("Host", None)
    req.headers.pop("content-length", None)
    req.authority = "example.com"
    return req


def _make_flow(request: http.Request, response: http.Response | None = None) -> http.HTTPFlow:
    flow = http.HTTPFlow(
        Client(peername=("127.0.0.1", 12345), sockname=("127.0.0.1", 8080), timestamp_start=0.0),
        Server(address=(request.host, request.port)),
    )
    flow.request = request
    flow.response = response
    return flow


class _FakeWebSocket:
    def __init__(self, handler):
        self._handler = handler
        self.sent: list[dict[str, object]] = []

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


def _patch_transactions(monkeypatch, addon: mri.RemoteInterceptions, handler):
    async def fake_perform_transaction(websocket, api_request):
        return handler(api_request)

    monkeypatch.setattr(addon, "_perform_transaction", fake_perform_transaction)


def test_request_from_json_sets_authority_for_http2():
    req = mri._request_from_json(
        {
            "http_version": "HTTP/2.0",
            "method": "GET",
            "url": "https://example.com/api/v1",
            "headers": {"user-agent": ["test-client"]},
            "body": "",
        }
    )
    assert req.http_version == "HTTP/2.0"
    assert req.authority == "example.com"
    assert req.host == "example.com"
    assert req.port == 443
    assert req.path == "/api/v1"


def test_request_from_json_sets_authority_with_non_default_port_and_ipv6():
    req_port = mri._request_from_json(
        {
            "http_version": "HTTP/2.0",
            "method": "POST",
            "url": "https://example.com:8443/submit",
            "headers": {},
            "body": base64.b64encode(b"payload").decode("ascii"),
        }
    )
    assert req_port.authority == "example.com:8443"

    req_v6 = mri._request_from_json(
        {
            "http_version": "HTTP/2.0",
            "method": "GET",
            "url": "https://[::1]:8443/v6",
            "headers": {},
            "body": "",
        }
    )
    assert req_v6.authority == "[::1]:8443"


def test_request_from_json_leaves_authority_empty_for_http11():
    req = mri._request_from_json(
        {
            "http_version": "HTTP/1.1",
            "method": "GET",
            "url": "https://example.com/origin-form",
            "headers": {"Host": ["example.com"]},
            "body": "",
        }
    )
    assert req.http_version == "HTTP/1.1"
    assert req.authority == ""


def test_response_from_json_handles_optional_fields():
    resp_h2 = mri._response_from_json(
        {
            "http_version": "HTTP/2.0",
            "status_code": 200,
            "headers": {"content-type": ["text/plain"]},
            "body": base64.b64encode(b"ok").decode("ascii"),
        }
    )
    assert resp_h2.http_version == "HTTP/2.0"
    assert resp_h2.reason == ""
    assert resp_h2.content == b"ok"

    resp_h1 = mri._response_from_json(
        {
            "http_version": "HTTP/1.1",
            "status_code": 200,
            "headers": {"Content-Type": ["text/plain"]},
            "body": base64.b64encode(b"ok").decode("ascii"),
        }
    )
    assert resp_h1.http_version == "HTTP/1.1"
    assert resp_h1.reason == "OK"


@pytest.mark.asyncio
async def test_handle_http_message_unset_http_version_inherits_http2_and_sets_authority(monkeypatch):
    addon = mri.RemoteInterceptions()
    addon._websockets = [_FakeWebSocket(None)]
    flow = _make_flow(_make_h2_request("https://example.com:8443/original"))

    def handler(api_request):
        if api_request["stage"] == "pre_request":
            return {"send_request": True, "send_response": False}
        req_json = dict(api_request["request"])
        del req_json["http_version"]
        req_json["url"] = "https://modified.example:9443/updated"
        return {"request": req_json}

    _patch_transactions(monkeypatch, addon, handler)
    await addon.request(flow)

    assert flow.request.http_version == "HTTP/2.0"
    assert flow.request.authority == "modified.example:9443"
    assert flow.request.url == "https://modified.example:9443/updated"


@pytest.mark.asyncio
async def test_handle_http_message_http2_to_http11_downgrade_populates_host_header(monkeypatch):
    addon = mri.RemoteInterceptions()
    addon._websockets = [_FakeWebSocket(None)]
    flow = _make_flow(_make_h2_request("https://example.com/downgrade"))

    def handler(api_request):
        if api_request["stage"] == "pre_request":
            return {"send_request": True, "send_response": False}
        req_json = dict(api_request["request"])
        req_json["http_version"] = "HTTP/1.1"
        return {"request": req_json}

    _patch_transactions(monkeypatch, addon, handler)
    await addon.request(flow)

    assert flow.request.http_version == "HTTP/1.1"
    assert flow.request.authority == ""
    assert flow.request.headers["Host"] == "example.com"


@pytest.mark.asyncio
async def test_handle_http_message_chained_clients_and_unset_response_version(monkeypatch):
    addon = mri.RemoteInterceptions()
    ws1, ws2 = _FakeWebSocket(None), _FakeWebSocket(None)
    addon._websockets = [ws1, ws2]

    orig_req = _make_h2_request("https://example.com/chain")
    orig_resp = http.Response(b"HTTP/2.0", 200, b"", http.Headers(content_type="text/plain"), b"orig", None, 0.0, 0.0)
    flow = _make_flow(orig_req, orig_resp)

    async def fake_perform_transaction(websocket, api_request):
        stage = api_request["stage"]
        if stage == "pre_response":
            return {"send_request": True, "send_response": True}
        req_json = dict(api_request["request"])
        resp_json = dict(api_request["response"])
        if websocket is ws1:
            req_json["headers"]["x-c1"] = ["1"]
            del resp_json["http_version"]
            resp_json["headers"]["x-r1"] = ["1"]
        else:
            assert req_json["http_version"] == "HTTP/2.0"
            assert resp_json["http_version"] == "HTTP/2.0"
            req_json["headers"]["x-c2"] = ["2"]
            resp_json["headers"]["x-r2"] = ["2"]
        return {"request": req_json, "response": resp_json}

    monkeypatch.setattr(addon, "_perform_transaction", fake_perform_transaction)
    await addon.response(flow)

    assert flow.request.http_version == "HTTP/2.0"
    assert flow.request.authority == "example.com"
    assert flow.request.headers["x-c1"] == "1"
    assert flow.request.headers["x-c2"] == "2"
    assert flow.response.http_version == "HTTP/2.0"
    assert flow.response.headers["x-r1"] == "1"
    assert flow.response.headers["x-r2"] == "2"


@pytest.mark.asyncio
async def test_handle_http_message_preserves_upstream_http1_authority(monkeypatch):
    addon = mri.RemoteInterceptions()
    addon._websockets = [_FakeWebSocket(None)]
    orig_req = http.Request.make("GET", "https://example.com:8443/upstream")
    orig_req.authority = "example.com:8443"
    flow = _make_flow(orig_req)

    def handler(api_request):
        if api_request["stage"] == "pre_request":
            return {"send_request": True, "send_response": False}
        req_json = dict(api_request["request"])
        req_json["url"] = "https://other.example:9443/upstream"
        return {"request": req_json}

    _patch_transactions(monkeypatch, addon, handler)
    await addon.request(flow)

    assert flow.request.http_version == "HTTP/1.1"
    assert flow.request.authority == "other.example:9443"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _create_self_signed_cert(cert_path: str, key_path: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-keyout",
        key_path,
        "-out",
        cert_path,
        "-days",
        "1",
        "-nodes",
        "-subj",
        "/CN=localhost",
        "-addext",
        "subjectAltName=DNS:localhost,IP:127.0.0.1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode()


class _LocalTestServer:
    def __init__(self, port: int, ssl_ctx: ssl.SSLContext):
        self.port = port
        self.ssl_ctx = ssl_ctx
        self.received: list[dict[str, object]] = []
        self.errors: list[str] = []
        self._server: asyncio.AbstractServer | None = None

    async def _handle_h2(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        conn.initiate_connection()
        writer.write(conn.data_to_send())
        await writer.drain()

        streams: dict[int, dict[str, object]] = {}
        while True:
            data = await reader.read(65535)
            if not data:
                break
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.RequestReceived):
                    streams[ev.stream_id] = {"headers": list(ev.headers), "body": b""}
                elif isinstance(ev, h2.events.DataReceived):
                    streams[ev.stream_id]["body"] += ev.data
                    conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                elif isinstance(ev, h2.events.StreamEnded):
                    req = streams.pop(ev.stream_id)
                    self.received.append(req)
                    payload = json.dumps(
                        {
                            "protocol": "HTTP/2.0",
                            "headers": req["headers"],
                            "body": req["body"].decode("utf-8"),
                        }
                    ).encode("utf-8")
                    conn.send_headers(
                        ev.stream_id,
                        [
                            (":status", "200"),
                            ("content-type", "application/json"),
                            ("content-length", str(len(payload))),
                        ],
                    )
                    conn.send_data(ev.stream_id, payload, end_stream=True)
            out = conn.data_to_send()
            if out:
                writer.write(out)
                await writer.drain()

    async def _handle_h1(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        headers: list[tuple[str, str]] = []
        target = ""
        method = ""
        body = bytearray()
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                data = await reader.read(65535)
                if not data:
                    return
                conn.receive_data(data)
            elif isinstance(event, h11.Request):
                method = event.method.decode("ascii")
                target = event.target.decode("ascii")
                headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in event.headers]
            elif isinstance(event, h11.Data):
                body.extend(event.data)
            elif isinstance(event, h11.EndOfMessage):
                self.received.append({"method": method, "target": target, "headers": headers, "body": bytes(body)})
                payload = json.dumps(
                    {
                        "protocol": "HTTP/1.1",
                        "target": target,
                        "headers": headers,
                        "body": body.decode("utf-8"),
                    }
                ).encode("utf-8")
                writer.write(
                    conn.send(
                        h11.Response(
                            status_code=200,
                            headers=[
                                ("content-type", "application/json"),
                                ("content-length", str(len(payload))),
                                ("connection", "close"),
                            ],
                        )
                    )
                )
                writer.write(conn.send(h11.Data(data=payload)))
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
                return

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            ssl_obj = writer.get_extra_info("ssl_object")
            proto = ssl_obj.selected_alpn_protocol() if ssl_obj else None
            if proto == "h2":
                await self._handle_h2(reader, writer)
            else:
                await self._handle_h1(reader, writer)
        except Exception as exc:
            self.errors.append(repr(exc))
        finally:
            writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", self.port, ssl=self.ssl_ctx)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


def _connect_tunneled_tls_sync(
    proxy_port: int, target_host: str, target_port: int, alpn_protocols: list[str]
) -> ssl.SSLSocket:
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=5.0)
    sock.sendall(
        f"CONNECT {target_host}:{target_port} HTTP/1.1\r\nHost: {target_host}:{target_port}\r\n\r\n".encode("ascii")
    )
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        assert chunk, "Proxy closed connection during CONNECT"
        head += chunk
    assert head.startswith(b"HTTP/1.1 200"), head.decode("latin-1", "replace")

    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE
    client_ctx.set_alpn_protocols(alpn_protocols)
    return client_ctx.wrap_socket(sock, server_hostname=target_host)


def _send_h2_request_sync(
    proxy_port: int, target_host: str, target_port: int, method: str, path: str, body: bytes = b""
) -> tuple[int, dict[str, str], bytes]:
    tls_sock = _connect_tunneled_tls_sync(proxy_port, target_host, target_port, ["h2"])
    try:
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        headers = [
            (":method", method),
            (":scheme", "https"),
            (":authority", f"{target_host}:{target_port}"),
            (":path", path),
            ("user-agent", "pytest-h2"),
        ]
        if body:
            headers.append(("content-length", str(len(body))))
        conn.send_headers(1, headers, end_stream=not body)
        if body:
            conn.send_data(1, body, end_stream=True)
        tls_sock.sendall(conn.data_to_send())

        status = 0
        resp_headers: dict[str, str] = {}
        resp_body = bytearray()
        done = False
        while not done:
            data = tls_sock.recv(65535)
            if not data:
                break
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.ResponseReceived):
                    for k, v in ev.headers:
                        if k == ":status":
                            status = int(v)
                        else:
                            resp_headers[k] = v
                elif isinstance(ev, h2.events.DataReceived):
                    resp_body.extend(ev.data)
                    conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                elif isinstance(ev, h2.events.StreamEnded):
                    done = True
            out = conn.data_to_send()
            if out:
                tls_sock.sendall(out)
        return status, resp_headers, bytes(resp_body)
    finally:
        tls_sock.close()


def _send_h1_request_sync(
    proxy_port: int, target_host: str, target_port: int, method: str, path: str
) -> tuple[int, bytes]:
    tls_sock = _connect_tunneled_tls_sync(proxy_port, target_host, target_port, ["http/1.1"])
    try:
        conn = h11.Connection(h11.CLIENT)
        tls_sock.sendall(
            conn.send(
                h11.Request(
                    method=method,
                    target=path,
                    headers=[("Host", f"{target_host}:{target_port}"), ("Connection", "close")],
                )
            )
            + conn.send(h11.EndOfMessage())
        )

        status = 0
        resp_body = bytearray()
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                data = tls_sock.recv(65535)
                if not data:
                    break
                conn.receive_data(data)
            elif isinstance(event, h11.Response):
                status = event.status_code
            elif isinstance(event, h11.Data):
                resp_body.extend(event.data)
            elif isinstance(event, h11.EndOfMessage):
                break
        return status, bytes(resp_body)
    finally:
        tls_sock.close()


async def _send_h2_request(
    proxy_port: int, target_host: str, target_port: int, method: str, path: str, body: bytes = b""
) -> tuple[int, dict[str, str], bytes]:
    return await asyncio.to_thread(_send_h2_request_sync, proxy_port, target_host, target_port, method, path, body)


async def _send_h1_request(
    proxy_port: int, target_host: str, target_port: int, method: str, path: str
) -> tuple[int, bytes]:
    return await asyncio.to_thread(_send_h1_request_sync, proxy_port, target_host, target_port, method, path)


@pytest.mark.asyncio
async def test_e2e_mitmdump_http2_and_http11_interception():
    mitmdump_bin = shutil.which("mitmdump") or str(Path(sys.executable).parent / "mitmdump")
    assert os.path.exists(mitmdump_bin), "mitmdump binary not found"
    addon_path = str(Path(__file__).resolve().parent.parent / "src" / "mitmproxy_remote_interceptions.py")

    with tempfile.TemporaryDirectory() as tmpdir:
        cert = os.path.join(tmpdir, "cert.pem")
        key = os.path.join(tmpdir, "key.pem")
        await _create_self_signed_cert(cert, key)

        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(cert, key)
        ssl_ctx.set_alpn_protocols(["h2", "http/1.1"])

        srv_port = _free_port()
        proxy_port = _free_port()
        ws_port = _free_port()

        server = _LocalTestServer(srv_port, ssl_ctx)
        await server.start()

        proc = await asyncio.create_subprocess_exec(
            mitmdump_bin,
            "--listen-host",
            "127.0.0.1",
            "--listen-port",
            str(proxy_port),
            "--ssl-insecure",
            "--set",
            f"confdir={os.path.join(tmpdir, 'confdir')}",
            "--set",
            f"ws_port={ws_port}",
            "-s",
            addon_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            for _ in range(50):
                try:
                    _, w = await asyncio.open_connection("127.0.0.1", ws_port)
                    w.close()
                    await w.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.1)

            seen_versions: list[tuple[str, str]] = []

            async def ws_client():
                async with websockets.connect(f"ws://127.0.0.1:{ws_port}", max_size=None) as ws:
                    try:
                        while True:
                            msg = json.loads(await ws.recv())
                            tid = msg["id"]
                            stage = msg["stage"]
                            if stage == "pre_request":
                                await ws.send(json.dumps({"id": tid, "send_request": True, "send_response": False}))
                            elif stage == "request":
                                req = dict(msg["request"])
                                seen_versions.append(("request", req["http_version"]))
                                if req["url"].endswith("/omit-version"):
                                    del req["http_version"]
                                req["headers"]["x-intercepted"] = ["yes"]
                                await ws.send(json.dumps({"id": tid, "request": req}))
                            elif stage == "pre_response":
                                await ws.send(json.dumps({"id": tid, "send_request": False, "send_response": True}))
                            elif stage == "response":
                                resp = dict(msg["response"])
                                seen_versions.append(("response", resp["http_version"]))
                                resp["headers"]["x-resp-intercepted"] = ["yes"]
                                await ws.send(json.dumps({"id": tid, "response": resp}))
                    except websockets.ConnectionClosed:
                        pass

            ws_task = asyncio.create_task(ws_client())
            await asyncio.sleep(0.1)

            # 1. HTTP/2.0 GET with explicit http_version
            status1, hdrs1, body1 = await _send_h2_request(proxy_port, "localhost", srv_port, "GET", "/explicit")
            assert status1 == 200
            assert hdrs1.get("x-resp-intercepted") == "yes"
            data1 = json.loads(body1)
            assert dict(data1["headers"]).get(":authority") == f"localhost:{srv_port}"
            assert dict(data1["headers"]).get("x-intercepted") == "yes"

            # 2. HTTP/2.0 POST with omitted http_version (inherits HTTP/2.0 + authority)
            status2, _, body2 = await _send_h2_request(
                proxy_port, "localhost", srv_port, "POST", "/omit-version", b"hello=h2"
            )
            assert status2 == 200
            data2 = json.loads(body2)
            assert dict(data2["headers"]).get(":authority") == f"localhost:{srv_port}"
            assert data2["body"] == "hello=h2"

            # 3. HTTP/1.1 GET still uses origin-form and works
            status3, body3 = await _send_h1_request(proxy_port, "localhost", srv_port, "GET", "/h1")
            assert status3 == 200
            data3 = json.loads(body3)
            assert data3["target"] == "/h1"
            assert ("request", "HTTP/2.0") in seen_versions
            assert ("response", "HTTP/2.0") in seen_versions
            assert ("request", "HTTP/1.1") in seen_versions
            assert server.errors == []

            ws_task.cancel()
        finally:
            proc.terminate()
            await proc.communicate()
            await server.stop()
