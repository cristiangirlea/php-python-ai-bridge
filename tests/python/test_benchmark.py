"""scripts/benchmark.py times one job at a time against a running worker.

These check offline, in simulated time, how it follows a job to its end and what it counts as the job's time; the
measurement itself needs running workers and is informational.
"""

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("benchmark_script", REPO / "scripts" / "benchmark.py")
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)

JOB = "a" * 32
POST_S, GET_S = 0.25, 0.01
TIMEOUT_S = 120


class RunOnceTests(unittest.TestCase):
    def polled(self, *states, post_s=POST_S, progress=None):
        """Runs a job whose replies carry these states, the last one repeating, each request taking its time on a
        simulated clock: how it ended (its measured time, or the message the run stopped with), the clock at the end
        and the number of polls."""
        now, polls = [0.0], []

        def sleep(seconds):
            now[0] += seconds

        def call(_base, method, path, body=None):
            if method == "GET":
                self.assertEqual(path, "/v1/jobs/" + JOB)
                polls.append(path)
                self.assertLess(len(polls), 5000, "the wait never ends")
                now[0] += GET_S
            else:
                self.assertEqual(body["timeout_ms"], TIMEOUT_S * 1000)
                now[0] += post_s
            status = states[min(len(polls), len(states) - 1)]
            return {"id": JOB, "status": status, "progress": progress,
                    "error": {"code": "task_failed", "message": "Task failed"} if status == "failed" else None}

        clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
        with mock.patch.object(benchmark, "call", side_effect=call), mock.patch.object(benchmark, "time", clock):
            try:
                ended = benchmark.run_once("http://worker", "embed", {"texts": ["secret text"]})
            except SystemExit as stopped:
                ended = str(stopped)
                self.assertNotIn("secret text", ended)
        return ended, now[0], len(polls)

    def test_a_job_s_time_runs_from_before_its_submission_to_the_poll_that_sees_its_end(self):
        self.assertEqual(self.polled("succeeded"), (POST_S, POST_S, 0))
        elapsed, now, polls = self.polled("queued", "queued", "running", "running", "succeeded",
                                          progress={"completed": 2, "total": 2})
        self.assertEqual(polls, 4)
        self.assertEqual(elapsed, now)
        self.assertAlmostEqual(elapsed, POST_S + 4 * (benchmark.POLL_S + GET_S))

    def test_a_job_that_ends_otherwise_stops_the_run_with_its_state(self):
        for status in ("failed", "timed_out", "cancelled"):
            with self.subTest(status=status):
                ended, _, polls = self.polled("queued", "running", status)
                self.assertTrue(ended.startswith(f"embed did not succeed cleanly: {status}"), ended)
                self.assertEqual(polls, 2)
        self.assertIn("task_failed", self.polled("failed")[0])

    def test_a_succeeded_job_with_unfinished_progress_stops_the_run(self):
        ended, _, _ = self.polled("succeeded", progress={"completed": 1, "total": 2})
        self.assertTrue(ended.startswith("embed did not succeed cleanly: succeeded"), ended)

    def test_an_unknown_state_stops_the_run_at_once(self):
        for status in ("paused", "", None, 3, ["queued"], {"queued": 1}):
            with self.subTest(status=status):
                self.assertEqual(self.polled("queued", status)[::2], ("the worker gave embed an unknown job state", 1))
                self.assertEqual(self.polled(status)[::2], ("the worker gave embed an unknown job state", 0))

    def test_a_job_that_never_ends_stops_the_run_past_its_own_timeout(self):
        limit = TIMEOUT_S + benchmark.POLL_GRACE_S
        # A slow submission is not taken from the wait: the worker counts the job's timeout from accepting it.
        for states, post_s in ((("queued",), POST_S), (("queued", "running"), POST_S), (("running",), 9.0)):
            with self.subTest(states=states, post_s=post_s):
                ended, now, _ = self.polled(*states, post_s=post_s)
                self.assertEqual(ended, f"embed was still {states[-1]} {limit:g} s after its submission")
                self.assertAlmostEqual(now, post_s + limit, delta=2 * (benchmark.POLL_S + GET_S))

    def test_a_job_that_ends_just_after_its_timeout_is_still_read(self):
        # The worker sets timed_out at the deadline, so the poll that sees it comes a moment later.
        active = ["running"] * int((TIMEOUT_S + 1) / (benchmark.POLL_S + GET_S))
        ended, now, _ = self.polled(*active, "timed_out")
        self.assertTrue(ended.startswith("embed did not succeed cleanly: timed_out"), ended)
        self.assertGreater(now, TIMEOUT_S)


if __name__ == "__main__":
    unittest.main()
