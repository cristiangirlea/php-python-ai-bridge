"""scripts/classify_measure.py: the fixed texts, the worker's loader with another thread count, and the table.

The measurement itself needs the model and runs in the model profile; these check the script offline.
"""

import importlib.abc
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_bridge import tasks

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
spec = importlib.util.spec_from_file_location("classify_measure", REPO / "scripts" / "classify_measure.py")
measure = importlib.util.module_from_spec(spec)
# The script sets the runtime's telemetry switch for its own process; the test runner keeps its environment.
with patch.dict(os.environ):
    spec.loader.exec_module(measure)


def answer(label="neutral", score=0.9, model=None, short=False, quiet=False):
    """A stand-in for the task: one entry per text, progress from nothing to all of them."""
    def execute(task, payload, backend, model_dir, progress):
        texts = payload["texts"]
        if not quiet:
            progress(0, len(texts))
            progress(len(texts), len(texts))
        entries = [{"label": label, "score": score} for _ in texts]
        return {"model": model or tasks.MODEL_NAMES["onnx"]["classify"], "results": entries[1:] if short else entries}
    return execute


class TextTests(unittest.TestCase):
    def test_both_sets_are_a_full_batch_the_task_accepts_and_the_same_on_every_import(self):
        self.assertEqual([label for label, _ in measure.SETS],
                         ["32 short texts of 12 words",
                          "32 long texts of 6000 characters, each truncated to 512 tokens"])
        for label, texts in measure.SETS:
            with self.subTest(label=label):
                self.assertEqual(len(texts), tasks.MAX_TEXTS)
                self.assertEqual(tasks.validate("classify", {"texts": texts}), {"texts": texts})
        short, long = measure.SETS[0][1], measure.SETS[1][1]
        self.assertTrue(all(len(text.split()) == 12 for text in short))
        self.assertTrue(all(len(text) == 6000 for text in long))
        again = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ):
            spec.loader.exec_module(again)
        self.assertEqual(again.SETS, measure.SETS)

    def test_thread_counts_and_runs_come_from_the_environment_and_are_bounded(self):
        with patch.dict(measure.os.environ, {"CLASSIFY_THREADS": "1,4"}):
            self.assertEqual(measure.numbers("CLASSIFY_THREADS", "2", 1, 64), [1, 4])
        with patch.dict(measure.os.environ, clear=True):
            self.assertEqual(measure.numbers("CLASSIFY_THREADS", "1,4", 1, 64), [1, 4])
        for value in ["", "0", "65", "one", "1,,4", "1;4", "-1"]:
            with self.subTest(value=value), patch.dict(measure.os.environ, {"CLASSIFY_THREADS": value}), \
                    self.assertRaisesRegex(SystemExit, "CLASSIFY_THREADS must be integers from 1 to 64"):
                measure.numbers("CLASSIFY_THREADS", "1,4", 1, 64)


class LoadTests(unittest.TestCase):
    def test_the_worker_s_loader_runs_with_only_the_thread_count_changed(self):
        created = []

        def create(path, options, **settings):
            created.append((path, options.intra_op_num_threads, options.inter_op_num_threads, settings))
            return "session"

        runtime = SimpleNamespace(InferenceSession=create)

        def loader(directory, max_length, stride):
            # What tasks._load_onnx does with the runtime: one thread each way, then the session.
            options = SimpleNamespace(intra_op_num_threads=1, inter_op_num_threads=1)
            session = sys.modules["onnxruntime"].InferenceSession(str(directory / "model.onnx"), options,
                                                                  providers=["CPUExecutionProvider"])
            return "tokenizer", session, {"input_ids", "attention_mask"}

        with patch.dict(sys.modules, {"onnxruntime": runtime}), patch.object(tasks, "_load_onnx", loader), \
                patch.dict(tasks._LOADED, clear=True):
            measure.load("/models", 4)
            self.assertEqual(tasks._LOADED, {(str(Path("/models") / "classify"), 512, 0):
                                             ("tokenizer", "session", {"input_ids", "attention_mask"})})
            # The task finds it under the key it looks up, so it loads nothing itself.
            self.assertEqual(tasks._onnx(Path("/models") / "classify", 512), tasks._LOADED[next(iter(tasks._LOADED))])
        self.assertEqual(created, [(str(Path("/models") / "classify" / "model.onnx"), 4, 1,
                                    {"providers": ["CPUExecutionProvider"]})])
        self.assertIs(runtime.InferenceSession, create)


