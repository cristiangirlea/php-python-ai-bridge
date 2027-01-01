"""scripts/export_classify.py: its pins, its refusals and its comparison.

The export itself needs the network and PyTorch and runs in compose's classify-exporter; these run offline without it.
"""

import contextlib
import importlib.util
import io
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "tests")]
import fetch_model  # noqa: E402
from ai_bridge import tasks  # noqa: E402

spec = importlib.util.spec_from_file_location("export_classify", REPO / "scripts" / "export_classify.py")
export_classify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export_classify)

LOCK = (REPO / "scripts" / "export-classify.lock").read_text(encoding="utf-8")
NEGATIVE, NEUTRAL, POSITIVE = [3.0, 0.0, 0.0], [0.0, 3.0, 0.0], [0.0, 0.0, 3.0]
CASE_ROWS = [POSITIVE, NEUTRAL, NEGATIVE]


class PinTests(unittest.TestCase):
    def test_the_worker_s_pin_keeps_the_authors_labels_and_licence(self):
        pin = fetch_model.MODELS["classify"]
        self.assertEqual(pin["hashes"]["config.json"], export_classify.SOURCE["hashes"]["config.json"])
        self.assertEqual(pin["license"], export_classify.SOURCE["license"])
        self.assertNotEqual(pin["hashes"]["model.onnx"], export_classify.CONVERSION["hashes"]["model.onnx"])

    def test_the_weights_and_the_earlier_conversion_are_pinned_by_revision_and_hash(self):
        for pin in (export_classify.SOURCE, export_classify.CONVERSION):
            with self.subTest(repository=pin["repository"]):
                self.assertRegex(pin["revision"], r"^[0-9a-f]{40}$")
                self.assertEqual(set(pin["hashes"]), set(pin["files"].values()))
                for digest in pin["hashes"].values():
                    self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(export_classify.SOURCE["repository"], "cardiffnlp/twitter-roberta-base-sentiment-latest")
        self.assertEqual(export_classify.SOURCE["license"], "CC-BY-4.0")

    def test_every_tool_is_one_exact_wheel_with_its_hash(self):
        lines = [line for line in LOCK.splitlines() if not line.startswith("#")]
        for line in lines:
            with self.subTest(line=line.split(" ")[0]):
                self.assertRegex(line, r"^(\S+==\S+|torch @ https://download\.pytorch\.org/whl/cpu/\S+\.whl)"
                                       r" --hash=sha256:[0-9a-f]{64}$")
        self.assertEqual(sum(line.startswith("torch @ ") for line in lines), 1)

    def test_the_exporter_sees_only_the_code_it_runs_and_writes_only_its_own_folder(self):
        compose = (REPO / "docker" / "compose.yaml").read_text(encoding="utf-8")
        service = compose.split("\n  classify-exporter:\n")[1].split("\n\n")[0]
        mounts = [line.strip() for line in service.splitlines() if line.strip().startswith("- ..")]
        self.assertEqual(mounts, ["- ../scripts:/work/scripts:ro", "- ../worker:/work/worker:ro",
                                  "- ../tests:/work/tests:ro", "- ../.cache/export:/cache/export"])


class RefusalTests(unittest.TestCase):
    def test_only_the_known_unused_weights_may_be_left_over(self):
        export_classify.check_keys([], sorted(export_classify.UNUSED))
        for missing, unexpected in ((["classifier.dense.weight"], sorted(export_classify.UNUSED)),
                                    ([], sorted(export_classify.UNUSED) + ["classifier.extra"]), ([], [])):
            with self.subTest(missing=missing, unexpected=unexpected), \
                    self.assertRaisesRegex(SystemExit, "do not fit the model"):
                export_classify.check_keys(missing, unexpected)

    def test_another_label_order_is_refused(self):
        export_classify.check_labels(dict(enumerate(tasks.CLASSIFY_LABELS)))
        for labels in (("positive", "neutral", "negative"), ("negative", "neutral"), ("LABEL_0", "LABEL_1", "LABEL_2")):
            with self.subTest(labels=labels), self.assertRaisesRegex(SystemExit, "the worker's are"):
                export_classify.check_labels(dict(enumerate(labels)))

    def test_a_wrong_label_on_a_plain_sentence_is_refused(self):
        export_classify.check_cases("the int8 file", CASE_ROWS)
        with self.assertRaisesRegex(SystemExit, "the int8 file labels the smoke test's texts"):
            export_classify.check_cases("the int8 file", [POSITIVE, NEUTRAL, NEUTRAL])

    def test_a_quantization_that_changes_more_than_a_tenth_of_the_labels_is_refused(self):
        export_classify.check_agreement({"same": 90, "texts": 100})
        with self.assertRaisesRegex(SystemExit, "keeps 89 of 100 labels"):
            export_classify.check_agreement({"same": 89, "texts": 100})


