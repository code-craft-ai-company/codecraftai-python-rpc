"""
    Regression tests for MYT-434: a transient OSError from accept() (EMFILE, ECONNABORTED, ENOBUFS) is logged and
    the accept loop carries on; it ends only when the server stops. Loopback only.
"""

import errno
import unittest

from ccai.rpc import RpcSocketClient, RpcSocketServer

from helpers import FAST, Service


class FlakyListener:
    """
        Wraps the listening socket; the first accept() fails as if the descriptor limit had been reached.
    """

    def __init__(self, sock) -> None:
        self._sock = sock
        self.failures_left = 1
        return

    def accept(self):
        if self.failures_left:
            self.failures_left -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        return self._sock.accept()

    def __getattr__(self, name):
        return getattr(self._sock, name)


class FlakyServer(RpcSocketServer):

    def _bind(self) -> None:
        super()._bind()
        self._listen_sock = FlakyListener(self._listen_sock)
        return


class TestAcceptLoopSurvivesTransientErrors(unittest.TestCase):

    def setUp(self) -> None:
        self.server = FlakyServer(Service(), ("127.0.0.1", 0), aspects=FAST)
        self.client = None
        return

    def tearDown(self) -> None:
        if self.client is not None:
            self.client.close()
        self.server.stop(timeout=2.0)
        return

    def test_client_connects_after_transient_accept_error(self) -> None:
        with self.assertLogs("ccai.rpc.server", level="WARNING"):
            self.server.start()
            self.client = RpcSocketClient(None, self.server.bound_endpoint, aspects=FAST.replace(connection_timeout=2.0))
            self.client.connect()
        self.assertEqual(self.client.get_service().add(1, 2), 3)
        return

    def test_accept_loop_ends_when_the_server_stops(self) -> None:
        with self.assertLogs("ccai.rpc.server", level="WARNING"):
            self.server.start()
            self.server.stop(timeout=2.0)
        self.assertFalse(self.server._accept_thread.is_alive())
        return


if __name__ == "__main__":
    unittest.main()
