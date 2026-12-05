"""
.. module:: rpcsocketserver
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpcSocketServer, which exposes a service object on an endpoint with one session per connection.

.. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []

from typing import Callable, Dict, Optional, Tuple

import errno
import logging
import socket
import threading
import time
import uuid

from ccai.rpc.aspects import AspectsRpc, DEFAULT_RPC_ASPECTS
from ccai.rpc.endpoints import Endpoint, ServiceEndpoint
from ccai.rpc.errors import SessionError
from ccai.rpc.core.protocol.constants import DEFAULT_MAX_MESSAGE_SIZE, PRE_HELLO_MAX_MESSAGE_SIZE
from ccai.rpc.core.session.server import DuplexServerSession
from ccai.rpc.core.transport.base import Transport
from ccai.rpc.core.transport.socketio import DuplexSocketIO

Authenticator = Callable[[bytes, Tuple[str, int]], Optional[str]]

_live_servers = set()

# The default pauses of the accept loop after accept() fails while serving; descriptor exhaustion gets a longer pause.
# The pauses in effect come from the server's aspects (``accept_retry_interval``, ``accept_retry_exhausted_interval``).
ACCEPT_RETRY_SECONDS = DEFAULT_RPC_ASPECTS.accept_retry_interval
ACCEPT_RETRY_EXHAUSTED_SECONDS = DEFAULT_RPC_ASPECTS.accept_retry_exhausted_interval
_DESCRIPTOR_EXHAUSTION = {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM}


class RpcSocketServer:
    """
        Accepts connections and runs one :class:`DuplexServerSession` per connection. Each accepted connection is
        upgraded (when an upgrader is given) on its own thread, bounded by the aspects' ``connection_timeout``;
        the peer must complete HELLO within the same timeout, and frames before HELLO are limited to
        ``PRE_HELLO_MAX_MESSAGE_SIZE``. ``max_sessions``, when given, caps the number of connections being set up
        or served at once; connections beyond it are closed as they are accepted.
    """

    def __init__(self, service: object, endpoint: Endpoint, backlog: int = 16, aspects: AspectsRpc = DEFAULT_RPC_ASPECTS,
                 upgrader: Optional[Callable[[Transport], None]] = None, authenticator: Optional[Authenticator] = None,
                 on_session: Optional[Callable[[DuplexServerSession], None]] = None,
                 on_session_closed: Optional[Callable[[DuplexServerSession, BaseException], None]] = None,
                 service_name: Optional[str] = None, max_message_size: int = DEFAULT_MAX_MESSAGE_SIZE,
                 max_sessions: Optional[int] = None) -> None:
        self._service = service
        self._endpoint = (endpoint[0], int(endpoint[1]))
        self._backlog = backlog
        self._aspects = aspects
        self._upgrader = upgrader
        self._authenticator = authenticator
        self._on_session = on_session
        self._on_session_closed = on_session_closed
        self._service_name = service_name or type(service).__name__
        self._max_message_size = max_message_size
        self._max_sessions = max_sessions
        self._handshaking = 0
        self._listen_sock: Optional[socket.socket] = None
        self._bound: Optional[Endpoint] = None
        self._sessions: Dict[uuid.UUID, DuplexServerSession] = {}
        self._lock = threading.RLock()
        self._serving = False
        self._accept_thread: Optional[threading.Thread] = None
        self._listening = threading.Event()
        self.logger = logging.getLogger("ccai.rpc.server")
        return

    # ------------------------------------------------------------------ properties
    @property
    def service(self) -> object:
        return self._service

    @property
    def endpoint(self) -> Endpoint:
        return self._endpoint

    @property
    def bound_endpoint(self) -> Optional[Endpoint]:
        return self._bound

    @property
    def aspects(self) -> AspectsRpc:
        return self._aspects

    @property
    def is_serving(self) -> bool:
        return self._serving

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    @property
    def sessions(self):
        with self._lock:
            return list(self._sessions.values())

    # ------------------------------------------------------------------ lifecycle
    def _bind(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(self._endpoint)
        except OSError as err:
            sock.close()
            raise OSError("could not bind RPC server to {}:{}: {}".format(self._endpoint[0], self._endpoint[1], err)) from err
        sock.listen(self._backlog)
        self._listen_sock = sock
        self._bound = sock.getsockname()[:2]
        self._serving = True
        _live_servers.add(self)
        self._listening.set()
        self.logger.info("serving %s on %s", self._service_name, self._bound)
        return

    def start(self) -> None:
        with self._lock:
            if self._serving:
                raise SessionError("server is already serving")
            self._listening.clear()
        self._bind()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="rpc-server-accept-{}".format(self._bound[1]), daemon=True)
        self._accept_thread.start()
        return

    def serve_forever(self) -> None:
        with self._lock:
            if self._serving:
                raise SessionError("server is already serving")
        self._bind()
        self._accept_loop()
        return

    def _accept_loop(self) -> None:
        last_logged = None
        while self._serving:
            try:
                client_sock, addr = self._listen_sock.accept()
            except OSError as err:
                if not self._serving:
                    break       # stop() closed the listening socket
                # Whether a failure while serving is transient, and how long to pause, is the application's call
                # through the aspects; a failure they do not allow ends the loop and propagates.
                pause = self._accept_retry_pause(err)
                if pause is None:
                    self.logger.error("accept() on %s failed, the accept loop is ending: %s", self._bound, err)
                    raise
                now = time.monotonic()
                if last_logged is None or now - last_logged >= self._aspects.retry_logging_interval:
                    last_logged = now
                    self.logger.warning("accept() on %s failed, retrying: %s", self._bound, err)
                time.sleep(pause)
                continue
            if not self._serving:
                self._close_socket(client_sock)      # the wake-up connection made by stop()
                break
            with self._lock:
                in_use = len(self._sessions) + self._handshaking
                refuse = self._max_sessions is not None and in_use >= self._max_sessions
                if not refuse:
                    self._handshaking += 1
            if refuse:
                self.logger.warning("refusing connection from %s: %d of max_sessions=%d in use", addr, in_use, self._max_sessions)
                self._close_socket(client_sock)
                continue
            threading.Thread(target=self._handshake, args=(client_sock, addr),
                             name="rpc-server-handshake-{}".format(self._bound[1]), daemon=True).start()
        return

    def _accept_retry_pause(self, err: OSError) -> Optional[float]:
        """
            Decides, from the server's aspects, whether the accept loop may continue after ``accept()`` raised
            ``err`` while serving.

            :param err: The error ``accept()`` raised.

            :returns: The seconds to pause before accepting again, or ``None`` when the aspects do not allow the
                      loop to continue and the error must propagate.
        """
        rtnval = None
        aspects = self._aspects
        if aspects.accept_retry and (aspects.accept_retry_errnos is None or err.errno in aspects.accept_retry_errnos):
            if err.errno in _DESCRIPTOR_EXHAUSTION:
                rtnval = aspects.accept_retry_exhausted_interval
            else:
                rtnval = aspects.accept_retry_interval
        return rtnval

    def _handshake(self, client_sock: socket.socket, addr) -> None:
        """
            Runs on a per-connection thread: upgrades the connection and starts its session, so a slow or silent
            peer never holds up the accept loop.

            :param client_sock: The accepted socket.
            :param addr: The peer address, for the log.
        """
        try:
            self._accept(client_sock, addr)
        except Exception:  # noqa: BLE001
            self.logger.exception("failed to start a session for %s", addr)
            self._close_socket(client_sock)
        finally:
            with self._lock:
                self._handshaking -= 1
        return

    @staticmethod
    def _close_socket(client_sock: socket.socket) -> None:
        try:
            client_sock.close()
        except OSError:
            # Best-effort cleanup; the reason the connection is dropped was already logged and a failure to
            # close the rejected socket must not stop the accept loop.
            pass
        return

    def _accept(self, client_sock: socket.socket, addr) -> None:
        transport = DuplexSocketIO(client_sock, receive_timeout=0.5, max_message_size=min(self._max_message_size, PRE_HELLO_MAX_MESSAGE_SIZE),
                                   handshake_timeout=self._aspects.connection_timeout)
        if self._upgrader is not None:
            self._upgrader(transport)
        session = DuplexServerSession(transport, aspects=self._aspects, service=self._service, authenticator=self._authenticator,
                                      on_closed=self._session_closed, on_hello=self._session_ready,
                                      post_hello_max_message_size=self._max_message_size)
        with self._lock:
            if not self._serving:
                transport.close()
                return
            self._sessions[session.session_id] = session
        session.start()
        return

    def _session_ready(self, session: DuplexServerSession) -> None:
        if self._on_session is not None:
            try:
                self._on_session(session)
            except Exception:  # noqa: BLE001
                self.logger.exception("on_session callback raised")
        return

    def _session_closed(self, session: DuplexServerSession, reason: BaseException) -> None:
        with self._lock:
            self._sessions.pop(session.session_id, None)
        if self._on_session_closed is not None:
            try:
                self._on_session_closed(session, reason)
            except Exception:  # noqa: BLE001
                self.logger.exception("on_session_closed callback raised")
        return

    def stop(self, timeout: Optional[float] = 5.0) -> int:
        with self._lock:
            if not self._serving:
                return 0
            self._serving = False
            sessions = list(self._sessions.values())
        if self._listen_sock is not None:
            try:
                self._listen_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                # Best-effort; a listening socket is not connected on every platform, and the wake-up
                # connection and close below still stop the accept loop.
                pass
            if self._accept_thread is not None and self._accept_thread.is_alive() and self._bound is not None:
                # a blocked accept() does not always wake on close; a throwaway connection guarantees it
                try:
                    socket.create_connection(("127.0.0.1" if self._bound[0] in ("0.0.0.0", "") else self._bound[0], self._bound[1]), timeout=0.5).close()
                except OSError:
                    # The wake-up connection is only a nudge; a refused connection means the accept loop has
                    # already stopped listening.
                    pass
            try:
                self._listen_sock.close()
            except OSError:
                # Best-effort cleanup; stopping must continue on to close the sessions.
                pass
        for session in sessions:
            try:
                session.close(timeout=timeout)
            except Exception:  # noqa: BLE001
                self.logger.exception("closing session %s failed", session.session_id)
        if self._accept_thread is not None and self._accept_thread is not threading.current_thread():
            self._accept_thread.join(timeout=timeout)
        _live_servers.discard(self)
        self.logger.info("stopped %s on %s, closed %d session(s)", self._service_name, self._bound, len(sessions))
        return len(sessions)

    def __enter__(self) -> "RpcSocketServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
        return None

    # ------------------------------------------------------------------ diagnostics
    def advertise(self) -> ServiceEndpoint:
        host, port = self._bound if self._bound is not None else self._endpoint
        return ServiceEndpoint(host=host, port=port, service_name=self._service_name)

    def describe(self) -> dict:
        return {"service": self._service_name, "endpoint": self._endpoint, "bound": self._bound, "serving": self._serving,
                "sessions": [s.describe() for s in self.sessions]}
