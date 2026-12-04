"""
    Regression tests for dispatch pool growth and worker replacement:

    - MYT-091: the pool grows when no worker is idle (not only past ``highwater``), so with every worker busy the
      next request still runs and two concurrent re-entrant chains complete.
    - MYT-433: a looper whose thread is ended by a BaseException is replaced while the pool runs.
"""

import threading
import time
import unittest

from ccai.rpc.core.looper import Looper
from ccai.rpc.core.looperpool import LooperPool
from ccai.rpc.core.proxy.wrappers import by_ref

from helpers import FAST, SessionPair


class GatedLooper(Looper):
    """
        Packets named 'block' wait on the gate; any other packet is recorded immediately.
    """

    gate = threading.Event()
    done = []

    def loop(self, packet) -> None:
        if packet == "block":
            GatedLooper.gate.wait(timeout=5)
        elif packet == "die":
            raise SystemExit("worker told to exit")
        else:
            GatedLooper.done.append(packet)
        return


class TestPoolGrowsWhenNoWorkerIsIdle(unittest.TestCase):

    def setUp(self) -> None:
        GatedLooper.gate = threading.Event()
        GatedLooper.done = []
        self.pool = LooperPool(GatedLooper, group_name="growth", min_loopers=2, max_loopers=8, highwater=4, daemon=True)
        self.pool.start_pool()
        return

    def tearDown(self) -> None:
        GatedLooper.gate.set()
        self.pool.shutdown(timeout=5)
        return

    def test_third_packet_runs_while_two_workers_are_busy(self) -> None:
        self.pool.push_work("block")
        self.pool.push_work("block")
        time.sleep(0.1)
        self.pool.push_work("quick")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and "quick" not in GatedLooper.done:
            time.sleep(0.02)
        self.assertIn("quick", GatedLooper.done, "pool of {} busy workers did not grow (max 8)".format(self.pool.worker_count))
        return

    def test_pool_does_not_grow_while_a_worker_is_idle(self) -> None:
        self.pool.push_work("block")
        time.sleep(0.1)
        self.pool.push_work("quick")
        self.assertEqual(self.pool.worker_count, 2)
        return

    def test_growth_stops_at_max_loopers(self) -> None:
        for _ in range(12):
            self.pool.push_work("block")
        self.assertEqual(self.pool.worker_count, 8)
        return


class TestDeadLooperIsReplaced(unittest.TestCase):

    def setUp(self) -> None:
        GatedLooper.gate = threading.Event()
        GatedLooper.done = []
        self.pool = LooperPool(GatedLooper, group_name="replace", min_loopers=2, max_loopers=2, highwater=4, daemon=True)
        self.pool.start_pool()
        return

    def tearDown(self) -> None:
        GatedLooper.gate.set()
        self.pool.shutdown(timeout=5)
        return

    def test_pool_keeps_its_workers_after_a_base_exception(self) -> None:
        with self.assertLogs("ccai.rpc.dispatch", level="ERROR"):
            self.pool.push_work("die")
            self.pool.push_work("die")
            time.sleep(0.3)
        self.assertEqual(self._running_workers(), 2)
        return

    def test_work_runs_after_every_original_worker_died(self) -> None:
        with self.assertLogs("ccai.rpc.dispatch", level="ERROR"):
            self.pool.push_work("die")
            self.pool.push_work("die")
            self.pool.push_work("quick")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and "quick" not in GatedLooper.done:
                time.sleep(0.02)
        self.assertIn("quick", GatedLooper.done)
        return

    def _running_workers(self) -> int:
        return len([w for w in self.pool.describe()["workers"] if w["running"]])


@by_ref
class PingBack:

    def __init__(self, service) -> None:
        self.service = service
        return

    def ping_back(self):
        return self.service.inner()


class ReentrantService:

    def __init__(self) -> None:
        self.barrier = threading.Barrier(2, timeout=3)
        return

    def outer(self, callback):
        # Both chains hold a server worker at the same time before calling back, as in a real overlap.
        self.barrier.wait()
        return callback.ping_back()

    def inner(self):
        return "inner-ok"


class TestConcurrentReentrantChains(unittest.TestCase):

    def setUp(self) -> None:
        aspects = FAST.replace(dispatch_min_workers=2, dispatch_max_workers=8, dispatch_highwater=4, completion_timeout=3.0)
        self.pair = SessionPair(aspects=aspects, service=ReentrantService()).start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_two_concurrent_reentrant_chains_complete(self) -> None:
        svc = self.pair.proxy()
        results = []

        def chain() -> None:
            try:
                results.append(svc.outer(PingBack(svc)))
            except Exception as err:  # noqa: BLE001 - recorded for the assertion
                results.append(type(err).__name__)
            return

        threads = [threading.Thread(target=chain, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(results, ["inner-ok", "inner-ok"])
        return


if __name__ == "__main__":
    unittest.main()