class ToolTests(unittest.TestCase):
    """What the script asks of PyTorch, transformers, ONNX and ONNX Runtime, none of them installed here."""

    def load(self, missing=(), unexpected=None, labels=tasks.CLASSIFY_LABELS):
        torch, transformers = MagicMock(), MagicMock()
        transformers.RobertaConfig.from_pretrained.return_value = SimpleNamespace(id2label=dict(enumerate(labels)))
        model = transformers.RobertaForSequenceClassification.return_value.eval.return_value
        model.load_state_dict.return_value = SimpleNamespace(
            missing_keys=list(missing),
            unexpected_keys=sorted(export_classify.UNUSED) if unexpected is None else unexpected)
        with patch.dict(sys.modules, {"torch": torch, "transformers": transformers}):
            return torch, model, export_classify.load_model(Path("/source"))

    def test_the_pickle_is_read_as_weights_only(self):
        torch, model, loaded = self.load()
        self.assertIs(loaded, model)
        torch.load.assert_called_once_with(Path("/source/pytorch_model.bin"), map_location="cpu", weights_only=True)
        model.load_state_dict.assert_called_once_with(torch.load.return_value, strict=False)

    def test_weights_or_labels_that_do_not_fit_are_refused_on_loading(self):
        with self.assertRaisesRegex(SystemExit, "do not fit the model"):
            self.load(missing=["classifier.out_proj.weight"])
        with self.assertRaisesRegex(SystemExit, "do not fit the model"):
            self.load(unexpected=[])
        with self.assertRaisesRegex(SystemExit, "the worker's are"):
            self.load(labels=("positive", "neutral", "negative"))

    @staticmethod
    def quantized():
        quantization, onnx, order = MagicMock(), MagicMock(), MagicMock()
        order.attach_mock(quantization.quantize_dynamic, "quantize")
        order.attach_mock(onnx.load, "load")
        order.attach_mock(onnx.load.return_value.graph.ClearField, "clear")
        order.attach_mock(onnx.save, "save")
        modules = {"onnx": onnx, "onnxruntime": MagicMock(), "onnxruntime.quantization": quantization}
        with patch.dict(sys.modules, modules):
            export_classify.quantize(Path("/a.onnx"), Path("/b.onnx"))
        return quantization, order

    def test_the_quantized_file_is_saved_without_the_shapes_that_trigger_the_slow_fusion(self):
        _, order = self.quantized()
        self.assertEqual([call[0] for call in order.mock_calls], ["quantize", "load", "clear", "save"])
        self.assertEqual(order.load.call_args.args, (Path("/b.onnx"),))
        self.assertEqual(order.clear.call_args.args, ("value_info",))
        self.assertEqual(order.save.call_args.args[1], Path("/b.onnx"))

    def test_gelu_is_exported_as_one_operator(self):
        self.assertGreaterEqual(export_classify.OPSET, 20)

    def test_weights_are_quantized_per_channel_in_the_reduced_range(self):
        quantization, _ = self.quantized()
        quantization.quantize_dynamic.assert_called_once_with(
            Path("/a.onnx"), Path("/b.onnx"), weight_type=quantization.QuantType.QInt8, per_channel=True,
            reduce_range=True)

    def test_the_exported_graph_is_stripped_before_it_is_saved(self):
        calls = {}

        def write(module, inputs, path, **settings):
            calls.update(settings)
            Path(path).write_bytes(b"raw")

        torch = MagicMock()
        torch.nn.Module = object
        torch.onnx.export.side_effect = write
        onnx = MagicMock()
        graph = onnx.load.return_value
        graph.ClearField.side_effect = lambda name: self.assertFalse(onnx.save.called)
        with tempfile.TemporaryDirectory() as scratch, patch.dict(sys.modules, {"torch": torch, "onnx": onnx}):
            target = Path(scratch) / "model.onnx"
            export_classify.export(MagicMock(), target)
            self.assertEqual(list(Path(scratch).iterdir()), [])
            onnx.save.assert_called_once_with(graph, target)
        self.assertEqual(graph.ClearField.call_count, 2)
        self.assertEqual((calls["input_names"], calls["output_names"]), (["input_ids", "attention_mask"], ["logits"]))
        self.assertEqual(calls["opset_version"], export_classify.OPSET)


