"""
    Regression tests for MYT-685: the TLS handshake runs on its own thread bounded by ``connection_timeout`` (not
    the 0.5 s receive timeout), a connection that never completes HELLO is dropped after ``connection_timeout``
    even while it sends PING frames, frames before HELLO are size-limited, and ``max_sessions`` caps connections.
    Loopback only.
"""

import os
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

from ccai.rpc import RpcSocketClient, RpcSocketServer
from ccai.rpc.core.protocol.constants import PRE_HELLO_MAX_MESSAGE_SIZE
from ccai.rpc.core.protocol.messages import RequestPing
from ccai.rpc.core.transport.socketio import DuplexSocketIO
from ccai.rpc.security import tls_server_upgrader

from helpers import FAST, Service


def _make_cert(directory: str):
    key = os.path.join(directory, "key.pem")
    cert = os.path.join(directory, "cert.pem")
    result = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1",
                             "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], capture_output=True)
    return (key, cert) if result.returncode == 0 else (None, None)


class TestTlsHandshakeDeadline(unittest.TestCase):

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        key, cert = _make_cert(self.directory.name)
        if key is None:
            self.directory.cleanup()
            self.skipTest("openssl not available")
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert, key)
        self.client_ctx = ssl.create_default_context(cafile=cert)
        self.server = RpcSocketServer(Service(), ("127.0.0.1", 0), aspects=FAST, upgrader=tls_server_upgrader(server_ctx))
        self.server.start()
        return

    def tearDown(self) -> None:
        self.server.stop(timeout=2.0)
        self.directory.cleanup()
        return

    def test_handshake_slower_than_half_a_second_succeeds(self) -> None:
        # A client on a slow or lossy link whose ClientHello arrives 0.8 s after the TCP connect.
        raw = socket.create_connection(self.server.bound_endpoint, timeout=5.0)
        time.sleep(0.8)
        try:
            wrapped = self.client_ctx.wrap_socket(raw, server_hostname="localhost")
        except (ssl.SSLError, OSError) as err:
            raw.close()
            self.fail("TLS handshake failed: {!r}".format(err))
        wrapped.close()
        return

    def test_silent_tls_peer_does_not_block_other_clients(self) -> None:
        silent = socket.create_connection(self.server.bound_endpoint, timeout=5.0)
        try:
            raw = socket.create_connection(self.server.bound_endpoint, timeout=5.0)
            wrapped = self.client_ctx.wrap_socket(raw, server_hostname="localhost")
            wrapped.close()
        finally:
            with self.assertLogs("ccai.rpc.server", level="ERROR") as logs:     # the silent peer's handshake fails
                silent.close()
                deadline = time.monotonic() + 3.0
                while not logs.records and time.monotonic() < deadline:
                    time.sleep(0.05)
        return


class TestHelloDeadline(unittest.TestCase):

    def setUp(self) -> None:
        aspects = FAST.replace(connection_timeout=1.0, inactivity_timeout=30.0)
        self.server = RpcSocketServer(Service(), ("127.0.0.1", 0), aspects=aspects)
        self.server.start()
        sock = socket.create_connection(self.server.bound_endpoint, timeout=3.0)
        self.raw = DuplexSocketIO(sock, receive_timeout=0.2)
        return

    def tearDown(self) -> None:
        self.raw.close()
        self.server.stop(timeout=2.0)
        return

    def test_connection_without_hello_is_dropped(self) -> None:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                self.raw.send_frame(RequestPing().pack())
            except Exception:  # noqa: BLE001 - the server dropped us, which is the expected outcome
                break
            time.sleep(0.2)
        self.assertEqual(self.server.session_count, 0, "a peer that never sent HELLO is still connected after 3 s")
        return


class TestPreHelloFrameLimit(unittest.TestCase):

    def setUp(self) -> None:
        self.server = RpcSocketServer(Service(), ("127.0.0.1", 0), aspects=FAST)
        self.server.start()
        self.raw = None
        return

    def tearDown(self) -> None:
        if self.raw is not None:
            self.raw.close()
        self.server.stop(timeout=2.0)
        return

    def test_large_frame_before_hello_drops_the_connection(self) -> None:
        sock = socket.create_connection(self.server.bound_endpoint, timeout=3.0)
        self.raw = DuplexSocketIO(sock, receive_timeout=0.2)
        self._wait_for(lambda: self.server.session_count == 1)
        with self.assertLogs("ccai.rpc", level="ERROR"):
            sock.sendall((PRE_HELLO_MAX_MESSAGE_SIZE + 1).to_bytes(8, "big"))
            self.assertTrue(self._wait_for(lambda: self.server.session_count == 0))
        return

    def test_large_frame_after_hello_is_accepted(self) -> None:
        client = RpcSocketClient(None, self.server.bound_endpoint, aspects=FAST)
        client.connect()
        try:
            payload = "x" * (PRE_HELLO_MAX_MESSAGE_SIZE * 2)
            self.assertEqual(client.get_service().echo(payload), ((payload,), {}))
        finally:
            client.close()
        return

    @staticmethod
    def _wait_for(condition, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return condition()


class TestMaxSessions(unittest.TestCase):

    def setUp(self) -> None:
        self.server = RpcSocketServer(Service(), ("127.0.0.1", 0), aspects=FAST, max_sessions=1)
        self.server.start()
        self.clients = []
        return

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        self.server.stop(timeout=2.0)
        return

    def test_connection_beyond_the_cap_is_refused(self) -> None:
        aspects = FAST.replace(connection_timeout=1.0)
        first = RpcSocketClient(None, self.server.bound_endpoint, aspects=aspects)
        first.connect()
        self.clients.append(first)
        second = RpcSocketClient(None, self.server.bound_endpoint, aspects=aspects)
        self.clients.append(second)
        with self.assertLogs("ccai.rpc.server", level="WARNING"):
            with self.assertRaises(Exception):  # noqa: B017 - ConnectionTimeout or a reset, depending on timing
                second.connect()
        self.assertEqual(first.get_service().add(1, 2), 3)
        return


if __name__ == "__main__":
    unittest.main()
