"""Export the classify model from its authors' weights to ONNX, quantize it to int8 and compare the result.

Compose's classify-exporter runs this with network and the wheels scripts/export-classify.lock pins. It writes
config.json, tokenizer.json and model.onnx to EXPORT_DIR (default .cache/export/classify) and prints their SHA-256 and,
for docs/testing.md, a Markdown comparison with the unquantized export and with the third-party conversion the worker
used before. Repeated runs on one machine gave the same bytes; no other was tried. The weights are a pickle, read with PyTorch's weights-only loader, so
none of their code runs; the model's code is the pinned transformers wheel's.
"""

import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "worker"), str(REPO / "tests")]
import public_data  # noqa: E402
from ai_bridge import tasks  # noqa: E402  (standard library only at import)
from fetch_model import fetch  # noqa: E402
from model_cases import CLASSIFY_CASES  # noqa: E402
from ner_measure import parse_conll  # noqa: E402

SOURCE = {
    "limit": 512 * 1024 * 1024,
    "repository": "cardiffnlp/twitter-roberta-base-sentiment-latest",
    "revision": "3216a57f2a0d9c45a2e6c20157c20c49fb4bf9c7",
    "license": "CC-BY-4.0",
    "files": {name: name for name in ("config.json", "merges.txt", "vocab.json", "special_tokens_map.json",
                                      "pytorch_model.bin")},
    "hashes": {
        "config.json": "d2fba19997da698157196ba16f5fcb30a97a7551cef6845a0f3d743ee19c6129",
        "merges.txt": "1ce1664773c50f3e0cc8842619a93edc4624525b728b188a9e0be33b7726adc5",
        "vocab.json": "06b4d46c8e752d410213d9548eb27a54db70fda0319b6271fb8d59dead5e1cab",
        "special_tokens_map.json": "378eb3bf733eb16e65792d7e3fda5b8a4631387ca04d2015199c4d4f22ae554d",
        "pytorch_model.bin": "4d24a3e32a88ed1c4e5b789fc6644e2e767500554e954b27dccf52a8e762cbae",
    },
}
# The int8 file the worker used before, for the comparison only.
CONVERSION = {
    "repository": "Xenova/twitter-roberta-base-sentiment-latest",
    "revision": "f3ec4d0925f90c3ca7ee7814f52d6ee7cf180445",
    "license": "none stated by the conversion's card",
    "files": {"tokenizer.json": "tokenizer.json", "onnx/model_quantized.onnx": "model.onnx"},
    "hashes": {
        "tokenizer.json": "1e6506713f00e34406a757acb80f9f3233c1c3950857d32bbc41bcd419d5d8b6",
        "model.onnx": "046f7e4cc46b399558fa9b2de966f6b0d42c69e4b01f582bfb4099b01a0bb5d7",
    },
}
# In the checkpoint but not in the classifier: the pooler it was pretrained with, and a buffer the model computes.
UNUSED = {"roberta.pooler.dense.weight", "roberta.pooler.dense.bias", "roberta.embeddings.position_ids"}
# From 20 on GELU is one operator. Written out as its parts, ONNX Runtime does not recognise it and runs it slower.
OPSET = 20
TOLERANCE = 1e-3
# Below this share of labels kept, the quantization is broken rather than lossy: one scale per tensor kept 76 %.
LEAST_AGREEMENT = 0.9


def check_keys(missing: list[str], unexpected: list[str]) -> None:
    if missing or set(unexpected) != UNUSED:
        raise SystemExit(f"the weights do not fit the model: missing {missing}, unexpected {unexpected}")


def check_labels(id2label: dict[int, str]) -> None:
    labels = tuple(id2label[index] for index in sorted(id2label))
    if labels != tasks.CLASSIFY_LABELS:
        raise SystemExit(f"the model's labels are {labels}, the worker's are {tasks.CLASSIFY_LABELS}")


def load_model(source: Path) -> Any:
    import torch
    from transformers import RobertaConfig, RobertaForSequenceClassification

    config = RobertaConfig.from_pretrained(source)
    config._attn_implementation = "eager"
    check_labels(config.id2label)
    model = RobertaForSequenceClassification(config).eval()
    weights = torch.load(source / "pytorch_model.bin", map_location="cpu", weights_only=True)
    result = model.load_state_dict(weights, strict=False)
    check_keys(result.missing_keys, result.unexpected_keys)
    return model


