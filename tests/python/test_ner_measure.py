"""scripts/ner_measure.py scores the redact task's NER pass on tests/fixtures/ner-sample.json.

These check the sample and the scoring offline; the measurement itself needs the model and runs in the model
workflow, where it reports and never gates on a score.
"""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "tests" / "fixtures" / "ner-sample.json"
DEV = REPO / "tests" / "fixtures" / "ner-dev.json"
spec = importlib.util.spec_from_file_location("ner_measure", REPO / "scripts" / "ner_measure.py")
measure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(measure)


class SampleTests(unittest.TestCase):
    def setUp(self):
        self.items = json.loads(SAMPLE.read_text(encoding="utf-8"))["items"]

    def test_the_sample_is_well_formed(self):
        self.assertGreaterEqual(len(self.items), 45)
        self.assertEqual(len({item["text"] for item in self.items}), len(self.items))
        for item in self.items:
            with self.subTest(text=item["text"][:40]):
                self.assertTrue(1 <= len(item["text"]) <= 8192)
                self.assertTrue(item["entities"])
                for label, text in item["entities"]:
                    self.assertIn(label, {"PER", "ORG", "LOC"})
                    self.assertEqual(item["text"].count(text), 1, "each entity's text occurs exactly once")

    def test_every_register_holds_every_label(self):
        registers = {item["register"] for item in self.items}
        self.assertEqual(registers, {"news", "informal", "records"})
        for register in registers:
            labels = {label for item in self.items if item["register"] == register for label, _ in item["entities"]}
            with self.subTest(register=register):
                self.assertEqual(labels, {"PER", "ORG", "LOC"})

    def test_the_script_reads_this_sample(self):
        self.assertEqual(measure.SAMPLE, SAMPLE)

    def test_another_sample_can_be_measured(self):
        self.assertEqual(measure.sample_path({}), SAMPLE)
        self.assertEqual(measure.sample_path({"NER_SAMPLE": "tests/fixtures/ner-dev.json"}), DEV)

    def test_the_development_set_is_well_formed_and_apart_from_the_sample(self):
        dev = json.loads(DEV.read_text(encoding="utf-8"))["items"]
        self.assertEqual({item["text"] for item in dev} & {item["text"] for item in self.items}, set())
        self.assertTrue(any(not item["entities"] for item in dev), "it must show false positives too")
        for item in dev:
            with self.subTest(text=item["text"][:40]):
                for label, text in item["entities"]:
                    self.assertIn(label, {"PER", "ORG", "LOC"})
                    self.assertEqual(item["text"].count(text), 1)

    def test_importing_the_script_ignores_the_benchmark_s_settings(self):
        # It borrows the benchmark's protocol helpers; a malformed BENCH_TARGETS or BENCH_ORDER is the benchmark's business.
        sys.modules.pop("benchmark", None)
        fresh = importlib.util.spec_from_file_location("ner_measure_fresh", REPO / "scripts" / "ner_measure.py")
        with mock.patch.dict(os.environ, {"BENCH_TARGETS": "not-a-target", "BENCH_ORDER": "bogus"}):
            fresh.loader.exec_module(importlib.util.module_from_spec(fresh))

    def test_the_benchmark_s_order_is_checked_when_it_runs(self):
        import benchmark  # on sys.path since ner_measure put scripts/ there
        with mock.patch.dict(os.environ, {"BENCH_ORDER": ""}):
            self.assertEqual(benchmark.cases(), benchmark.CASES)
        with mock.patch.dict(os.environ, {"BENCH_ORDER": "worst-last"}):
            reordered = benchmark.cases()
        self.assertEqual(sorted(reordered), sorted(benchmark.CASES))
        self.assertEqual([task for _, task, _, _ in reordered[:2]], ["embed", "redact"])
        self.assertIn("the worst case", reordered[-1][3])
        with mock.patch.dict(os.environ, {"BENCH_ORDER": "bogus"}), self.assertRaises(SystemExit):
            benchmark.cases()


