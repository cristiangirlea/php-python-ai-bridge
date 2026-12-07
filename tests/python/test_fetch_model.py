"""scripts/fetch_model.py pins every model file the worker loads, by revision and SHA-256.

The download itself needs the network and runs in the model workflow; these check the pins offline.
"""

import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_bridge import tasks

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("fetch_model", REPO / "scripts" / "fetch_model.py")
fetch_model = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch_model)


class PinTests(unittest.TestCase):
    def test_only_bge_needs_the_larger_per_file_cap(self):
        self.assertEqual(fetch_model.MODELS["rerank-bge-base"]["limit"], 300 * 1024 * 1024)
        self.assertEqual(fetch_model.LIMIT, 128 * 1024 * 1024)
        self.assertTrue(all(spec.get("limit", fetch_model.LIMIT) == fetch_model.LIMIT
                            for name, spec in fetch_model.MODELS.items() if name != "rerank-bge-base"))

    def test_every_model_is_pinned_by_revision_licence_and_hash(self):
        for directory, pin in fetch_model.MODELS.items():
            with self.subTest(directory=directory):
                self.assertRegex(pin["revision"], r"^[0-9a-f]{40}$")
                self.assertTrue(pin["license"])
                # The classifier also pins its config.json, where the smoke test reads the label order.
                config = ["config.json"] if directory == "classify" else []
                self.assertEqual(sorted(pin["files"].values()), config + ["model.onnx", "tokenizer.json"])
                self.assertEqual(set(pin["hashes"]), set(pin["files"].values()))
                for digest in pin["hashes"].values():
                    self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_the_uncased_ner_model_is_the_int8_conversion_of_the_same_author_s_uncased_weights(self):
        pin = fetch_model.MODELS["redact-uncased"]
        self.assertEqual(pin["repository"], "Xenova/bert-base-NER-uncased")
        self.assertEqual(pin["files"]["onnx/model_int8.onnx"], "model.onnx")
        self.assertEqual(pin["license"], fetch_model.MODELS["redact"]["license"])

    def test_the_classifier_is_the_pinned_int8_conversion_and_names_the_weights_licence(self):
        pin = fetch_model.MODELS["classify"]
        self.assertEqual(pin["repository"], "Xenova/twitter-roberta-base-sentiment-latest")
        self.assertEqual(pin["revision"], "f3ec4d0925f90c3ca7ee7814f52d6ee7cf180445")
        self.assertEqual(pin["files"], {"config.json": "config.json", "tokenizer.json": "tokenizer.json",
                                        "onnx/model_quantized.onnx": "model.onnx"})
        self.assertEqual(pin["hashes"]["model.onnx"], "046f7e4cc46b399558fa9b2de966f6b0d42c69e4b01f582bfb4099b01a0bb5d7")
        self.assertEqual(pin["hashes"]["config.json"], "cdf2b36e0066bd9996e3b9fb3f7c095dc656a0e62c6e3a7327d4ff5541e55b51")
        # The manifest prints this beside the conversion's repository, so the value itself says whose licence it is.
        self.assertEqual(pin["license"], "CC-BY-4.0 (the original weights; the conversion's card states none)")
        # Every other pin's licence is a bare identifier: only this one is not the fetched repository's own.
        self.assertEqual([name for name, other in fetch_model.MODELS.items() if " " in other["license"]], ["classify"])
        self.assertIn("classify", tasks.MODEL_DIRECTORIES)
        self.assertEqual(tasks.MODEL_NAMES["onnx"]["classify"], pin["repository"] + ":int8")

    def test_reranker_candidates_are_quantized_and_pinned(self):
        for directory in ("rerank-minilm-l6", "rerank-bge-base"):
            with self.subTest(directory=directory):
                self.assertEqual(fetch_model.MODELS[directory]["files"]["onnx/model_quantized.onnx"], "model.onnx")

    def test_fp32_references_use_the_quantized_models_exact_revisions(self):
        fixture = json.loads((REPO / "tests/fixtures/rerank-fp32.json").read_text())
        self.assertEqual(fixture["reference_file"], "onnx/model.onnx")
        self.assertEqual(fixture["precision"], "fp32")
        self.assertEqual(sum(len(case["documents"]) for case in fixture["cases"]), 8)
        for choice in ("minilm-l6", "bge-base"):
            reference = fixture["models"][choice]
            pin = fetch_model.MODELS[tasks.RERANK_MODELS[choice][0]]
            self.assertEqual((reference["repository"], reference["revision"]), (pin["repository"], pin["revision"]))
            self.assertRegex(reference["sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual([len(scores) for scores in reference["scores"]],
                             [len(case["documents"]) for case in fixture["cases"]])

    def test_every_directory_the_ner_pass_loads_is_one_the_fetcher_fills(self):
        loaded = []

        class Encoding:
            word_ids, offsets, overflowing = [], [], []

        class Tokenizer:
            @staticmethod
            def encode(text):
                return Encoding()

        def load(directory, max_length, stride=0):
            loaded.append(Path(directory).name)
            return Tokenizer(), None, set()

        with patch.object(tasks, "_onnx", side_effect=load), patch.object(tasks, "_probabilities", return_value=[]):
            tasks._ner("ask priya", ["PER"], 0.85, "/models", lambda *_: None)
        self.assertEqual(sorted(loaded), ["redact", "redact-uncased"])
        self.assertLessEqual(set(loaded), set(fetch_model.MODELS))

    def test_the_fetcher_fills_every_selectable_directory(self):
        self.assertEqual(set(tasks.MODEL_DIRECTORIES) | {"rerank-minilm-l6", "rerank-bge-base"}, set(fetch_model.MODELS))


PAYLOAD = b"model bytes"
SPEC = {"repository": "owner/model", "revision": "0" * 40, "license": "MIT", "files": {"onnx/model.onnx": "model.onnx"},
        "hashes": {"model.onnx": hashlib.sha256(PAYLOAD).hexdigest()}}


@unittest.skipUnless(os.name == "posix", "the fetcher runs in a Linux container")
class FetchWriteTests(unittest.TestCase):
    """A link planted in the model volume must never turn the fetch into a write somewhere else."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve() / "models"
        self.root.mkdir()
        self.outside = Path(scratch.name).resolve() / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "victim"
        self.victim.write_bytes(b"keep")
        patcher = patch.object(fetch_model, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        urls = patch.object(fetch_model, "urlopen", side_effect=lambda url, timeout: io.BytesIO(PAYLOAD))
        urls.start()
        self.addCleanup(urls.stop)

    def assert_fetched(self):
        directory = self.root / "task"
        self.assertEqual(self.victim.read_bytes(), b"keep")
        self.assertFalse((directory / "model.onnx").is_symlink())
        self.assertEqual((directory / "model.onnx").read_bytes(), PAYLOAD)
        self.assertFalse((directory / "manifest.json").is_symlink())
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(manifest["files"]["model.onnx"]["bytes"], len(PAYLOAD))
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["manifest.json", "model.onnx"])

    def assert_nothing_outside(self):
        self.assertEqual(sorted(path.name for path in self.outside.iterdir()), ["victim"])
        self.assertEqual(self.victim.read_bytes(), b"keep")

    def test_a_plain_fetch_leaves_the_file_and_its_manifest(self):
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_second_fetch_over_a_complete_directory_gives_the_same_result(self):
        fetch_model.fetch("task", SPEC)
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_files_left_by_an_interrupted_fetch_are_replaced(self):
        (self.root / "task").mkdir()
        (self.root / "task" / "model.onnx.partial").write_bytes(b"half")
        (self.root / "task" / "manifest.json.partial").write_bytes(b"{")
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_hard_link_at_the_partial_name_leaves_its_other_name_alone(self):
        (self.root / "task").mkdir()
        os.link(self.victim, self.root / "task" / "model.onnx.partial")
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_link_at_the_manifest_partial_name_is_replaced_not_followed(self):
        (self.root / "task").mkdir()
        (self.root / "task" / "manifest.json.partial").symlink_to(self.victim)
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_link_at_the_partial_name_is_replaced_not_followed(self):
        (self.root / "task").mkdir()
        (self.root / "task" / "model.onnx.partial").symlink_to(self.victim)
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_link_at_the_manifest_is_replaced_not_followed(self):
        (self.root / "task").mkdir()
        (self.root / "task" / "manifest.json").symlink_to(self.victim)
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_link_at_the_destination_is_replaced_not_followed(self):
        (self.root / "task").mkdir()
        (self.root / "task" / "model.onnx").symlink_to(self.victim)
        fetch_model.fetch("task", SPEC)
        self.assert_fetched()

    def test_a_task_directory_that_leaves_the_root_is_refused(self):
        (self.root / "task").symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            fetch_model.fetch("task", SPEC)
        self.assert_nothing_outside()

    def test_a_root_that_is_a_link_is_refused(self):
        self.root.rmdir()
        self.root.symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            fetch_model.fetch("task", SPEC)
        self.assert_nothing_outside()


if __name__ == "__main__":
    unittest.main()