class ComparisonTests(unittest.TestCase):
    def test_agreement_counts_labels_and_measures_the_largest_change_of_a_probability(self):
        found = export_classify.agreement([NEGATIVE, NEUTRAL, POSITIVE], [NEGATIVE, NEUTRAL, NEGATIVE])
        high = math.exp(3) / (math.exp(3) + 2)
        low = 1 / (math.exp(3) + 2)
        self.assertEqual((found["texts"], found["same"]), (3, 2))
        self.assertAlmostEqual(found["max"], high - low)
        self.assertAlmostEqual(found["mean"], (high - low) / 3)

    def test_p95_is_the_value_nineteen_of_twenty_texts_stay_within(self):
        left = [[0.0, 0.0, 0.0]] * 20
        found = export_classify.agreement(left, [[0.0, 0.0, 0.0]] * 18 + [[1.0, 0.0, 0.0], [5.0, 0.0, 0.0]])
        self.assertAlmostEqual(found["p95"], math.e / (math.e + 2) - 1 / 3)
        self.assertGreater(found["max"], found["p95"])

    def test_lists_of_different_length_are_an_error_not_a_shorter_comparison(self):
        with self.assertRaises(ValueError):
            export_classify.agreement([NEGATIVE, NEUTRAL], [NEGATIVE])
        with self.assertRaises(ValueError):
            export_classify.furthest([NEGATIVE, NEUTRAL], [NEGATIVE])

    def test_furthest_is_the_largest_difference_of_any_logit(self):
        self.assertEqual(export_classify.furthest([[1.0, 2.0, 3.0], [0.0, 0.0, 0.0]],
                                                  [[1.0, 2.5, 3.0], [0.0, 0.0, -2.0]]), 2.0)

    def test_the_table_is_markdown_with_counts_and_percentages(self):
        rows = [("one and two", {"texts": 200, "same": 189, "mean": 0.0456, "p95": 0.1379, "max": 0.2738})]
        self.assertEqual(export_classify.table(rows).splitlines()[-1],
                         "| one and two | 189 of 200 (94.5 %) | 0.046 | 0.138 | 0.274 |")

    def compare(self, exact, own, other, original=CASE_ROWS):
        answers = {"fp32": exact, "int8": own, "conversion": other}
        with patch.object(export_classify, "fetch"), \
                patch.object(export_classify, "sample", return_value=["a", "b"]), \
                patch.object(export_classify, "original_logits", return_value=original), \
                patch.object(export_classify, "logits", side_effect=lambda path, texts: answers[path.name][:len(texts)]):
            return export_classify.compare(None, Path("/work"))

    def test_the_three_files_are_compared_on_the_cases_and_the_sample(self):
        same = [*CASE_ROWS, NEUTRAL, NEUTRAL]
        lines = self.compare(same, same, [*CASE_ROWS, NEUTRAL, POSITIVE]).splitlines()
        self.assertIn("unquantized export: 0.000000.", lines[0])
        self.assertEqual([line.split(" | ")[1] for line in lines[-3:]],
                         ["5 of 5 (100.0 %)", "4 of 5 (80.0 %)", "4 of 5 (80.0 %)"])

    def test_an_export_that_strays_from_the_original_is_refused(self):
        same = [*CASE_ROWS, NEUTRAL, NEUTRAL]
        with self.assertRaisesRegex(SystemExit, "away from the original model's"):
            self.compare(same, same, same, original=[POSITIVE, NEUTRAL, [3.0, 0.0, 0.01]])

    def test_a_logit_that_is_not_a_number_is_refused_wherever_it_stands(self):
        same = [*CASE_ROWS, NEUTRAL, NEUTRAL]
        for row in ([math.nan, 0.0, 0.0], [3.0, math.nan, 0.0], [3.0, 0.0, math.nan]):
            with self.subTest(row=row), self.assertRaisesRegex(SystemExit, "away from the original model's"):
                self.compare(same, same, same, original=[POSITIVE, NEUTRAL, row])

    def test_a_mislabelled_plain_sentence_in_either_file_is_refused(self):
        good = [*CASE_ROWS, NEUTRAL, NEUTRAL]
        bad = [POSITIVE, NEUTRAL, NEUTRAL, NEUTRAL, NEUTRAL]
        with self.assertRaisesRegex(SystemExit, "the int8 file labels"):
            self.compare(good, bad, good)
        with self.assertRaisesRegex(SystemExit, "the conversion labels"):
            self.compare(good, good, bad)

    def test_an_int8_file_that_changes_too_many_labels_of_the_sample_is_refused(self):
        good = [*CASE_ROWS, NEUTRAL, NEUTRAL]
        with self.assertRaisesRegex(SystemExit, "keeps 4 of 5 labels"):
            self.compare(good, [*CASE_ROWS, NEUTRAL, POSITIVE], good)


