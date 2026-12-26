"""Unit and Redis round-trip regression tests for judge/worker.py and judge/judging.py.

Pure and fast: no real Redis or sandbox required. Run directly or via pytest:

    python3 tests/test_worker_redis.py
    pytest tests/test_worker_redis.py
"""

import asyncio
import json
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))

# Allow running pure unit tests even when redis-py is not installed on the host.
if "redis.asyncio" not in sys.modules:
    try:
        import redis.asyncio  # noqa: F401
    except ModuleNotFoundError:
        redis_mod = types.ModuleType("redis")
        aioredis_mod = types.ModuleType("redis.asyncio")

        class _StubRedis:
            pass

        class _StubResponseError(Exception):
            pass

        aioredis_mod.Redis = _StubRedis
        aioredis_mod.ResponseError = _StubResponseError
        redis_mod.asyncio = aioredis_mod
        sys.modules["redis"] = redis_mod
        sys.modules["redis.asyncio"] = aioredis_mod

import judging  # noqa: E402
import worker  # noqa: E402
from sandbox import RunResult  # noqa: E402


def _make_run_result() -> RunResult:
    return RunResult(
        exit_code=0,
        signal=None,
        timed_out=False,
        killed=None,
        instructions=1_000_000,
        measurement="full",
        accounting="cgroup",
        cpu_ms=1,
        wall_ms=1,
        peak_kb=1024,
        raw="{}",
    )


def _make_problem_dir(root: Path, slug: str, num_tests: int) -> None:
    pdir = root / slug
    pdir.mkdir(parents=True, exist_ok=True)
    tier1 = [f"{i:02d}" for i in range(1, min(3, num_tests) + 1)]
    tier2 = [f"{i:02d}" for i in range(min(3, num_tests) + 1, num_tests + 1)]
    (pdir / "manifest.json").write_text(json.dumps({
        "tier1": tier1,
        "tier2": tier2,
        "checker": "diff",
    }))
    for name in tier1 + tier2:
        (pdir / f"{name}.in").write_text("1\n")
        (pdir / f"{name}.out").write_text("ok\n")


def _stub_sandbox_ok(workdir, argv, *, stdin_path, stdout_path, stderr_path, **kwargs):
    # Write expected output for run steps; compile step ignores stdout.
    Path(stdout_path).write_text("ok\n")
    Path(stderr_path).write_text("")
    return _make_run_result()


def _sample_fields(sub_id: str = "sub-1", slug: str = "prob") -> dict:
    return {
        "submission_id": sub_id,
        "problem_slug": slug,
        "time_limit_ms": "1000",
        "memory_limit_kb": str(256 * 1024),
        "language": "python",
        "code": "print('ok')\n",
    }


class FakePipeline:
    def __init__(self, redis: "FakeRedis", *, transaction: bool):
        self.redis = redis
        self.transaction = transaction
        self.commands: list[tuple[str, tuple, dict]] = []

    async def __aenter__(self) -> "FakePipeline":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def xadd(self, stream: str, fields: dict, **kwargs):
        self.commands.append(("xadd", (stream, dict(fields)), dict(kwargs)))
        return self

    def xack(self, stream: str, group: str, msg_id: str):
        self.commands.append(("xack", (stream, group, msg_id), {}))
        return self

    async def execute(self):
        self.redis.blocking_round_trips += 1
        self.redis.events.append(("pipeline_execute", self.transaction, list(self.commands)))
        if self.redis.pipeline_error is not None:
            raise self.redis.pipeline_error
        results = []
        for cmd, args, kwargs in self.commands:
            if cmd == "xadd":
                stream, fields = args
                self.redis.verdict_writes.append((stream, fields, kwargs))
                results.append("1-0")
            elif cmd == "xack":
                self.redis.acks.append(args)
                results.append(1)
        return results


