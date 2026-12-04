"""
    Tests that a server session dispatches no request other than HELLO or PING before the peer has completed HELLO
    (MYT-002), whether or not an authenticator is configured, and that a refused peer is disconnected.

    The tests speak the wire protocol directly over a TCP socket on 127.0.0.1, so no client session sends HELLO
    unless the test sends it explicitly.
"""

import socket
import time
import unittest
import uuid

from ccai.rpc import RpcSocketClient, RpcSocketServer, mutable_service
from ccai.rpc.core.protocol.constants import ExceptionCode, MessageType
from ccai.rpc.core.protocol.messages import (
    Message,
    ReplyCall,
    ReplyGetAttr,
    ReplyGetService,
    ReplyHello,
    ReplyPing,
    ReplySetAttr,
    RequestCall,
    RequestGetAttr,
    RequestGetService,
    RequestHello,
    RequestPing,
    RequestSetAttr,
)
from ccai.rpc.core.proxy.table import ROOT_REFERENCE_ID
from ccai.rpc.core.transport.socketio import DuplexSocketIO
from ccai.rpc.errors import TransportClosedError
from ccai.rpc.security.auth import shared_secret_authenticator

from helpers import FAST

SECRET = b"correct horse battery staple"

CLOSED = "closed"


@mutable_service
class GuardedService:

    def __init__(self) -> None:
        self.value = "original"
        self.executed = []
        return

    def secret_op(self, tag: str) -> str:
        self.executed.append(tag)
        return "executed secret_op({})".format(tag)


class RawPeerTestBase(unittest.TestCase):
    """
        Starts an RpcSocketServer on 127.0.0.1 and connects a raw framed socket to it.
    """

    authenticator = None

    def setUp(self) -> None:
        self.service = GuardedService()
        self.server = RpcSocketServer(self.service, ("127.0.0.1", 0), aspects=FAST, authenticator=self.authenticator)
        self.server.start()
        sock = socket.create_connection(self.server.bound_endpoint, timeout=3.0)
        self.raw = DuplexSocketIO(sock, receive_timeout=3.0)
        return

    def tearDown(self) -> None:
        self.raw.close()
        self.server.stop(timeout=2.0)
        return

    def _send(self, request: Message) -> None:
        self.raw.send_frame(request.pack())
        return

    def _answer_to(self, request: Message):
        """
            Returns the decoded answer to ``request``, or CLOSED when the server closed the connection first.
        """
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                frame = self.raw.receive_frame()
            except TimeoutError:
                continue
            except TransportClosedError:
                return CLOSED
            answer = Message.unpack(frame, resolver=lambda placeholder: placeholder)
            if answer.correlation_id == request.correlation_id:
                return answer
        self.fail("server neither answered nor closed the connection")
        return None

    def _exchange(self, request: Message):
        self._send(request)
        return self._answer_to(request)

    def _wait_closed(self, timeout: float = 1.5) -> bool:
        """
            Reads until the server closes the connection; returns False if it is still open after ``timeout``
            seconds, which is kept below FAST.inactivity_timeout so an idle-peer teardown cannot pass for a refusal.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self.raw.receive_frame()
            except TimeoutError:
                continue
            except TransportClosedError:
                return True
        return False

    def _hello(self, credential: bytes = b"") -> Message:
        return RequestHello(session_id=uuid.uuid4(), credential=credential)

    def _assert_refused(self, answer, reply_type, code: ExceptionCode = ExceptionCode.UNAUTHORIZED) -> None:
        self.assertNotEqual(answer, CLOSED, "server closed the connection without an exception reply")
        self.assertNotIsInstance(answer, reply_type, "request without HELLO was executed: {!r}".format(answer))
        self.assertEqual(answer.mtype, MessageType.EXCEPTION)
        self.assertEqual(answer.code, int(code))
        return


class TestRequestsRequireHello(RawPeerTestBase):

    authenticator = staticmethod(shared_secret_authenticator(SECRET))

    def test_call_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestCall(target_ref=ROOT_REFERENCE_ID, callable_name="secret_op", args=("no-hello",)))
        self._assert_refused(answer, ReplyCall)
        self.assertEqual(self.service.executed, [])
        return

    def test_getattr_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestGetAttr(target_ref=ROOT_REFERENCE_ID, name="value"))
        self._assert_refused(answer, ReplyGetAttr)
        return

    def test_setattr_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestSetAttr(target_ref=ROOT_REFERENCE_ID, name="value", value="overwritten"))
        self._assert_refused(answer, ReplySetAttr)
        self.assertEqual(self.service.value, "original")
        return

    def test_getservice_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestGetService())
        self._assert_refused(answer, ReplyGetService)
        return

    def test_refused_request_closes_the_connection(self) -> None:
        self._exchange(RequestGetService())
        self.assertTrue(self._wait_closed(), "server kept the connection open after refusing a request without HELLO")
        return

    def test_ping_without_hello_is_answered(self) -> None:
        answer = self._exchange(RequestPing())
        self.assertIsInstance(answer, ReplyPing)
        return

    def test_call_after_rejected_hello_is_not_executed(self) -> None:
        hello = self._hello(credential=b"wrong")
        call = RequestCall(target_ref=ROOT_REFERENCE_ID, callable_name="secret_op", args=("after-reject",))
        # The CALL is already buffered behind the HELLO when the credential is rejected.
        self._send(hello)
        self._send(call)
        self._assert_refused(self._answer_to(hello), ReplyHello)
        self.assertTrue(self._wait_closed(), "server kept the connection open after rejecting the credential")
        time.sleep(0.2)
        self.assertEqual(self.service.executed, [])
        return

    def test_call_after_accepted_hello_is_executed(self) -> None:
        hello = self._hello(credential=SECRET)
        self.assertIsInstance(self._exchange(hello), ReplyHello)
        answer = self._exchange(RequestCall(target_ref=ROOT_REFERENCE_ID, callable_name="secret_op", args=("after-hello",)))
        self.assertIsInstance(answer, ReplyCall)
        self.assertEqual(self.service.executed, ["after-hello"])
        return

    def test_repeated_hello_is_refused(self) -> None:
        self.assertIsInstance(self._exchange(self._hello(credential=SECRET)), ReplyHello)
        answer = self._exchange(self._hello(credential=SECRET))
        self._assert_refused(answer, ReplyHello, code=ExceptionCode.PROTOCOL_ERROR)
        self.assertTrue(self._wait_closed(), "server kept the connection open after a repeated HELLO")
        return


class TestRequestsRequireHelloWithoutAuthenticator(RawPeerTestBase):

    authenticator = None

    def test_call_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestCall(target_ref=ROOT_REFERENCE_ID, callable_name="secret_op", args=("no-hello",)))
        self._assert_refused(answer, ReplyCall)
        self.assertEqual(self.service.executed, [])
        return

    def test_getservice_without_hello_is_refused(self) -> None:
        answer = self._exchange(RequestGetService())
        self._assert_refused(answer, ReplyGetService)
        return

    def test_client_session_still_works(self) -> None:
        client = RpcSocketClient(None, self.server.bound_endpoint, aspects=FAST)
        client.connect()
        try:
            self.assertEqual(client.get_service().secret_op("client"), "executed secret_op(client)")
        finally:
            client.close()
        return


if __name__ == "__main__":
    unittest.main()
