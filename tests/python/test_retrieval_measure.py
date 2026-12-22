"""The source-document recall comparison, with generated inputs and no network."""

import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ai_bridge import tasks

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("retrieval_measure", REPO / "scripts" / "retrieval_measure.py")
measure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(measure)


def row(index, doc):
    return {"index": index, "question": f"topic{doc}", "answerable": True,
            "document_id": str(doc), "document_ids": [str(doc)]}


class InputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dataset = Path(temp.name) / "generated set"
        self.dataset.mkdir()
        self.corpus = self.dataset.parent / "corpus.jsonl"
        self.docs = [{"id": str(i), "text": f"topic{i}"} for i in range(25)]
        self.rows = [row(i, i) for i in range(25)]
        self.rows.append({"index": 26, "answerable": False, "document_id": None, "document_ids": ["1", "2"],
                          "question": "no reference"})

    def write(self):
        def save(path, items):
            raw = b"".join(json.dumps(x).encode() + b"\n" for x in items)
            path.write_bytes(raw)
            return hashlib.sha256(raw).hexdigest()

        manifest = {"corpus": {"documents": len(self.docs), "sha256": save(self.corpus, self.docs)},
                    "files": {"data.jsonl": {"sha256": save(self.dataset / "data.jsonl", self.rows)}},
                    "counts": {"accepted": len(self.rows)}}
        (self.dataset / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    def test_compare_on_generated_data_with_the_offline_worker(self):
        self.write()

        def run(base, body):
            task = body["task"]
            payload = tasks.validate(task, body["input"])
            return tasks.execute(task, payload, "lexical", "", lambda *_: None)

        docs, queries, skipped = measure.load(self.corpus, self.dataset)
        self.assertEqual((len(docs), len(queries), skipped), (25, 25, 1))
        with mock.patch.object(measure, "finish", side_effect=run):
            ranks, models = measure.evaluate("worker", docs, queries)
        self.assertEqual(len(ranks), 25)
        self.assertEqual(sum(r == 1 for _, r in ranks), 25)
        self.assertEqual(models["embed"], tasks.MODEL_NAMES["lexical"]["embed"])

    def test_inconsistent_set_rejected_before_jobs(self):
        for field in ("corpus", "data", "accepted", "documents", "judge"):
            with self.subTest(field=field):
                manifest = self.write()
                if field == "corpus":
                    self.corpus.write_bytes(b"")
                elif field == "data":
                    (self.dataset / "data.jsonl").write_bytes(b"")
                else:
                    if field == "accepted":
                        manifest["counts"]["accepted"] -= 1
                    elif field == "documents":
                        manifest["corpus"]["documents"] += 1
                    else:
                        manifest["judge"] = {}
                    (self.dataset / "manifest.json").write_text(json.dumps(manifest))
                with self.assertRaises(ValueError):
                    measure.load(self.corpus, self.dataset)

    def test_invalid_queries(self):
        for change in ({"index": True}, {"question": " "}, {"answerable": 1}, {"document_id": "missing"},
                       {"document_ids": ["2"]}, {"answerable": False}, {"question": "x" * 8193}):
            self.rows[0] = row(0, 0) | change
            self.write()
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                measure.load(self.corpus, self.dataset)

    def test_duplicate_ids_indices_and_absent_positives(self):
        self.rows[1]["index"] = 0
        self.write()
        with self.assertRaises(ValueError):
            measure.load(self.corpus, self.dataset)
        self.rows[1]["index"] = 1
        self.docs.append(self.docs[0])
        self.write()
        with self.assertRaises(ValueError):
            measure.load(self.corpus, self.dataset)
        self.docs.pop()
        self.rows = self.rows[-1:]
        self.write()
        with self.assertRaises(ValueError):
            measure.load(self.corpus, self.dataset)

    def test_cli_refuses_demo_and_prints_no_partial_scores(self):
        self.write()
        with mock.patch.object(measure, "wait_ready", return_value={"backend": "lexical"}), \
                mock.patch.object(measure, "finish") as job, redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                measure.main([str(self.corpus), str(self.dataset)])
            job.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_cli_prints_only_aggregate_results_and_known_models(self):
        self.write()
        args = [str(self.corpus), str(self.dataset)]
        names = tasks.MODEL_NAMES["onnx"]
        embed = vectors(25) | {"model": names["embed"]}
        rerank = {"model": names["rerank"], "rankings": [{"index": i, "score": -i} for i in range(20)]}
        unknown = rerank | {"model": "unrecognized"}
        cases = {"success": [rerank] * 25, "unknown": [unknown] * 25,
                 "drift": [rerank, unknown], "failed": [rerank] * 7 + [SystemExit("private text")]}
        for case, results in cases.items():
            with self.subTest(case=case), mock.patch.object(measure, "wait_ready", return_value={"backend": "onnx"}), \
                    mock.patch.object(measure, "finish", side_effect=[embed, embed, *results]) as job, \
                    redirect_stdout(io.StringIO()) as output:
                if case == "success":
                    measure.main(args)
                    self.assertIn("25 documents, 25 answerable questions, 1 unanswerable skipped", output.getvalue())
                    self.assertIn(names["rerank"], output.getvalue())
                    self.assertIn("| 1 | 1 | 0.0400 | 1 | 0.0400 | 0 | 0 |", output.getvalue())
                    self.assertNotIn("topic", output.getvalue())
                else:
                    with self.assertRaises(SystemExit) as error:
                        measure.main(args)
                    self.assertNotIn("private text", str(error.exception))
                    self.assertEqual(output.getvalue(), "")
                self.assertEqual(job.call_count, len(results) + 2)

    def test_invalid_json_and_duplicate_fields(self):
        for raw in (b'{', b'{"a": 1, "a": 2}'):
            (self.dataset / "manifest.json").write_bytes(raw)
            with self.assertRaises(ValueError):
                measure.load(self.corpus, self.dataset)


class RankingTests(unittest.TestCase):
    def test_exact_decimal_tie_keeps_the_twentieth_document(self):
        def pad(*parts):
            return list(parts) + [0] * (384 - len(parts))

        query = pad(0.6, 0.8)
        tied = [pad(0.36, -0.27, 0.89, 0.07, 0.02, 0.01), pad(0, 0, 1)]
        replies = [vectors(21) | {"vectors": [query] * 19 + tied}, vectors(1) | {"vectors": [query]},
                   {"model": "r", "rankings": [{"index": i, "score": 0} for i in range(20)]}]
        with mock.patch.object(measure, "finish", side_effect=replies):
            ranks, _ = measure.evaluate("worker", [str(i) for i in range(21)], [("q", 19)])
        self.assertEqual(ranks, [(20, 20)])

    def test_boundary_hits_gains_losses_and_shortlist_ceiling(self):
        ranks = [(1, 6), (5, 1), (10, 5), (11, 10), (20, 20), (21, 21)]
        table = measure.report(ranks)
        self.assertIn("5/6", table)
        self.assertIn("| 1 | 1 | 0.1667 | 1 | 0.1667 | 1 | 1 |", table)
        self.assertIn("| 5 | 2 | 0.3333 | 2 | 0.3333 | 1 | 1 |", table)
        self.assertIn("| 10 | 3 | 0.5000 | 4 | 0.6667 | 1 | 0 |", table)

    def test_tied_vectors_preserve_order_and_missing_source_is_never_injected(self):
        docs = [str(i) for i in range(21)]
        jobs = []

        def run(base, body):
            if body["task"] == "embed":
                return vectors(len(body["input"]["texts"]))
            jobs.append(body["input"])
            return {"model": "reranker", "rankings": [{"index": 19 - i, "score": -i} for i in range(20)]}

        with mock.patch.object(measure, "finish", side_effect=run):
            ranks, _ = measure.evaluate("worker", docs, [("first", 0), ("second", 19), ("third", 20)])
        self.assertEqual(ranks, [(1, 20), (20, 1), (21, 21)])
        self.assertEqual(jobs, [{"query": q, "documents": docs[:20]} for q in ["first", "second", "third"]])

    def test_embed_packs_to_all_limits(self):
        for text in ("abc", "x" * 8192, "🍐" * 8192):
            texts = [text] * 37
            batches = list(measure.batches(texts))
            self.assertEqual([x for b in batches for x in b["input"]["texts"]], texts)
            for batch in batches:
                tasks.validate("embed", batch["input"])
                self.assertLessEqual(len(json.dumps(batch).encode()), measure.MAX_BODY)

    def test_rejects_bad_vectors_and_changed_model(self):
        for bad in ({"dimensions": 2}, {"dimensions": 384.0}, {"vectors": []}, {"vectors": [[1]]},
                    {"vectors": [[True] + [0] * 383]}, {"vectors": [[0.9999999] + [0] * 383]},
                    {"vectors": [[float("nan")] * 384]}, {"vectors": [[0] * 384]}, {"model": ""}):
            with mock.patch.object(measure, "finish", return_value=vectors(1) | bad), self.assertRaises(ValueError):
                measure.evaluate("worker", ["one"], [("a", 0)])
        with mock.patch.object(measure, "finish", side_effect=[vectors(1), vectors(1) | {"model": "other"}]), \
                self.assertRaises(ValueError):
            measure.evaluate("worker", ["one"], [("a", 0)])

    def test_rejects_broken_rankings_and_oversize_job(self):
        for order in ([], [0, 0], [1, False], [0, 2], [1], [1, 0, 2]):
            bad = {"model": "r", "rankings": [{"index": x, "score": -i} for i, x in enumerate(order)]}
            with mock.patch.object(measure, "finish", side_effect=[vectors(2), vectors(1), bad]), \
                    self.assertRaises(ValueError):
                measure.evaluate("worker", ["one", "two"], [("a", 0)])
        with mock.patch.object(measure, "finish", side_effect=[vectors(2), vectors(2), vectors(1)]), \
                self.assertRaises(ValueError):
            measure.evaluate("worker", ["🍐" * 8192] * 4, [("a", 0)])

    def test_scores_must_be_finite_descending_and_ties_keep_shortlist_order(self):
        for scores, order in (((0, 1), (0, 1)), ((0, 0), (1, 0)), ((float("inf"), 0), (0, 1))):
            ranking = [{"index": i, "score": s} for i, s in zip(order, scores, strict=True)]
            replies = [vectors(2), vectors(1), {"model": "r", "rankings": ranking}]
            with mock.patch.object(measure, "finish", side_effect=replies), self.assertRaises(ValueError):
                measure.evaluate("worker", ["one", "two"], [("a", 0)])


def vectors(count):
    return {"model": "embedder", "dimensions": 384, "vectors": [[1] + [0] * 383] * count}