class FakeRedis:
    def __init__(
        self,
        *,
        progress_delay: float = 0.0,
        progress_error: Exception | None = None,
        pipeline_error: Exception | None = None,
        reclaim_responses: list | None = None,
        readgroup_responses: list | None = None,
    ):
        self.progress_delay = progress_delay
        self.progress_error = progress_error
        self.pipeline_error = pipeline_error
        self.reclaim_responses = list(reclaim_responses or [])
        self.readgroup_responses = list(readgroup_responses or [])

        self.blocking_round_trips = 0
        self.progress_writes: list[tuple[str, dict, dict]] = []
        self.verdict_writes: list[tuple[str, dict, dict]] = []
        self.acks: list[tuple[str, str, str]] = []
        self.events: list[tuple] = []
        self.xautoclaim_calls = 0
        self.xreadgroup_calls = 0
        self.in_flight_progress = 0
        self.max_in_flight_progress = 0
        self.progress_started = asyncio.Event()
        self.progress_release: asyncio.Event | None = None

    def pipeline(self, *, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self, transaction=transaction)

    async def xadd(self, stream: str, fields: dict, **kwargs):
        if stream == worker.PROGRESS:
            self.in_flight_progress += 1
            self.max_in_flight_progress = max(
                self.max_in_flight_progress, self.in_flight_progress
            )
            self.progress_started.set()
            try:
                if self.progress_release is not None:
                    await self.progress_release.wait()
                elif self.progress_delay > 0:
                    await asyncio.sleep(self.progress_delay)
                if self.progress_error is not None:
                    raise self.progress_error
                self.progress_writes.append((stream, dict(fields), dict(kwargs)))
                self.events.append(("xadd_progress", dict(fields)))
                return "0-1"
            finally:
                self.in_flight_progress -= 1
        self.blocking_round_trips += 1
        self.verdict_writes.append((stream, dict(fields), dict(kwargs)))
        self.events.append(("xadd", stream, dict(fields)))
        return "1-0"

    async def xack(self, stream: str, group: str, msg_id: str):
        self.blocking_round_trips += 1
        self.acks.append((stream, group, msg_id))
        self.events.append(("xack", stream, group, msg_id))
        return 1

    async def xautoclaim(self, stream: str, group: str, consumer: str, **kwargs):
        self.blocking_round_trips += 1
        self.xautoclaim_calls += 1
        self.events.append(("xautoclaim", kwargs))
        if self.reclaim_responses:
            return self.reclaim_responses.pop(0)
        return ("0-0", [])

    async def xreadgroup(self, group: str, consumer: str, streams: dict, **kwargs):
        self.blocking_round_trips += 1
        self.xreadgroup_calls += 1
        self.events.append(("xreadgroup", streams, kwargs))
        if self.readgroup_responses:
            return self.readgroup_responses.pop(0)
        return []


def test_judge_submission_skips_final_n_of_n_progress():
    """judge_submission() must emit 0/N .. (N-1)/N and never N/N on AC."""
    orig_dir = judging.TESTCASES_DIR
    orig_run = judging.run_sandboxed
    try:
        with tempfile.TemporaryDirectory() as tmp:
            judging.TESTCASES_DIR = Path(tmp)
            _make_problem_dir(judging.TESTCASES_DIR, "p30", 30)

            async def fake_run(*args, **kwargs):
                return _stub_sandbox_ok(*args, **kwargs)

            judging.run_sandboxed = fake_run

            seen: list[tuple[int, int]] = []

            async def on_progress(passed: int, total: int) -> None:
                seen.append((passed, total))

            verdict = asyncio.run(
                judging.judge_submission(_sample_fields(slug="p30"), on_progress)
            )
            assert verdict["verdict"] == "AC"
            assert verdict["tests_passed"] == "30"
            assert verdict["tests_total"] == "30"
            assert seen == [(i, 30) for i in range(30)]
            assert (30, 30) not in seen
    finally:
        judging.TESTCASES_DIR = orig_dir
        judging.run_sandboxed = orig_run


