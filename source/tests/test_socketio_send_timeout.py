"""
    Regression tests for MYT-092: the receive timeout that RpcSocketServer and RpcSocketClient give DuplexSocketIO
    bounds only the wait for inbound data, never ``sendall``, so a frame that takes longer than that to send is
    delivered.
"""

import socket
import struct
import threading
import time
import unittest

from ccai.rpc.core.transport.socketio import DuplexSocketIO


class TestSendNotBoundByReceiveTimeout(unittest.TestCase):

    def setUp(self) -> None:
        self.left, self.right = socket.socketpair()
        self.reader_stop = threading.Event()
        self.received = 0
        return

    def tearDown(self) -> None:
        self.reader_stop.set()
        for sock in (self.left, self.right):
            try:
                sock.close()
            except OSError:
                pass
        return

    def _throttled_reader(self) -> None:
        # About 3 MB/s: well within any LAN, but an 8 MB frame needs more than 0.5 s.
        self.right.settimeout(0.5)
        while not self.reader_stop.is_set():
            try:
                chunk = self.right.recv(64 * 1024)
            except socket.timeout:
                continue
            except OSError:
                return
            if not chunk:
                return
            self.received += len(chunk)
            time.sleep(0.02)
        return

    def test_large_frame_to_slow_reader_is_delivered(self) -> None:
        transport = DuplexSocketIO(self.left, receive_timeout=0.5)   # the value both entry points use
        reader = threading.Thread(target=self._throttled_reader, daemon=True)
        reader.start()
        payload = b"x" * (8 * 1024 * 1024)
        transport.send_frame(payload)
        self.assertTrue(transport.is_open)
        return

    def test_receive_still_times_out_without_data(self) -> None:
        transport = DuplexSocketIO(self.left, receive_timeout=0.2)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            transport.receive_frame()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertTrue(transport.is_open)
        return

    def test_frame_split_across_timeouts_is_received_whole(self) -> None:
        receiver = DuplexSocketIO(self.left, receive_timeout=0.2)
        sender = DuplexSocketIO(self.right, receive_timeout=0.2)
        raw = struct.pack("!Q", 6) + b"abcdef"
        self.right.sendall(raw[:10])
        with self.assertRaises(TimeoutError):
            receiver.receive_frame()
        self.right.sendall(raw[10:])
        self.assertEqual(receiver.receive_frame(), b"abcdef")
        self.assertTrue(sender.is_open)
        return

    def test_socket_left_blocking(self) -> None:
        DuplexSocketIO(self.left, receive_timeout=0.5)
        self.assertIsNone(self.left.gettimeout())
        return


if __name__ == "__main__":
    unittest.main()