class ScoringTests(unittest.TestCase):
    def test_gold_spans_are_the_offsets_of_their_texts(self):
        item = {"text": "Ada met Bo in Rome.", "entities": [["PER", "Ada"], ["PER", "Bo"], ["LOC", "Rome"]]}
        self.assertEqual(measure.gold_spans(item), [(0, 3, "PER"), (8, 10, "PER"), (14, 18, "LOC")])

    def test_exact_and_overlapping_matches_are_counted_separately(self):
        gold = [(0, 11, "PER"), (20, 27, "LOC")]
        predicted = [(0, 4, "PER"), (20, 27, "LOC"), (30, 35, "ORG")]
        self.assertEqual(measure.score(gold, predicted),
                         {"gold": 2, "predicted": 3, "exact": 1, "overlapping": 2, "masked": 2})

    def test_one_predicted_span_matches_one_gold_span_at_most(self):
        # One PER span over "ines and pedro" found one name, not both.
        self.assertEqual(measure.score([(0, 4, "PER"), (9, 14, "PER")], [(0, 14, "PER")]),
                         {"gold": 2, "predicted": 1, "exact": 0, "overlapping": 1, "masked": 1})

    def test_a_wrong_label_is_neither_exact_nor_overlapping_but_still_masks(self):
        # For redaction what matters is that the name is hidden; the label it is hidden under is secondary.
        self.assertEqual(measure.score([(0, 5, "PER")], [(0, 5, "ORG")]),
                         {"gold": 1, "predicted": 1, "exact": 0, "overlapping": 0, "masked": 1})

    def test_only_the_model_s_spans_are_predictions(self):
        spans = [{"start": 0, "end": 3, "label": "PER", "source": "model:PER", "score": 0.9},
                 {"start": 4, "end": 7, "label": "LOC", "source": "model:LOC", "score": 0.6},
                 {"start": 9, "end": 13, "label": "EMAIL", "source": "rule:email", "score": 1.0}]
        self.assertEqual(measure.predictions(spans), [(0, 3, "PER"), (4, 7, "LOC")])

    def test_rows_add_up_by_register_and_by_label_for_each_threshold(self):
        items = [{"register": "informal", "text": "ada in rome", "entities": [["PER", "ada"], ["LOC", "rome"]]},
                 {"register": "news", "text": "Bo joined Acme.", "entities": [["PER", "Bo"], ["ORG", "Acme"]]}]
        # Each threshold is its own job: a lower one lets weaker spans into the worker's merge, where they can
        # displace stronger ones, so filtering one low-threshold job's spans is not the same as asking at 0.85.
        news = [{"start": 0, "end": 2, "label": "PER", "source": "model:PER", "score": 0.99},
                {"start": 10, "end": 14, "label": "LOC", "source": "model:LOC", "score": 0.9}]
        spans = {0.85: [[], news], 0.5: [[{"start": 7, "end": 11, "label": "LOC", "source": "model:LOC", "score": 0.6}], news]}
        rows = measure.tally(items, spans)
        # Registers keep the sample's order, then the labels follow.
        self.assertEqual([name for threshold, name, _ in rows if threshold == 0.85],
                         ["informal", "news", "PER", "ORG", "LOC"])
        counts = {(threshold, name): value for threshold, name, value in rows}
        self.assertEqual(counts[(0.85, "informal")],
                         {"gold": 2, "predicted": 0, "exact": 0, "overlapping": 0, "masked": 0})
        self.assertEqual(counts[(0.5, "informal")], {"gold": 2, "predicted": 1, "exact": 1, "overlapping": 1, "masked": 1})
        # A wrong label misses ORG recall but still masks Acme in both the register and ORG rows.
        self.assertEqual(counts[(0.85, "news")], {"gold": 2, "predicted": 2, "exact": 1, "overlapping": 1, "masked": 2})
        self.assertEqual(counts[(0.85, "ORG")], {"gold": 1, "predicted": 0, "exact": 0, "overlapping": 0, "masked": 1})
        self.assertEqual(counts[(0.85, "LOC")], {"gold": 1, "predicted": 1, "exact": 0, "overlapping": 0, "masked": 0})
        self.assertEqual(counts[(0.85, "PER")], {"gold": 2, "predicted": 1, "exact": 1, "overlapping": 1, "masked": 1})

    def test_a_full_worker_is_waited_out(self):
        # Two thresholds over the sample and a development-set run within five minutes exceed the worker's 128 slots.
        from urllib.error import HTTPError

        full = HTTPError("http://worker/v1/jobs", 429, "Too Many Requests", {}, None)
        done = {"id": "a" * 32, "status": "succeeded", "result": {"model": "m", "text": "x", "spans": []}}
        with mock.patch.object(measure, "call", side_effect=[full, full, done]) as call,                 mock.patch.object(measure.time, "sleep") as sleep:
            self.assertEqual(measure.redact("http://worker", "x", 0.85)["spans"], [])
        self.assertEqual(call.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_a_worker_that_stays_full_ends_the_run(self):
        from urllib.error import HTTPError

        full = HTTPError("http://worker/v1/jobs", 429, "Too Many Requests", {}, None)
        with mock.patch.object(measure, "call", side_effect=full), mock.patch.object(measure.time, "sleep"),                 self.assertRaises(SystemExit):
            measure.redact("http://worker", "x", 0.85)

    def polled(self, *states, timeout_ms=1000, refusals=0):
        """Runs a job whose replies carry these states, the last one repeating, in simulated time, after a full
        worker refused it this many times: how it ended (its result, or the message the run stopped with), the
        seconds it took and the number of polls."""
        from urllib.error import HTTPError

        now, polls = [0.0], []
        full = [HTTPError("http://worker/v1/jobs", 429, "Too Many Requests", {}, None) for _ in range(refusals)]

        def sleep(seconds):
            now[0] += seconds

        def call(_base, method, path, _body=None):
            if method == "GET":
                self.assertEqual(path, "/v1/jobs/" + "a" * 32)
                polls.append(path)
                self.assertLess(len(polls), 1000, "the wait never ends")
            elif full:
                raise full.pop()
            status = states[min(len(polls), len(states) - 1)]
            return {"id": "a" * 32, "status": status, "result": "done" if status == "succeeded" else None,
                    "error": {"code": "task_failed", "message": "Task failed"} if status == "failed" else None}

        clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
        with mock.patch.object(measure, "call", side_effect=call), mock.patch.object(measure, "time", clock):
            try:
                ended = measure.finish("http://worker", {"task": "redact", "timeout_ms": timeout_ms,
                                                         "input": {"text": "secret text"}})
            except SystemExit as stopped:
                ended = str(stopped)
        self.assertNotIn("secret text", ended)
        return ended, now[0], len(polls)

    def test_a_job_is_polled_until_it_succeeds(self):
        self.assertEqual(self.polled("succeeded"), ("done", 0.0, 0))
        ended, seconds, polls = self.polled("queued", "queued", "running", "running", "succeeded")
        self.assertEqual((ended, polls), ("done", 4))
        self.assertAlmostEqual(seconds, 4 * measure.POLL_S)

    def test_a_job_that_ends_otherwise_stops_the_run_with_its_state(self):
        for status in ("failed", "timed_out", "cancelled"):
            with self.subTest(status=status):
                ended, _, polls = self.polled("queued", "running", status)
                self.assertTrue(ended.startswith(f"redact did not succeed: {status}"), ended)
                self.assertEqual(polls, 2)
        self.assertIn("task_failed", self.polled("failed")[0])

    def test_an_unknown_state_stops_the_run_at_once(self):
        for status in ("paused", "", None, 3, ["queued"], {"queued": 1}):
            with self.subTest(status=status):
                self.assertEqual(self.polled("queued", status)[::2], ("the worker gave redact an unknown job state", 1))
                self.assertEqual(self.polled(status)[2], 0)

    def test_a_job_that_never_ends_stops_the_run_past_its_own_timeout(self):
        for states in (("queued",), ("queued", "running")):
            for timeout_ms in (1000, 9000):
                with self.subTest(states=states, timeout_ms=timeout_ms):
                    limit = timeout_ms / 1000 + measure.POLL_GRACE_S
                    ended, seconds, _ = self.polled(*states, timeout_ms=timeout_ms)
                    self.assertEqual(ended, f"redact was still {states[-1]} {limit:g} s after its submission")
                    self.assertAlmostEqual(seconds, limit, delta=2 * measure.POLL_S)

    def test_waiting_for_a_full_worker_does_not_shorten_the_job_s_own_wait(self):
        ended, seconds, polls = self.polled("queued", "running", "succeeded", refusals=3)
        self.assertEqual((ended, polls), ("done", 2))
        self.assertAlmostEqual(seconds, 3 * measure.CAPACITY_WAIT_S + 2 * measure.POLL_S)

    def test_a_job_that_ends_just_after_its_timeout_is_still_read(self):
        # The worker sets timed_out at the deadline, so the poll that sees it comes a moment later.
        active = ["running"] * int(1.5 / measure.POLL_S)
        self.assertTrue(self.polled(*active, "timed_out")[0].startswith("redact did not succeed: timed_out"))

    def test_rates_have_two_decimals_and_an_empty_denominator_is_not_a_number(self):
        self.assertEqual(measure.rate(1, 4), "0.25")
        self.assertEqual(measure.rate(2, 3), "0.67")
        self.assertEqual(measure.rate(0, 0), "n/a")


class Wnut17Tests(unittest.TestCase):
    CONLL = ("@paul\tO\nPaul\tB-person\nSmith\tI-person\nmet\tO\nGoogle\tB-corporation\nstaff\tO\nin\tO\n"
             "New\tB-location\nYork\tI-location\n\n"
             "the\tO\nBeatles\tB-group\nplayed\tO\nHey\tB-creative-work\nJude\tI-creative-work\non\tO\n"
             "iPhone\tB-product\n\n\n"
             "Lyon\tB-location\nRome\tB-location\nParis\tI-person\n")

    def test_the_dataset_is_the_invented_sample_unless_wnut17_is_asked_for(self):
        self.assertEqual(measure.dataset({}), "")
        self.assertEqual(measure.dataset({"NER_DATASET": "wnut17"}), "wnut17")
        for environ in ({"NER_DATASET": "conll2003"}, {"NER_DATASET": "wnut17", "NER_SAMPLE": "tests/fixtures/ner-dev.json"}):
            with self.subTest(environ=environ), self.assertRaises(SystemExit):
                measure.dataset(environ)

    def test_sentences_are_their_tokens_joined_by_spaces(self):
        items = measure.parse_conll(self.CONLL)
        self.assertEqual([item["text"] for item in items], [
            "@paul Paul Smith met Google staff in New York", "the Beatles played Hey Jude on iPhone", "Lyon Rome Paris"])
        self.assertEqual({item["register"] for item in items}, {"all labels"})

    def test_person_corporation_group_and_location_map_to_per_org_and_loc(self):
        first, second, third = measure.parse_conll(self.CONLL)
        self.assertEqual([(first["text"][s:e], label) for s, e, label in measure.gold_spans(first)],
                         [("Paul Smith", "PER"), ("Google", "ORG"), ("New York", "LOC")])
        # A creative work and a product have no label among PER, ORG and LOC, so they are not gold spans.
        self.assertEqual([(second["text"][s:e], label) for s, e, label in measure.gold_spans(second)],
                         [("Beatles", "ORG")])
        # A B- tag starts a new entity even after one of the same type; an I- tag of another type starts one too.
        self.assertEqual([(third["text"][s:e], label) for s, e, label in measure.gold_spans(third)],
                         [("Lyon", "LOC"), ("Rome", "LOC"), ("Paris", "PER")])

    def test_a_malformed_line_is_refused_with_its_number(self):
        for text in ("Paul B-person\n", "Paul\tX-person\n", "Paul\tB-\n", "\tO\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "line 1"):
                measure.parse_conll(text)

    def test_parsed_sentences_are_scored_like_the_sample(self):
        items = measure.parse_conll("Ada\tB-person\nvisited\tO\nOslo\tB-location\n")
        found = [{"start": 0, "end": 3, "label": "PER", "source": "model:PER", "score": 0.99},
                 {"start": 12, "end": 16, "label": "ORG", "source": "model:ORG", "score": 0.9}]
        counts = {name: value for _, name, value in measure.tally(items, {0.85: [found]})}
        self.assertEqual(counts["all labels"], {"gold": 2, "predicted": 2, "exact": 1, "overlapping": 1, "masked": 2})
        # The ORG span over Oslo is no LOC prediction, but it hides Oslo, so LOC's row counts it masked.
        self.assertEqual(counts["LOC"], {"gold": 1, "predicted": 0, "exact": 0, "overlapping": 0, "masked": 1})
        self.assertEqual(counts["ORG"], {"gold": 0, "predicted": 1, "exact": 0, "overlapping": 0, "masked": 0})
        self.assertEqual(counts["PER"], {"gold": 1, "predicted": 1, "exact": 1, "overlapping": 1, "masked": 1})

    def test_a_label_s_masked_entities_add_up_to_the_all_labels_row(self):
        # One span over two names masks one of them, in the labels' rows as in the whole, so they sum to it.
        items = measure.parse_conll("Ada\tB-person\nOslo\tB-location\n")
        found = [{"start": 0, "end": 8, "label": "ORG", "source": "model:ORG", "score": 0.9}]
        counts = {name: value for _, name, value in measure.tally(items, {0.85: [found]})}
        self.assertEqual(counts["all labels"]["masked"], 1)
        self.assertEqual([counts[label]["masked"] for label in ("PER", "ORG", "LOC")], [1, 0, 0])

    def test_f1_is_the_harmonic_mean_of_precision_and_recall(self):
        self.assertEqual(measure.f1(3, 4, 6), "0.60")  # precision 0.5, recall 0.75
        self.assertEqual(measure.f1(0, 4, 0), "0.00")
        self.assertEqual(measure.f1(0, 0, 0), "n/a")

    def test_the_table_reports_precision_recall_and_f1_per_label(self):
        counts = {"gold": 4, "predicted": 6, "exact": 3, "overlapping": 4, "masked": 4}
        self.assertEqual(measure.f1_table([(0.85, "all labels", counts)]).splitlines(), [
            "| Threshold | Label | Gold | Predicted | Precision, exact | Recall, exact | F1, exact "
            "| Precision, overlapping | Recall, overlapping | F1, overlapping | Masked |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "| 0.85 | all labels | 4 | 6 | 0.50 | 0.75 | 0.60 | 0.67 | 1.00 | 0.80 | 1.00 |",
        ])


if __name__ == "__main__":
    unittest.main()
