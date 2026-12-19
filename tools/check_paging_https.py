"""Loopback-only verified HTTPS, SSE, page audio and listener withdrawal regression."""
import argparse
import base64
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock
from urllib.parse import urlsplit, parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
import sll_mass_notify as client
import sll_paging as paging
from sll_paging_probe import FakeStreamingOutput
from tests.test_sll_client_reliability import IsolatedClientTest, authenticated, notification, sse
from tests.test_sll_paging import snapshot, page, chunk, wait_for, KEY


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openssl", default="openssl")
    parser.add_argument("--chime", action="store_true", help="Enable the per-PBX opening chime.")
    args = parser.parse_args()
    requests = []
    errors = []
    released = threading.Event()
    refreshed = threading.Event()
    sent = threading.Event()
    require_capability = threading.Event()
    require_capability.set()
    received = threading.Event()
    device = FakeStreamingOutput(hold=True)
    class LocalPBX(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def route(self):
            path = urlsplit(self.path).path
            expected = {"X-SLS-Client-Version": client.APP_VERSION, "X-SLS-Payload-Schema": "1",
                        "X-SLS-SSE-Protocol": "2", "X-SLS-Live-Paging": "1" if require_capability.is_set() else None,
                        "Authorization": "Basic " + base64.b64encode(b"desktop-1:old password").decode("ascii")}
            for name, value in expected.items():
                if self.headers.get(name) != value:
                    errors.append((path, name))
            requests.append(path)
            return path

        def respond(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.route()
            if path == client.PBX_RECENT_PATH:
                self.respond(dict(ok=True, last_event_id="base", events=[notification("historical")],
                    client={"client_id": "desktop-1"}, live_paging=snapshot(),
                    transport_capabilities=dict(preferred="sse", sse_available=True)))
                if not require_capability.is_set():
                    refreshed.set()
            elif path == client.PBX_LIVE_PATH:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(authenticated("base") + b": ping\n\n")
                if require_capability.is_set():
                    if self.headers.get("Last-Event-ID") != "base":
                        errors.append("stream cursor")
                    frame = sse("live_paging", snapshot(page()))
                    self.wfile.write(frame[:60])
                    self.wfile.flush()
                    time.sleep(.35)  # A fragmented SSE data line spans several short TLS reads.
                    self.wfile.write(frame[60:])
                    self.wfile.flush()
                    if not device.written.wait(5):
                        errors.append("audio missing")
                    self.wfile.write(sse("notification", notification("normal", kind="announcement",
                        desktop_audio=dict(schema=1, mode="tts", tone=False, tts=True, speech_text="Local fixture.")), "normal"))
                    self.wfile.flush()
                    sent.set()
                released.wait(12)
            elif path == paging.PAGE_PATH:
                query = parse_qs(urlsplit(self.path).query)
                if query != {"page_id": [KEY], "offset": ["0"]}:
                    errors.append("audio query")
                self.respond(chunk(0, b"\x01\x00" * 1024, ended=True))
            else:
                errors.append("unknown path")
                self.send_error(404)

        def do_POST(self):
            if self.route() != client.PBX_ACK_PATH:
                errors.append("unexpected POST")
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body != {"event_id": "normal"}:
                errors.append("receipt mismatch")
            self.respond(dict(ok=True, event_id="normal"))
            received.set()

    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / "build")))
        cert, key = folder / "fixture.crt", folder / "fixture.key"
        subprocess.run([args.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), LocalPBX))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(server.shutdown)
        stack.callback(released.set)
        stack.enter_context(mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}))
        case = IsolatedClientTest()
        case.setUp()
        stack.callback(case.doCleanups)
        app = case.instance
        app.config["endpoints"][0].update(endpoint=f"https://127.0.0.1:{server.server_port}",
                                          live_paging_enabled=True, live_paging_chime=args.chime)
        app.paging_available = True
        app.paging_denials = set()
        app.paging = paging.LivePaging(app.notification_audio, output=lambda: device,
                                       opening_chime=app.live_page_chime)
        stack.callback(app.paging.close)
        # The default trust store must reject this self-signed test server.
        try:
            client.fetch_endpoint(client.pbx_recent_url(app.config["endpoints"][0]))
        except client.ApiError:
            assert not requests
        else:
            raise AssertionError("Untrusted test certificate was accepted.")
        # Only trust this temporary certificate in this process. System trust is unchanged.
        context = ssl.create_default_context(cafile=str(cert))
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        stack.enter_context(mock.patch.object(ssl, "_create_default_https_context", return_value=context))
        worker = case.worker()
        stack.callback(worker.stop)
        worker.start()
        try:
            assert sent.wait(9), (requests, errors, app.transport_statuses)
            assert received.wait(6), (requests, errors)
            wait_for(lambda: app.inbox.statistics()["pending_receipts"] == 0)
            assert [r["event_id"] for r in app.inbox.history()] == ["normal"]
            assert app.inbox.cursor(worker.paging_namespace) == "normal"
            assert app.paging.active.playing and not device.closed.is_set()
            assert device.opens == 1
            if args.chime:
                active = app.paging.active
                with active.lock:
                    assert bytes(device.pending) + active.chime == app.live_page_chime(0)
                    assert active.buffer == b"\x01\x00" * 1024
            else:
                assert device.pending == b"\x01\x00" * 1024
            assert not errors, errors
            require_capability.clear()
            app.disable_listener(0)
            assert device.closed.wait(1) and device.resets == 1
            assert not device.played and not device.pending
            worker.thread.join(1)
            assert not worker.thread.is_alive()
            replacement = case.worker()
            stack.callback(replacement.stop)
            replacement.start()
            try:
                assert refreshed.wait(4) and replacement.stream_ready.wait(4)
                assert not errors, errors
                assert requests.count(paging.PAGE_PATH) == requests.count(client.PBX_ACK_PATH) == 1
                assert len(app.inbox.history()) == 1
            finally:
                replacement.stop()
                released.set()
                replacement.thread.join(3)
                replacement.receipt_thread.join(3)
        finally:
            worker.stop()
            released.set()
            worker.thread.join(3)
            worker.receipt_thread.join(3)
    print("PASS loopback TLS with Basic authentication, poll, SSE, PCM, concurrent receipt, stop and header withdrawal")


if __name__ == "__main__":
    main()