def test_handle_30_tests_one_pipeline_round_trip_and_zero_blocking_progress():
    """handle() executes 1 pipelined verdict+ack RT and 0 blocking progress RTs."""
    orig_dir = judging.TESTCASES_DIR
    orig_run = judging.run_sandboxed
    try:
        with tempfile.TemporaryDirectory() as tmp:
            judging.TESTCASES_DIR = Path(tmp)
            _make_problem_dir(judging.TESTCASES_DIR, "p30", 30)

            async def fake_run(*args, **kwargs):
                return _stub_sandbox_ok(*args, **kwargs)

            judging.run_sandboxed = fake_run

            async def go():
                # Even if progress Redis writes block indefinitely, handle() must
                # finish judging without waiting on them and cancel before verdict.
                r = FakeRedis()
                r.progress_release = asyncio.Event()  # never released
                await worker.handle(r, "100-0", _sample_fields("sub-30", "p30"))
                return r

            r = asyncio.run(go())
            assert r.blocking_round_trips == 1, r.blocking_round_trips
            assert len(r.verdict_writes) == 1
            stream, vfields, vkwargs = r.verdict_writes[0]
            assert stream == worker.VERDICTS
            assert vfields["submission_id"] == "sub-30"
            assert vfields["verdict"] == "AC"
            assert vfields["tests_passed"] == "30"
            assert vfields["tests_total"] == "30"
            assert vkwargs == {"maxlen": worker.VERDICTS_MAXLEN, "approximate": True}
            assert r.acks == [(worker.SUBMISSIONS, worker.JUDGE_GROUP, "100-0")]
            pipe_events = [e for e in r.events if e[0] == "pipeline_execute"]
            assert len(pipe_events) == 1
            assert pipe_events[0][1] is True  # transaction=True
            assert r.max_in_flight_progress <= 1
    finally:
        judging.TESTCASES_DIR = orig_dir
        judging.run_sandboxed = orig_run


def test_coalescing_progress_and_cancellation_before_verdict():
    """Slow xadd(PROGRESS) coalesces intermediate ticks and stops before VERDICTS."""
    orig_judge = worker.judge_submission
    try:
        async def go():
            r = FakeRedis()
            gate1 = asyncio.Event()
            r.progress_release = gate1

            async def fake_judge(fields: dict, on_progress=None) -> dict:
                # Emit 0/10 and let the background task start its first slow XADD.
                await on_progress(0, 10)
                await asyncio.wait_for(r.progress_started.wait(), timeout=1.0)
                # While XADD(0/10) is in flight, fire 1..7 rapidly; they must
                # coalesce into a single latest tick (7/10).
                for p in range(1, 8):
                    await on_progress(p, 10)
                # Release first XADD and let the coalesced (7/10) complete.
                r.progress_release = None
                gate1.set()
                for _ in range(10):
                    if len(r.progress_writes) >= 2:
                        break
                    await asyncio.sleep(0)
                # Now block the next XADD (8/10) and immediately finish judging;
                # handle() must cancel it before publishing VERDICTS.
                r.progress_release = asyncio.Event()
                await on_progress(8, 10)
                await asyncio.sleep(0)
                return {
                    "submission_id": fields["submission_id"],
                    "verdict": "AC",
                    "tests_passed": "10",
                    "tests_total": "10",
                    "detail": "",
                }

            worker.judge_submission = fake_judge
            await worker.handle(r, "200-0", _sample_fields("sub-coal"))
            return r

        r = asyncio.run(go())
        published = [
            (int(f["tests_passed"]), int(f["tests_total"]))
            for _s, f, _kw in r.progress_writes
        ]
        # 0/10 was sent first; 1..6 coalesced into 7/10; 8/10 was cancelled.
        assert published == [(0, 10), (7, 10)], published
        assert r.max_in_flight_progress == 1
        # Verify no progress write occurred after pipeline_execute (verdict).
        event_kinds = [e[0] for e in r.events]
        verdict_idx = event_kinds.index("pipeline_execute")
        assert "xadd_progress" not in event_kinds[verdict_idx + 1:]
        assert r.progress_writes[0][2] == {"maxlen": 2000, "approximate": True}
    finally:
        worker.judge_submission = orig_judge