def strip(model: Any) -> None:
    """Drop what the exporter records about its own run: stack traces with this machine's paths, and graph notes."""
    graph = model.graph
    for part in (model, graph, *graph.node, *graph.input, *graph.output, *graph.value_info, *graph.initializer):
        part.ClearField("metadata_props")
        part.ClearField("doc_string")


def export(model: Any, target: Path) -> None:
    import onnx
    import torch

    class Logits(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.model = model

        def forward(self, input_ids: Any, attention_mask: Any) -> Any:
            return self.model(input_ids=input_ids, attention_mask=attention_mask).logits

    ids = torch.full((2, 16), 5, dtype=torch.int64)
    sizes = {0: torch.export.Dim("batch"), 1: torch.export.Dim("sequence")}
    raw = target.with_name("raw.onnx")
    torch.onnx.export(Logits(), (ids, torch.ones_like(ids)), str(raw), dynamo=True, external_data=False,
                      opset_version=OPSET, input_names=["input_ids", "attention_mask"], output_names=["logits"],
                      dynamic_shapes=(sizes, sizes))
    graph = onnx.load(raw)
    strip(graph)
    onnx.save(graph, target)
    raw.unlink()


def quantize(source: Path, target: Path) -> None:
    import onnx
    from onnxruntime.quantization import QuantType, quantize_dynamic

    # One scale per channel, and weights in 7 bits: without VNNI instructions a CPU's sums of full 8-bit products
    # saturate, so a file that used them would answer differently from one machine to the next.
    quantize_dynamic(source, target, weight_type=QuantType.QInt8, per_channel=True, reduce_range=True)
    # With the inner shapes recorded, ONNX Runtime fuses each residual sum with its layer normalization into an
    # operator that is several times slower on a CPU. It needs none of them: it infers shapes when it loads the file.
    graph = onnx.load(target)
    graph.graph.ClearField("value_info")
    onnx.save(graph, target)


def logits(directory: Path, texts: list[str]) -> list[list[float]]:
    """Each text's three logits, one text per pass, through the worker's own loader."""
    tokenizer, session, names = tasks._load_onnx(directory, 512, 0)
    rows: list[list[float]] = []
    for text in texts:
        inputs = tasks._tensors(tokenizer.encode_batch([text]))
        outputs = session.run(None, {key: value for key, value in inputs.items() if key in names})
        rows.extend(tasks._output(session, outputs, "logits").tolist())
    return rows


def original_logits(model: Any, directory: Path, texts: list[str]) -> list[list[float]]:
    import torch

    tokenizer, _, _ = tasks._load_onnx(directory, 512, 0)
    rows: list[list[float]] = []
    with torch.inference_mode():
        for text in texts:
            inputs = tasks._tensors(tokenizer.encode_batch([text]))
            rows.extend(model(input_ids=torch.from_numpy(inputs["input_ids"]),
                              attention_mask=torch.from_numpy(inputs["attention_mask"])).logits.tolist())
    return rows


def furthest(left: list[list[float]], right: list[list[float]]) -> float:
    gaps = [abs(a - b) for one, other in zip(left, right, strict=True) for a, b in zip(one, other, strict=True)]
    # max() can pass over a NaN, and no comparison with one is ever true.
    return max(gaps) if all(map(math.isfinite, gaps)) else math.inf


def shares(row: list[float]) -> list[float]:
    top = max(row)
    weights = [math.exp(value - top) for value in row]
    return [weight / sum(weights) for weight in weights]


def agreement(left: list[list[float]], right: list[list[float]]) -> dict[str, Any]:
    """How many texts keep their label, and how far the probability of any one label moves."""
    moved = sorted(max(abs(a - b) for a, b in zip(shares(one), shares(other), strict=True))
                   for one, other in zip(left, right, strict=True))
    return {
        "texts": len(moved),
        "same": sum(one.index(max(one)) == other.index(max(other)) for one, other in zip(left, right, strict=True)),
        "mean": sum(moved) / len(moved),
        "p95": moved[math.ceil(0.95 * len(moved)) - 1],
        "max": moved[-1],
    }


def check_cases(name: str, rows: list[list[float]]) -> None:
    found = [entry["label"] for entry in tasks._labelled(rows)]
    if found != [label for _, label in CLASSIFY_CASES]:
        raise SystemExit(f"{name} labels the smoke test's texts {found}")


def check_agreement(row: dict[str, Any]) -> None:
    if row["same"] < LEAST_AGREEMENT * row["texts"]:
        raise SystemExit(f"the int8 file keeps {row['same']} of {row['texts']} labels")


def table(rows: list[tuple[str, dict[str, Any]]]) -> str:
    lines = ["| Compared | Same label | Mean change | p95 change | Max change |", "| --- | --- | --- | --- | --- |"]
    for label, row in rows:
        lines.append(f"| {label} | {row['same']} of {row['texts']} ({100 * row['same'] / row['texts']:.1f} %) | "
                     f"{row['mean']:.3f} | {row['p95']:.3f} | {row['max']:.3f} |")
    return "\n".join(lines)


def sample() -> list[str]:
    """Real social media text, which the model was made for. WNUT-17 has no sentiment labels: only agreement is read."""
    with tempfile.TemporaryDirectory() as temporary:
        data = public_data.fetch("wnut17", Path(temporary)).read_bytes()
    return [item["text"] for item in parse_conll(data.decode("utf-8"))]


def describe(directory: Path) -> dict[str, dict[str, Any]]:
    found = {}
    for path in sorted(directory.iterdir()):
        data = path.read_bytes()
        found[path.name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    return found


def build(work: Path) -> Any:
    """Write work/fp32 and work/int8 from the authors' files, and return the original model they came from."""
    from transformers import AutoTokenizer

    fetch("source", SOURCE, work)
    source, fp32, int8 = work / "source", work / "fp32", work / "int8"
    fp32.mkdir()
    int8.mkdir()
    model = load_model(source)
    export(model, fp32 / "model.onnx")
    AutoTokenizer.from_pretrained(source).backend_tokenizer.save(str(fp32 / "tokenizer.json"))
    quantize(fp32 / "model.onnx", int8 / "model.onnx")
    shutil.copyfile(fp32 / "tokenizer.json", int8 / "tokenizer.json")
    shutil.copyfile(source / "config.json", int8 / "config.json")
    return model


def compare(model: Any, work: Path) -> str:
    fp32, int8, conversion = work / "fp32", work / "int8", work / "conversion"
    fetch("conversion", CONVERSION, work)
    cases = [text for text, _ in CLASSIFY_CASES]
    distance = furthest(original_logits(model, fp32, cases), logits(fp32, cases))
    if distance > TOLERANCE:
        raise SystemExit(f"the export's logits are {distance} away from the original model's")
    texts = cases + sample()
    with ThreadPoolExecutor(3) as pool:
        exact, own, other = pool.map(lambda directory: logits(directory, texts), (fp32, int8, conversion))
    check_cases("the int8 file", own[:len(cases)])
    check_cases("the conversion", other[:len(cases)])
    kept = agreement(exact, own)
    check_agreement(kept)
    return (f"Largest logit difference between the original model and its unquantized export: {distance:.6f}.\n\n"
            + table([("int8 export and its unquantized original", kept),
                     ("earlier conversion and the same original", agreement(exact, other)),
                     ("int8 export and the earlier conversion", agreement(own, other))]))


def main() -> None:
    # Neither library may call home: ONNX Runtime's telemetry, and the hub client transformers brings.
    os.environ.update(ORT_DISABLE_TELEMETRY="1", HF_HUB_OFFLINE="1")
    target = Path(os.environ.get("EXPORT_DIR", REPO / ".cache" / "export" / "classify"))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        work = Path(temporary).resolve()
        comparison = compare(build(work), work)
        files = describe(work / "int8")
        # Only now, so files that failed a check are never left where they would be published from.
        target.mkdir(exist_ok=True)
        for path in (work / "int8").iterdir():
            path.replace(target / path.name)
    print(json.dumps(files, indent=2))
    print(comparison)


if __name__ == "__main__":
    main()
