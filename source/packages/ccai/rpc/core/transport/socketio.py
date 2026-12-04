"""
.. module:: socketio
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: DuplexSocketIO, the Transport over a connected socket with complete-read guarantees.

.. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []

from typing import Optional, Tuple

import selectors
import socket
import struct
import threading

from ccai.rpc.errors import TransportClosedError
from ccai.rpc.core.protocol.constants import DEFAULT_MAX_MESSAGE_SIZE, FRAME_SIZE_BYTES
from ccai.rpc.core.protocol.header import read_frame_size
from ccai.rpc.core.transport.base import Transport, Upgrader

RECV_CHUNK = 64 * 1024

# poll() has no descriptor-number limit and needs no descriptor of its own; Windows has only select().
_ReadinessSelector = getattr(selectors, "PollSelector", selectors.SelectSelector)


class DuplexSocketIO(Transport):
    """
        Length-prefixed frames over a connected socket. The socket itself stays blocking: ``receive_timeout``
        only bounds how long ``receive_frame`` waits for the socket to become readable (TimeoutError keeps the
        partial frame), and ``send_frame`` is never bounded by it, so a large frame to a slow reader is delivered
        rather than cut off. A dead peer is detected by the session's heartbeat and inactivity timeout, which
        close the transport and so end a blocked send. ``handshake_timeout`` bounds ``upgrade`` (for example a TLS
        handshake); it defaults to ``receive_timeout``.
    """

    def __init__(self, sock: socket.socket, receive_timeout: Optional[float] = None,
                 max_message_size: int = DEFAULT_MAX_MESSAGE_SIZE, handshake_timeout: Optional[float] = None) -> None:
        self._sock = sock
        self._send_lock = threading.Lock()
        self._max_message_size = max_message_size
        self._receive_timeout = receive_timeout
        self._handshake_timeout = handshake_timeout if handshake_timeout is not None else receive_timeout
        self._selector = None
        self._open = True
        self._released = False
        self._pending = bytearray()      # bytes of the frame currently being read, kept across timeouts
        self._pending_size = None
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, AttributeError):
            # TCP_NODELAY is an optional latency optimization; sockets that are not TCP (for example a
            # socketpair) reject it and still work correctly without it.
            pass
        try:
            self._local = sock.getsockname()
            self._remote = sock.getpeername()
        except OSError:
            self._local = ("", 0)
            self._remote = ("", 0)
        sock.settimeout(None)
        return

    @property
    def max_message_size(self) -> int:
        return self._max_message_size

    @max_message_size.setter
    def max_message_size(self, value: int) -> None:
        """
            Changes the largest frame accepted from the next frame header on, for example a small limit until the
            peer has completed HELLO.
        """
        self._max_message_size = value
        return

    @property
    def sock(self) -> socket.socket:
        return self._sock

    @property
    def local_address(self) -> Tuple[str, int]:
        return self._local if isinstance(self._local, tuple) and len(self._local) >= 2 else (str(self._local), 0)

    @property
    def remote_address(self) -> Tuple[str, int]:
        return self._remote if isinstance(self._remote, tuple) and len(self._remote) >= 2 else (str(self._remote), 0)

    @property
    def is_open(self) -> bool:
        return self._open

    def send_frame(self, message: bytes) -> None:
        if not self._open:
            raise TransportClosedError("send_frame on a closed transport")
        data = struct.pack("!Q", len(message)) + message
        with self._send_lock:
            try:
                self._sock.sendall(data)
            except OSError as err:
                self._open = False
                raise TransportClosedError("send failed: {}".format(err)) from err
        return

    def receive_frame(self) -> bytes:
        if not self._open:
            raise TransportClosedError("receive_frame on a closed transport")
        if self._pending_size is None:
            self._fill(FRAME_SIZE_BYTES)
            self._pending_size = read_frame_size(bytes(self._pending[:FRAME_SIZE_BYTES]), self._max_message_size)
            del self._pending[:FRAME_SIZE_BYTES]
        self._fill(self._pending_size)
        message = bytes(self._pending[:self._pending_size])
        del self._pending[:self._pending_size]
        self._pending_size = None
        return message

    def _fill(self, needed: int) -> None:
        """
            Reads until ``needed`` bytes are pending. A timeout keeps what was read so far.
        """
        while len(self._pending) < needed:
            want = min(needed - len(self._pending), RECV_CHUNK)
            if self._receive_timeout is not None and not self._wait_readable(self._receive_timeout):
                raise TimeoutError("no data received within the receive timeout")
            try:
                chunk = self._sock.recv(want)
            except socket.timeout:
                raise TimeoutError("no data received within the receive timeout") from None
            except OSError as err:
                self._open = False
                raise TransportClosedError("receive failed: {}".format(err)) from err
            if len(chunk) == 0:
                self._open = False
                raise TransportClosedError("peer closed the connection: expected {} bytes, received {}".format(
                    needed, len(self._pending)))
            self._pending.extend(chunk)
        return

    def _wait_readable(self, timeout: float) -> bool:
        """
            Waits up to ``timeout`` seconds for the socket to have data to read. A TLS socket may already hold
            decrypted bytes that the descriptor does not show, so those count as readable first.

            :param timeout: The maximum number of seconds to wait.

            :returns: True when a recv will find data (or the end of the stream), False on timeout.
        """
        pending = getattr(self._sock, "pending", None)
        if pending is not None and pending() > 0:
            return True
        try:
            if self._selector is None:
                self._selector = _ReadinessSelector()
                self._selector.register(self._sock, selectors.EVENT_READ)
            ready = self._selector.select(timeout)
        except (OSError, ValueError):
            # the socket was closed by another thread; the recv that follows reports it as a closed transport
            return True
        return len(ready) > 0

    def close(self) -> None:
        """
            Closes the socket. Safe to call more than once, and it always releases the descriptor even when
            an earlier send or receive failure already marked the transport closed.
        """
        self._open = False
        if self._released:
            return
        self._released = True
        if self._selector is not None:
            self._selector.close()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            # Best-effort; shutdown fails when the peer already disconnected, and the close below must
            # still run to release the descriptor.
            pass
        try:
            self._sock.close()
        except OSError:
            # Best-effort cleanup; a failure to close an already broken socket must not mask the error
            # that caused the transport to be closed.
            pass
        return

    def upgrade(self, upgrader: Upgrader) -> None:
        """
            Replaces the socket with ``upgrader(socket)``, for example a TLS-wrapped socket. The handshake is
            bounded by ``handshake_timeout``; the upgraded socket is left blocking like the original.
        """
        if self._selector is not None:
            self._selector.close()
            self._selector = None
        self._sock.settimeout(self._handshake_timeout)
        self._sock = upgrader(self._sock)
        self._sock.settimeout(None)
        return