def test_progress_errors_are_suppressed():
    """Redis failures on progress XADD must never interrupt judging or verdicts."""
    orig_judge = worker.judge_submission
    try:
        async def go():
            r = FakeRedis(progress_error=RuntimeError("redis hiccup"))

            async def fake_judge(fields: dict, on_progress=None) -> dict:
                await on_progress(0, 5)
                await asyncio.sleep(0)
                await on_progress(1, 5)
                await asyncio.sleep(0)
                return {
                    "submission_id": fields["submission_id"],
                    "verdict": "AC",
                    "tests_passed": "5",
                    "tests_total": "5",
                    "detail": "",
                }

            worker.judge_submission = fake_judge
            await worker.handle(r, "201-0", _sample_fields("sub-err"))
            return r

        r = asyncio.run(go())
        assert len(r.verdict_writes) == 1
        assert r.verdict_writes[0][1]["verdict"] == "AC"
        assert r.acks == [(worker.SUBMISSIONS, worker.JUDGE_GROUP, "201-0")]
    finally:
        worker.judge_submission = orig_judge


def test_worker_loop_throttles_xautoclaim():
    """Worker loop skips xautoclaim within interval and runs on expiry or idle timeout."""
    orig_judge = worker.judge_submission
    try:
        async def fake_judge(fields: dict, on_progress=None) -> dict:
            return {
                "submission_id": fields["submission_id"],
                "verdict": "AC",
                "tests_passed": "1",
                "tests_total": "1",
                "detail": "",
            }

        worker.judge_submission = fake_judge

        now = [100.0]

        def fake_clock() -> float:
            return now[0]

        msg = lambda i: [(worker.SUBMISSIONS, [(f"{i}-0", _sample_fields(f"s-{i}"))])]

        # Iteration 1 (t=100): initial xautoclaim -> empty; xreadgroup -> s-1
        # Iteration 2 (t=105): within 15s -> skip xautoclaim; xreadgroup -> s-2
        # Iteration 3 (t=110): within 15s -> skip xautoclaim; xreadgroup -> s-3
        # Iteration 4 (t=116): >=15s elapsed -> xautoclaim; xreadgroup -> empty (idle)
        # Iteration 5 (t=117): after idle timeout -> xautoclaim even within 15s; xreadgroup -> s-4
        r = FakeRedis(
            readgroup_responses=[msg(1), msg(2), msg(3), [], msg(4)],
        )

        # Advance fake clock each time xreadgroup is called to simulate wall time.
        orig_xreadgroup = r.xreadgroup
        times_after_read = [105.0, 110.0, 116.0, 117.0, 118.0]

        async def timed_xreadgroup(*args, **kwargs):
            res = await orig_xreadgroup(*args, **kwargs)
            if times_after_read:
                now[0] = times_after_read.pop(0)
            return res

        r.xreadgroup = timed_xreadgroup

        asyncio.run(
            worker.run_worker_loop(
                r,
                reclaim_interval_s=15.0,
                clock=fake_clock,
                max_iterations=5,
            )
        )

        # xautoclaim should run on iterations 1 (startup), 4 (interval elapsed),
        # and 5 (after idle xreadgroup timeout) — NOT on iterations 2 or 3.
        assert r.xautoclaim_calls == 3, r.xautoclaim_calls
        assert r.xreadgroup_calls == 5, r.xreadgroup_calls
        assert len(r.verdict_writes) == 4
    finally:
        worker.judge_submission = orig_judge