class RuntimeImport(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Stands in for the runtime and notes what the telemetry switch says at the moment it is imported."""

    def __init__(self):
        self.seen = []

    def find_spec(self, name, path=None, target=None):
        return importlib.util.spec_from_loader(name, self) if name == "onnxruntime" else None

    def exec_module(self, module):
        self.seen.append(os.environ.get("ORT_DISABLE_TELEMETRY"))
        module.InferenceSession = object


class TelemetryTests(unittest.TestCase):
    def test_the_runtime_is_imported_with_its_telemetry_off_whatever_the_environment_says(self):
        # ONNX Runtime posts telemetry from import on unless this is set, so a process started with 0 still sets 1.
        runtime = RuntimeImport()
        with patch.dict(os.environ, {"ORT_DISABLE_TELEMETRY": "0"}), patch.dict(sys.modules), \
                patch.object(sys, "meta_path", [runtime, *sys.meta_path]), patch.dict(tasks._LOADED, clear=True), \
                patch.object(tasks, "_load_onnx", lambda directory, max_length, stride: ("tokenizer", "session", set())):
            sys.modules.pop("onnxruntime", None)
            started = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(started)
            self.assertEqual(runtime.seen, [])
            started.load("/models", 1)
        self.assertEqual(runtime.seen, ["1"])


class MeasureTests(unittest.TestCase):
    def measure(self, execute, runs=3):
        with patch.object(measure, "load") as load, patch.object(tasks, "execute", execute), \
                patch.object(measure, "peak_mib", side_effect=[300.0, 310.0, 420.0]), \
                patch.object(measure.sys, "stderr"):
            measured = measure.measure("/models", 2, runs)
        load.assert_called_once_with("/models", 2)
        return measured

    def test_each_set_is_run_once_then_timed_and_the_peaks_are_read_in_order(self):
        calls = []

        def execute(task, payload, backend, model_dir, progress):
            calls.append((task, len(payload["texts"]), backend, model_dir))
            return answer()(task, payload, backend, model_dir, progress)

        measured = self.measure(execute)
        self.assertEqual(calls, [("classify", 32, "onnx", "/models")] * 8)
        # ru_maxrss is a high-water mark, so the figure read after the load is the peak through it.
        self.assertEqual((measured["threads"], measured["load_peak_mib"]), (2, 300.0))
        self.assertNotIn("loaded_mib", measured)
        self.assertEqual([(row["label"], row["texts"], len(row["times"]), row["peak_mib"]) for row in measured["sets"]],
                         [(measure.SETS[0][0], 32, 3, 310.0), (measure.SETS[1][0], 32, 3, 420.0)])
        self.assertTrue(all(elapsed >= 0 for row in measured["sets"] for elapsed in row["times"]))

    def test_a_result_that_is_not_one_label_and_score_per_text_stops_the_measurement(self):
        for name, execute in [("unknown label", answer(label="mixed")), ("score above one", answer(score=1.5)),
                              ("an entry short", answer(short=True)), ("another model", answer(model="other")),
                              ("progress that never ends", answer(quiet=True))]:
            with self.subTest(name=name), self.assertRaisesRegex(SystemExit, "one label and score per text"):
                self.measure(execute)

    def test_a_different_result_for_the_same_texts_stops_the_measurement(self):
        scores = iter([0.9, 0.9, 0.8])

        def execute(task, payload, backend, model_dir, progress):
            return answer(score=next(scores))(task, payload, backend, model_dir, progress)

        with self.assertRaisesRegex(SystemExit, "different result"):
            self.measure(execute)


class TableTests(unittest.TestCase):
    def test_the_table_states_its_conditions_and_one_row_per_thread_count_and_set(self):
        measurements = [{"threads": threads, "load_peak_mib": 280.4, "sets": [
            {"label": "32 short texts", "texts": 32, "times": [0.5, 0.4, 0.8], "peak_mib": 300.2},
            {"label": "32 long texts", "texts": 32, "times": [8.0, 6.4, 7.0], "peak_mib": 512.7}]} for threads in (1, 4)]
        with patch.object(measure.metadata, "version", side_effect=lambda name: {"onnxruntime": "1.0", "tokenizers": "2.0",
                                                                                 "numpy": "3.0"}[name]), \
                patch.dict(measure.os.environ, {"BENCH_COMMIT": "abc1234", "BENCH_RUNNER": "a test"}), \
                patch.object(measure, "cgroup", side_effect=lambda name: {"cpu.max": "400000 100000",
                                                                          "memory.max": "1610612736"}[name]):
            text = measure.table(measurements, 3)
        lines = text.splitlines()
        self.assertRegex(lines[0], r"^Measured \d{4}-\d\d-\d\d UTC, commit `abc1234`, runner: a test, CPU: .+\.$")
        self.assertEqual(lines[1], "onnxruntime 1.0, tokenizers 2.0, numpy 3.0; cgroup cpu.max `400000 100000`, "
                                   "memory.max `1610612736`.")
        self.assertIn(tasks.MODEL_NAMES["onnx"]["classify"], lines[2])
        self.assertIn("1 text per forward pass", lines[2])
        self.assertIn("N=3 runs per row", lines[2])
        self.assertEqual(lines[4], "| Threads | Case | N | min s | p50 s | max s | texts/s at p50 | "
                                   "peak RSS through load MiB | peak RSS MiB |")
        self.assertNotIn("RSS after load", text)
        self.assertEqual(lines[6:], [
            "| 1 | 32 short texts | 3 | 0.40 | 0.50 | 0.80 | 64.0 | 280 | 300 |",
            "| 1 | 32 long texts | 3 | 6.40 | 7.00 | 8.00 | 4.6 | 280 | 513 |",
            "| 4 | 32 short texts | 3 | 0.40 | 0.50 | 0.80 | 64.0 | 280 | 300 |",
            "| 4 | 32 long texts | 3 | 6.40 | 7.00 | 8.00 | 4.6 | 280 | 513 |"])
        # Nothing of a text reaches the table.
        self.assertNotIn("garden", text)


if __name__ == "__main__":
    unittest.main()
