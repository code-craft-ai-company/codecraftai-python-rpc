"""
    Session-level regression tests over an in-process socket pair (no network):

    - MYT-431: completed asynchronous calls are dropped from ``session._futures`` (including heartbeat renewals),
      and an asynchronous call with no reply fails with CompletionTimeout at its deadline.
    - MYT-432: future done-callbacks run on a dispatch worker, so a callback may call the peer.
    - MYT-433: a handler raising a BaseException answers the caller; SemanticError and ConfigurationError reach the
      caller unchanged and the worker survives; SystemExit closes the session.
    - MYT-769: ``RemoteProxy.__exit__`` forwards the exception and suppresses it only when the remote side says so.
"""

import threading
import time
import unittest

from ccai.errors.exceptions import ConfigurationError, SemanticError

from ccai.rpc.errors import CompletionTimeout, RemoteError
from ccai.rpc.core.dispatch.lanes import TargetLane

from helpers import FAST, Service, SessionPair


class TestCompletedFuturesAreForgotten(unittest.TestCase):

    def setUp(self) -> None:
        self.pair = SessionPair().start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_async_calls_do_not_accumulate(self) -> None:
        svc = self.pair.proxy()
        futures = [svc.rpc_call_async("add", i, 1) for i in range(50)]
        self.assertEqual([f.result(timeout=3) for f in futures], [i + 1 for i in range(50)])
        time.sleep(0.1)
        self.assertEqual(len(self.pair.client._futures), 0)
        return

    def test_heartbeat_renewals_do_not_accumulate(self) -> None:
        helper = self.pair.proxy().get_helper()          # a live by-reference proxy makes the heartbeat renew
        time.sleep(1.5)                                   # FAST: heartbeat_interval 0.2 s -> about 7 renewals
        self.assertIsNotNone(helper)
        self.assertLessEqual(len(self.pair.client._futures), 1)
        return


class TestOverdueFuturesExpire(unittest.TestCase):

    def setUp(self) -> None:
        self.pair = SessionPair(aspects=FAST.replace(completion_timeout=0.5)).start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_async_call_without_reply_times_out(self) -> None:
        future = self.pair.proxy().rpc_call_async("sleep", 2.0)
        with self.assertRaises(CompletionTimeout):
            future.result(timeout=2.0)
        return

    def test_expired_call_is_forgotten(self) -> None:
        future = self.pair.proxy().rpc_call_async("sleep", 2.0)
        future.wait(timeout=2.0)
        self.assertNotIn(future.correlation_id, self.pair.client._futures)
        self.assertNotIn(future.correlation_id, self.pair.client._waiters)
        return


class TestDoneCallbacksLeaveReceiveThreadFree(unittest.TestCase):

    def setUp(self) -> None:
        self.pair = SessionPair(aspects=FAST.replace(completion_timeout=1.5)).start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_done_callback_may_call_the_peer(self) -> None:
        svc = self.pair.proxy()
        seen = {}
        finished = threading.Event()

        def on_done(fut) -> None:
            seen["thread"] = threading.current_thread().name
            try:
                seen["result"] = svc.add(2, 3)
            except Exception as err:  # noqa: BLE001 - recorded for the assertion
                seen["result"] = type(err).__name__
            finished.set()
            return

        future = svc.rpc_call_async("add", 1, 1)
        future.add_done_callback(on_done)
        self.assertTrue(finished.wait(timeout=5))
        self.assertEqual(seen["result"], 5)
        self.assertNotIn("-recv-", seen["thread"])
        return


class RaisingService(Service):

    def misuse(self):
        raise SemanticError("service misused")

    def misconfigured(self):
        raise ConfigurationError("service misconfigured")

    def exit_now(self):
        raise SystemExit("handler asked to exit")

    def odd_base_exception(self):
        raise OddBaseException("not an Exception")


class OddBaseException(BaseException):
    pass