def test_round_trips_drop_from_n_plus_5_to_2():
    """Instrumented before-vs-after check: blocking RTs drop from N + 5 to 2."""
    orig_dir = judging.TESTCASES_DIR
    orig_run = judging.run_sandboxed
    try:
        with tempfile.TemporaryDirectory() as tmp:
            judging.TESTCASES_DIR = Path(tmp)

            async def fake_run(*args, **kwargs):
                return _stub_sandbox_ok(*args, **kwargs)

            judging.run_sandboxed = fake_run

            for n_tests in (16, 30):
                slug = f"prob-{n_tests}"
                _make_problem_dir(judging.TESTCASES_DIR, slug, n_tests)
                fields = _sample_fields(f"sub-{n_tests}", slug)

                # Legacy hot-path round-trips per accepted submission:
                #   1 xautoclaim + 1 xreadgroup + (N + 1) inline progress xadd
                #   + 1 verdict xadd + 1 xack = N + 5
                legacy_round_trips = 1 + 1 + (n_tests + 1) + 1 + 1
                assert legacy_round_trips == n_tests + 5

                # Optimized worker loop across 2 consecutive submissions within
                # the reclaim interval:
                #   Iteration 1: xautoclaim (1) + xreadgroup (1) + pipeline (1) = 3
                #   Iteration 2 (steady state): xreadgroup (1) + pipeline (1) = 2
                r = FakeRedis(
                    readgroup_responses=[
                        [(worker.SUBMISSIONS, [("1-0", fields)])],
                        [(worker.SUBMISSIONS, [("2-0", fields)])],
                    ]
                )
                per_iter_rts: list[int] = []
                orig_handle = worker.handle

                async def tracking_handle(redis_client, msg_id, f):
                    before = redis_client.blocking_round_trips
                    await orig_handle(redis_client, msg_id, f)
                    # +1 for the xreadgroup that delivered this message
                    per_iter_rts.append(redis_client.blocking_round_trips - before + 1)

                worker.handle = tracking_handle
                try:
                    asyncio.run(
                        worker.run_worker_loop(
                            r,
                            reclaim_interval_s=15.0,
                            clock=lambda: 10.0,
                            max_iterations=2,
                        )
                    )
                finally:
                    worker.handle = orig_handle

                assert r.xautoclaim_calls == 1
                assert r.xreadgroup_calls == 2
                assert r.blocking_round_trips == 5  # 3 on iter 1 + 2 on iter 2
                steady_state_rts = r.blocking_round_trips - 3
                assert steady_state_rts == 2, steady_state_rts
                assert per_iter_rts == [2, 2], per_iter_rts
                assert legacy_round_trips - steady_state_rts == n_tests + 3
    finally:
        judging.TESTCASES_DIR = orig_dir
        judging.run_sandboxed = orig_run


def test_empty_fields_and_pipeline_failure_crash_safety():
    """Empty/trimmed messages ack cleanly; failed verdict pipeline never acks."""
    orig_judge = worker.judge_submission
    try:
        # 1. Empty/trimmed message: acks without judging or verdict write.
        r_empty = FakeRedis()
        asyncio.run(worker.handle(r_empty, "300-0", {}))
        assert r_empty.acks == [(worker.SUBMISSIONS, worker.JUDGE_GROUP, "300-0")]
        assert r_empty.verdict_writes == []
        assert r_empty.progress_writes == []

        # 2. Failed verdict pipeline: raises and does not ack SUBMISSIONS.
        async def fake_judge(fields: dict, on_progress=None) -> dict:
            return {
                "submission_id": fields["submission_id"],
                "verdict": "AC",
                "tests_passed": "1",
                "tests_total": "1",
                "detail": "",
            }

        worker.judge_submission = fake_judge
        r_fail = FakeRedis(pipeline_error=RuntimeError("OOM command not allowed"))
        try:
            asyncio.run(worker.handle(r_fail, "301-0", _sample_fields("sub-fail")))
        except RuntimeError as e:
            assert "OOM" in str(e)
        else:
            raise AssertionError("expected pipeline failure to propagate")
        assert r_fail.acks == []
        assert r_fail.verdict_writes == []
    finally:
        worker.judge_submission = orig_judge


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"  {name} ok")
    print("\nWORKER REDIS TESTS PASSED")


if __name__ == "__main__":
    main()
