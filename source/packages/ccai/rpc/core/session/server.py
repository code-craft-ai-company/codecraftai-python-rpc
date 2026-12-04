"""
.. module:: server
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: DuplexServerSession: the session that answers HELLO, authenticating the peer first.

.. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []

import threading
import time

from ccai.rpc.errors import ProtocolError, UnauthorizedError
from ccai.rpc.core.protocol.constants import MIN_SUPPORTED_VERSION, PROTOCOL_VERSION, ExceptionCode, RequestCode
from ccai.rpc.core.protocol.header import MessageHeader
from ccai.rpc.core.protocol.messages import ExceptionMessage, Message, ReplyHello
from ccai.rpc.core.session.base import DuplexSessionBase

# How long a refused session waits for its exception reply to leave the outbound queue before the transport closes.
REFUSAL_FLUSH_SECONDS = 0.5


class DuplexServerSession(DuplexSessionBase):
    """
        The server end of a connection. No request other than HELLO or PING is dispatched until the peer has
        completed HELLO (and passed the authenticator, when one is configured). A request before HELLO, a rejected
        credential, a failed version negotiation or a repeated HELLO is answered with an exception reply, and the
        session stops reading frames and tears itself down.
    """

    role = "server"

    def __init__(self, *args, on_hello=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_hello = on_hello
        self.hello_done = threading.Event()
        return

    def _admit_request(self, header: MessageHeader) -> bool:
        """
            Admits a request only after a completed HELLO; otherwise answers it with UNAUTHORIZED and closes the
            session.

            :param header: The header of the inbound request frame.

            :returns: True when the frame may be handed to the dispatch pool, False when it was refused.
        """
        if self.hello_done.is_set():
            return True
        code_name = RequestCode(header.mcode).name if header.mcode in RequestCode._value2member_map_ else str(header.mcode)
        self.logger.warning("refusing %s from %s: the peer has not completed HELLO", code_name, self.remote_address)
        self._refuse_and_close(header, ExceptionCode.UNAUTHORIZED, "UnauthorizedError",
                               "HELLO must complete before {}".format(code_name),
                               UnauthorizedError("peer {} sent {} before completing HELLO".format(self.remote_address, code_name)))
        return False

    def _refuse_and_close(self, header: MessageHeader, code: ExceptionCode, type_name: str, text: str, reason: BaseException) -> None:
        """
            Stops the receive loop before it reads another frame, answers the offending request with an exception
            reply and tears the session down once that reply has been handed to the transport.

            :param header: The header of the refused request, whose correlation id the exception reply carries.
            :param code: The exception code of the reply.
            :param type_name: The exception type name carried in the reply.
            :param text: The exception message carried in the reply.
            :param reason: The close reason recorded by the teardown.
        """
        self._receive_stopped = True
        self.send_exception(ExceptionMessage(code=int(code), type_name=type_name, message=text, correlation_id=header.correlation_id))
        threading.Thread(target=self._teardown_after_flush, args=(reason,), name="rpc-{}-refuse-{}".format(self.role, self._short),
                         daemon=True).start()
        return

    def _teardown_after_flush(self, reason: BaseException) -> None:
        """
            Waits, off the receive thread, for the outbound queue to drain (bounded by REFUSAL_FLUSH_SECONDS) so the
            exception reply reaches the peer, then tears the session down.

            :param reason: The close reason recorded by the teardown.
        """
        deadline = time.monotonic() + REFUSAL_FLUSH_SECONDS
        while self._outbound.depth > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.02)     # the transmit thread has popped the last frame; give it time to write it
        self._teardown(reason)
        return

    def _handle_hello_frame(self, frame: bytes, header) -> None:
        if self.hello_done.is_set():
            self.logger.warning("refusing a repeated HELLO from %s", self.remote_address)
            self._refuse_and_close(header, ExceptionCode.PROTOCOL_ERROR, "ProtocolError", "HELLO was already completed on this session",
                                   ProtocolError("peer {} sent a second HELLO".format(self.remote_address)))
            return
        message = Message.unpack(frame)
        chosen = min(message.version_max, PROTOCOL_VERSION)
        if chosen < max(message.version_min, MIN_SUPPORTED_VERSION):
            self._refuse_and_close(header, ExceptionCode.PROTOCOL_ERROR, "ProtocolError", "no common protocol version",
                                   ProtocolError("no common protocol version with peer"))
            return
        if self._authenticator is not None:
            identity = None
            try:
                identity = self._authenticator(message.credential or b"", self.remote_address)
            except Exception as err:  # noqa: BLE001
                self.logger.warning("authentication raised for %s: %s", self.remote_address, err)
            if identity is None:
                self.logger.warning("authentication failed for %s", self.remote_address)
                self._refuse_and_close(header, ExceptionCode.UNAUTHORIZED, "UnauthorizedError", "credential rejected",
                                       UnauthorizedError("peer {} failed authentication".format(self.remote_address)))
                return
            self.peer_identity = identity
            self.logger.info("authenticated %s as %s", self.remote_address, identity)
        elif getattr(self._transport, "peer_identity", None):
            self.peer_identity = getattr(self._transport, "peer_identity")
            self.logger.info("authenticated %s by client certificate as %s", self.remote_address, self.peer_identity)
        self.protocol_version = chosen
        self.peer_session_id = message.session_id
        self.peer_context = dict(message.context or {})
        self.logger.extra["peer_session_id"] = str(self.peer_session_id)
        self.send_reply(ReplyHello(chosen_version=chosen, session_id=self.session_id, lease_duration=self._aspects.lease_duration,
                                   heartbeat_interval=self._aspects.heartbeat_interval, correlation_id=header.correlation_id))
        self.hello_done.set()
        self.logger.info("HELLO complete: protocol %s, client session %s", chosen, self.peer_session_id)
        if self._on_hello is not None:
            self._pool.push_work(lambda: self._on_hello(self))
        return