class RunTests(unittest.TestCase):
    TEXTS = ["a", "bb", "ccc"]

    def setUp(self):
        self.tokenizer = MagicMock()
        self.tokenizer.encode_batch.side_effect = lambda batch: batch
        self.session = MagicMock()
        self.session.run.side_effect = lambda _, inputs: [[[float(len(text)), 0.0, 0.0] for text in inputs["input_ids"]]]
        for name, value in (("_load_onnx", MagicMock(return_value=(self.tokenizer, self.session, {"input_ids"}))),
                            ("_tensors", lambda batch: {"input_ids": batch, "attention_mask": batch}),
                            ("_output", lambda session, outputs, name: SimpleNamespace(tolist=lambda: outputs[0]))):
            patcher = patch.object(tasks, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def one_text_per_pass(self):
        self.assertEqual([call.args for call in self.tokenizer.encode_batch.call_args_list],
                         [([text],) for text in self.TEXTS])

    def test_a_file_reads_one_text_per_pass_and_only_the_inputs_it_has(self):
        rows = export_classify.logits(Path("/int8"), self.TEXTS)
        self.assertEqual(rows, [[1.0, 0.0, 0.0], [2.0, 0.0, 0.0], [3.0, 0.0, 0.0]])
        self.one_text_per_pass()
        self.assertEqual([list(call.args[1]) for call in self.session.run.call_args_list], [["input_ids"]] * 3)

    def test_the_original_reads_the_same_texts_one_per_pass(self):
        torch = MagicMock()
        torch.from_numpy.side_effect = lambda value: value

        def model(input_ids, attention_mask):
            self.assertEqual(input_ids, attention_mask)
            return SimpleNamespace(logits=SimpleNamespace(tolist=lambda: [[float(len(text))] for text in input_ids]))

        with patch.dict(sys.modules, {"torch": torch}):
            self.assertEqual(export_classify.original_logits(model, Path("/fp32"), self.TEXTS), [[1.0], [2.0], [3.0]])
        self.one_text_per_pass()


class BuildTests(unittest.TestCase):
    def test_the_int8_folder_holds_the_quantized_model_the_tokenizer_and_the_authors_config(self):
        def fetch(task, spec, root):
            self.assertIs(spec, export_classify.SOURCE)
            (root / task).mkdir()
            (root / task / "config.json").write_bytes(b"authors' config")

        transformers = MagicMock()
        save = transformers.AutoTokenizer.from_pretrained.return_value.backend_tokenizer.save
        save.side_effect = lambda path: Path(path).write_bytes(b"tokenizer")
        with tempfile.TemporaryDirectory() as scratch, patch.dict(sys.modules, {"transformers": transformers}), \
                patch.object(export_classify, "fetch", side_effect=fetch), \
                patch.object(export_classify, "load_model") as load_model, \
                patch.object(export_classify, "export", side_effect=lambda _, target: target.write_bytes(b"fp32")), \
                patch.object(export_classify, "quantize",
                             side_effect=lambda source, target: target.write_bytes(source.read_bytes() + b" in int8")):
            work = Path(scratch)
            self.assertIs(export_classify.build(work), load_model.return_value)
            load_model.assert_called_once_with(work / "source")
            self.assertEqual({path.name: path.read_bytes() for path in (work / "int8").iterdir()},
                             {"config.json": b"authors' config", "tokenizer.json": b"tokenizer",
                              "model.onnx": b"fp32 in int8"})


class StripTests(unittest.TestCase):
    def test_every_part_of_the_graph_loses_its_notes(self):
        parts = {name: [MagicMock(), MagicMock()] for name in ("node", "input", "output", "value_info", "initializer")}
        graph = MagicMock(**parts)
        model = MagicMock(graph=graph)
        export_classify.strip(model)
        for part in (model, graph, *(item for items in parts.values() for item in items)):
            self.assertEqual([call.args for call in part.ClearField.call_args_list],
                             [("metadata_props",), ("doc_string",)])


class MainTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.target = Path(scratch.name) / "export" / "classify"
        environment = patch.dict(os.environ, {"EXPORT_DIR": str(self.target)})
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def build(work):
        (work / "int8").mkdir()
        (work / "int8" / "model.onnx").write_bytes(b"model")
        return SimpleNamespace()

    def test_the_checked_files_are_written_and_described(self):
        out = io.StringIO()
        with patch.object(export_classify, "build", side_effect=self.build), \
                patch.object(export_classify, "compare", return_value="| table |"), contextlib.redirect_stdout(out):
            export_classify.main()
        self.assertEqual((self.target / "model.onnx").read_bytes(), b"model")
        printed, end = json.JSONDecoder().raw_decode(out.getvalue())
        self.assertEqual(printed["model.onnx"], {
            "sha256": "9372c470eeadd5ecd9c3c74c2b3cb633f8e2f2fad799250a0f70d652b6b825e4", "bytes": 5})
        self.assertEqual(out.getvalue()[end:].strip(), "| table |")
        self.assertEqual([path.name for path in self.target.parent.iterdir()], ["classify"])

    def test_only_the_files_of_this_export_are_described(self):
        (self.target / "older").mkdir(parents=True)
        (self.target / "stale.json").write_bytes(b"{}")
        out = io.StringIO()
        with patch.object(export_classify, "build", side_effect=self.build), \
                patch.object(export_classify, "compare", return_value=""), contextlib.redirect_stdout(out):
            export_classify.main()
        self.assertEqual(list(json.loads(out.getvalue())), ["model.onnx"])

    def test_the_libraries_are_told_to_stay_offline_before_they_load(self):
        seen = {}

        def build(work):
            seen.update({name: os.environ.get(name) for name in ("ORT_DISABLE_TELEMETRY", "HF_HUB_OFFLINE")})
            return self.build(work)

        with patch.object(export_classify, "build", side_effect=build), \
                patch.object(export_classify, "compare", return_value=""), contextlib.redirect_stdout(io.StringIO()):
            export_classify.main()
        self.assertEqual(seen, {"ORT_DISABLE_TELEMETRY": "1", "HF_HUB_OFFLINE": "1"})

    def test_a_failed_check_leaves_no_file_behind(self):
        with patch.object(export_classify, "build", side_effect=self.build), \
                patch.object(export_classify, "compare", side_effect=SystemExit("no")), self.assertRaises(SystemExit):
            export_classify.main()
        self.assertEqual(list(self.target.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
