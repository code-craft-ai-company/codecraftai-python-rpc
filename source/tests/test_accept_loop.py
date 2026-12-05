"""
    Regression tests for MYT-434: a transient OSError from accept() (EMFILE, ECONNABORTED, ENOBUFS) is logged and
    the accept loop carries on; it ends only when the server stops. Loopback only.
"""

import errno
import threading
import unittest

from ccai.errors.exceptions import SemanticError

from ccai.rpc import AspectsRpc, DEFAULT_RPC_ASPECTS, RpcSocketClient, RpcSocketServer
from ccai.rpc.core.serialization import decode, encode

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


class TestAcceptLoopAspects(unittest.TestCase):
    """
        D31: whether the accept loop continues after a failed accept(), which errnos count as transient and how
        long it pauses come from the server's aspects; the defaults reproduce the 1.5.0 behaviour.
    """

    def _pause(self, aspects: AspectsRpc, code: int):
        server = RpcSocketServer(Service(), ("127.0.0.1", 0), aspects=aspects)
        return server._accept_retry_pause(OSError(code, "accept failed"))

    def test_default_aspects_reproduce_the_released_behaviour(self) -> None:
        self.assertTrue(DEFAULT_RPC_ASPECTS.accept_retry)
        self.assertIsNone(DEFAULT_RPC_ASPECTS.accept_retry_errnos)
        for code, expected in ((errno.EMFILE, 0.5), (errno.ENFILE, 0.5), (errno.ENOBUFS, 0.5), (errno.ENOMEM, 0.5),
                               (errno.ECONNABORTED, 0.1), (errno.EPERM, 0.1)):
            with self.subTest(code=errno.errorcode.get(code, code)):
                self.assertEqual(self._pause(DEFAULT_RPC_ASPECTS, code), expected)
        return

    def test_aspects_can_disable_continuing(self) -> None:
        aspects = DEFAULT_RPC_ASPECTS.replace(accept_retry=False)
        self.assertIsNone(self._pause(aspects, errno.EMFILE))
        self.assertIsNone(self._pause(aspects, errno.ECONNABORTED))
        return

    def test_aspects_can_narrow_the_transient_errnos(self) -> None:
        aspects = DEFAULT_RPC_ASPECTS.replace(accept_retry_errnos=[errno.EMFILE])
        self.assertEqual(self._pause(aspects, errno.EMFILE), 0.5)
        self.assertIsNone(self._pause(aspects, errno.ECONNABORTED))
        return

    def test_aspects_can_widen_the_pauses(self) -> None:
        aspects = DEFAULT_RPC_ASPECTS.replace(accept_retry_interval=1.5, accept_retry_exhausted_interval=4.0)
        self.assertEqual(self._pause(aspects, errno.EMFILE), 4.0)
        self.assertEqual(self._pause(aspects, errno.ECONNABORTED), 1.5)
        return

    def test_invalid_accept_aspects_are_rejected(self) -> None:
        for bad in ({"accept_retry_interval": 0}, {"accept_retry_exhausted_interval": -1}, {"accept_retry": "yes"},
                    {"accept_retry_errnos": ["EMFILE"]}):
            with self.subTest(bad=bad), self.assertRaises(SemanticError):
                AspectsRpc(**bad)
        return

    def test_accept_aspects_survive_flatten(self) -> None:
        changed = DEFAULT_RPC_ASPECTS.replace(accept_retry_errnos=[errno.EMFILE], accept_retry_interval=0.25)
        back = decode(encode(changed))
        self.assertEqual(back.accept_retry_errnos, frozenset({errno.EMFILE}))
        self.assertEqual(back.accept_retry_interval, 0.25)
        return

    def test_default_accept_aspects_are_left_out_of_flatten(self) -> None:
        flat = DEFAULT_RPC_ASPECTS.flatten()
        for name in ("accept_retry", "accept_retry_errnos", "accept_retry_interval", "accept_retry_exhausted_interval"):
            self.assertNotIn(name, flat)
        return


class TestAcceptLoopHonoursServerAspects(unittest.TestCase):

    def setUp(self) -> None:
        self.server = None
        self.client = None
        return

    def tearDown(self) -> None:
        if self.client is not None:
            self.client.close()
        if self.server is not None:
            self.server.stop(timeout=2.0)
        return

    def test_failure_the_aspects_do_not_allow_ends_the_loop_and_propagates(self) -> None:
        self.server = FlakyServer(Service(), ("127.0.0.1", 0), aspects=FAST.replace(accept_retry=False))
        raised = []

        def serve() -> None:
            try:
                self.server.serve_forever()
            except OSError as err:
                raised.append(err)
            return

        with self.assertLogs("ccai.rpc.server", level="ERROR"):
            thread = threading.Thread(target=serve, name="test-serve-forever", daemon=True)
            thread.start()
            thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual([err.errno for err in raised], [errno.EMFILE])
        return

    def test_narrowed_errnos_still_continue_for_the_allowed_errno(self) -> None:
        aspects = FAST.replace(accept_retry_errnos=[errno.EMFILE], accept_retry_exhausted_interval=0.05)
        self.server = FlakyServer(Service(), ("127.0.0.1", 0), aspects=aspects)
        with self.assertLogs("ccai.rpc.server", level="WARNING"):
            self.server.start()
            self.client = RpcSocketClient(None, self.server.bound_endpoint, aspects=FAST.replace(connection_timeout=2.0))
            self.client.connect()
        self.assertEqual(self.client.get_service().add(1, 2), 3)
        return


if __name__ == "__main__":
    unittest.main()