class TestBaseExceptionInHandler(unittest.TestCase):

    def setUp(self) -> None:
        aspects = FAST.replace(completion_timeout=1.5, dispatch_min_workers=2, dispatch_max_workers=2)
        self.pair = SessionPair(aspects=aspects, service=RaisingService()).start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_semantic_error_reaches_the_caller(self) -> None:
        svc = self.pair.proxy()
        with self.assertRaises(SemanticError):
            svc.misuse()
        return

    def test_configuration_error_reaches_the_caller(self) -> None:
        svc = self.pair.proxy()
        with self.assertRaises(ConfigurationError):
            svc.misconfigured()
        return

    def test_dispatch_workers_survive_semantic_errors(self) -> None:
        svc = self.pair.proxy()
        for _ in range(3):
            with self.assertRaises(SemanticError):
                svc.misuse()
        alive = [w for w in self.pair.server._pool.describe()["workers"] if w["running"]]
        self.assertEqual(len(alive), 2)
        self.assertEqual(svc.add(1, 2), 3)
        return

    def test_other_base_exception_answers_caller_and_worker_is_replaced(self) -> None:
        svc = self.pair.proxy()
        escaped = []
        previous_hook = threading.excepthook
        threading.excepthook = lambda args: escaped.append(args.exc_type)
        try:
            with self.assertLogs("ccai.rpc.dispatch", level="ERROR"):
                for _ in range(3):
                    with self.assertRaises(RemoteError):
                        svc.odd_base_exception()
            self.assertEqual(svc.add(1, 2), 3)
        finally:
            threading.excepthook = previous_hook
        self.assertIn(OddBaseException, escaped)          # the worker thread was ended by it, not swallowed
        return

    def test_system_exit_answers_caller_then_closes_session(self) -> None:
        svc = self.pair.proxy()
        with self.assertLogs("ccai.rpc", level="ERROR"):
            with self.assertRaises(RemoteError) as caught:
                svc.exit_now()
            self.assertTrue(self.pair.server._closed_event.wait(timeout=3))
        self.assertEqual(caught.exception.remote_type_name, "builtins.SystemExit")
        return


class TestLaneReleasedOnBaseException(unittest.TestCase):

    def test_lane_is_free_after_a_base_exception(self) -> None:
        lane = TargetLane()

        def work() -> None:
            raise OddBaseException("ends the holder")

        with self.assertRaises(OddBaseException):
            lane.run(work)
        self.assertFalse(lane.busy)
        return

    def test_work_queued_behind_the_failure_runs_first(self) -> None:
        lane = TargetLane()
        order = []

        def work() -> None:
            lane.run(lambda: order.append("queued"))
            raise OddBaseException("ends the holder")

        with self.assertRaises(OddBaseException):
            lane.run(work)
        lane.run(lambda: order.append("new"))
        self.assertEqual(order, ["queued", "new"])
        return


class RecordingContext:

    def __init__(self) -> None:
        self.exit_args = None
        return

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exit_args = (exc_type, exc, tb)
        # Truthy only for what it believes is a clean exit (for example a status flag). Told about the exception
        # it returns False; told (None, None, None) its truthy result silently suppresses the caller's exception.
        return exc is None


class ContextService(Service):

    def __init__(self) -> None:
        super().__init__()
        self.manager = RecordingContext()
        return

    def get_manager(self):
        return self.manager


class TestRemoteContextManagerExit(unittest.TestCase):

    def setUp(self) -> None:
        self.service = ContextService()
        self.pair = SessionPair(service=self.service).start()
        return

    def tearDown(self) -> None:
        self.pair.close()
        return

    def test_exit_receives_the_exception(self) -> None:
        manager = self.pair.proxy().get_manager()
        try:
            with manager:
                raise RuntimeError("rollback please")
        except RuntimeError:
            pass
        self.assertIsNotNone(self.service.manager.exit_args[1])
        return

    def test_remote_truthy_exit_does_not_suppress_local_exception(self) -> None:
        manager = self.pair.proxy().get_manager()
        with self.assertRaises(RuntimeError):
            with manager:
                raise RuntimeError("must propagate")
        return

    def test_exit_receives_the_exception_type_name(self) -> None:
        manager = self.pair.proxy().get_manager()
        try:
            with manager:
                raise RuntimeError("rollback please")
        except RuntimeError:
            pass
        self.assertEqual(self.service.manager.exit_args[0], "builtins.RuntimeError")
        return

    def test_clean_exit_forwards_nothing(self) -> None:
        manager = self.pair.proxy().get_manager()
        with manager:
            pass
        self.assertEqual(self.service.manager.exit_args, (None, None, None))
        return

    def test_remote_truthy_exit_for_the_exception_suppresses_it(self) -> None:
        self.service.manager = SuppressingContext()
        manager = self.pair.proxy().get_manager()
        with manager:
            raise RuntimeError("suppressed by the remote manager")
        return


class SuppressingContext(RecordingContext):

    def __exit__(self, exc_type, exc, tb):
        super().__exit__(exc_type, exc, tb)
        return True


if __name__ == "__main__":
    unittest.main()
