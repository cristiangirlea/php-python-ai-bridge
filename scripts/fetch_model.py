"""Fetch explicit data files from pinned public revisions. Never load remote code."""

import hashlib
import json
import os
from pathlib import Path
from typing import BinaryIO
from urllib.request import urlopen

# One directory per model under /cache/models, named for the task that loads it. Hashes are SHA-256 of the exact
# files at the revision.
MODELS = {
    "rerank-minilm-l6": {
        "repository": "Xenova/ms-marco-MiniLM-L-6-v2",
        "revision": "a09144355adeed5f58c8ed011d209bf8ee5a1fec",
        "license": "Apache-2.0",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model_quantized.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "model.onnx": "e9d8ebf845c413e981c175bfe49a3bfa9b3dcce2a3ba54875ee5df5a58639fbe",
        },
    },
    "rerank-bge-base": {
        "limit": 300 * 1024 * 1024,
        "repository": "Xenova/bge-reranker-base",
        "revision": "280bcc27a84e0b898c251e06fddb25171bd9b101",
        "license": "MIT",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model_quantized.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "48564c5c7d3fa64d85d95e65414a542385f88b0f128fd8d4163fd7a57f2be05c",
            "model.onnx": "dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244",
        },
    },
    "rerank": {
        "repository": "cross-encoder/ms-marco-TinyBERT-L2-v2",
        "revision": "81d1926f67cb8eee2c2be17ca9f793c7c3bd20cc",
        "license": "Apache-2.0",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "model.onnx": "0eac39ee56a3edf98d0beee17fa1bb368a5a1d8c8671b5afd6dd71677f8d8496",
        },
    },
    "embed": {
        "repository": "sentence-transformers/all-MiniLM-L6-v2",
        "revision": "1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
        "license": "Apache-2.0",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
            "model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
        },
    },
    # The int8 ONNX conversion of dslim/bert-base-NER published by Xenova: the weights are the
    # original author's, the conversion is not. Pinned by revision and hash like the others.
    "redact": {
        "repository": "Xenova/bert-base-NER",
        "revision": "8e892123e8b7c2c0c2bd1dcb598b7d244c4e53aa",
        "license": "MIT",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model_int8.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "343989712a36cd8b253efeaf8baf6a08b9d2583f78e395e83832e8ee9f8d8ee1",
            "model.onnx": "7de0a4606c65b60da275a72f37b76a102c41e2b79c6463096a9d0cb800bf3f2c",
        },
    },
    # The same author's uncased model, dslim/bert-base-NER-uncased, in the same converter's int8 conversion. The
    # cased model finds almost no name written in lower case; this one reads "rahim" as it reads "Rahim". Both share
    # dslim's label order, which NER_LABELS in the worker holds.
    "redact-uncased": {
        "repository": "Xenova/bert-base-NER-uncased",
        "revision": "5e99d439d48710336764eea7b6f8ff87f2f40ae4",
        "license": "MIT",
        "files": {"tokenizer.json": "tokenizer.json", "onnx/model_int8.onnx": "model.onnx"},
        "hashes": {
            "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
            "model.onnx": "37103d2168679e618ebaaa672ad33bcb1167c1776f840e1506a83527cb48b5a7",
        },
    },
    # The int8 ONNX conversion of cardiffnlp/twitter-roberta-base-sentiment-latest (revision
    # 3216a57f2a0d9c45a2e6c20157c20c49fb4bf9c7) published by Xenova: the weights are the original authors', under
    # CC BY 4.0, the licence named here; the conversion is not theirs, and its own card states no licence. The weights
    # were fine-tuned on the TweetEval sentiment subset (CC BY 3.0, and the terms of the platform its texts came from).
    # The worker loads the tokenizer and the model only; config.json is pinned so the smoke test can read id2label.
    "classify": {
        "repository": "Xenova/twitter-roberta-base-sentiment-latest",
        "revision": "f3ec4d0925f90c3ca7ee7814f52d6ee7cf180445",
        "license": "CC-BY-4.0 (the original weights; the conversion's card states none)",
        "files": {"config.json": "config.json", "tokenizer.json": "tokenizer.json",
                  "onnx/model_quantized.onnx": "model.onnx"},
        "hashes": {
            "config.json": "cdf2b36e0066bd9996e3b9fb3f7c095dc656a0e62c6e3a7327d4ff5541e55b51",
            "tokenizer.json": "1e6506713f00e34406a757acb80f9f3233c1c3950857d32bbc41bcd419d5d8b6",
            "model.onnx": "046f7e4cc46b399558fa9b2de966f6b0d42c69e4b01f582bfb4099b01a0bb5d7",
        },
    },
}
# Only the quantized BGE reranker needs more than the ordinary artifact cap.
LIMIT = 128 * 1024 * 1024
ROOT = Path("/cache/models")


def _create(path: Path) -> BinaryIO:
    """A new file at path: whatever sits there is removed first and an existing link is never followed."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    return os.fdopen(os.open(path, flags, 0o644), "wb")


def fetch(task: str, spec: dict) -> dict:
    directory = ROOT / task
    # The model volume may hold links, at the root or the task directory; every write below stays inside this one.
    if directory.resolve() != ROOT.parent.resolve() / ROOT.name / task:
        raise ValueError(f"Model directory {task} leaves {ROOT}")
    directory.mkdir(parents=True, exist_ok=True)
    repository, revision = spec["repository"], spec["revision"]
    limit = spec.get("limit", LIMIT)
    manifest = {"repository": repository, "revision": revision, "license": spec["license"], "files": {}}
    for source, destination in spec["files"].items():
        url = f"https://huggingface.co/{repository}/resolve/{revision}/{source}"
        temporary = directory / (destination + ".partial")
        total = 0
        digest = hashlib.sha256()
        with urlopen(url, timeout=60) as response, _create(temporary) as output:
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"Model artifact exceeds the {limit // (1024 * 1024)} MiB limit")
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest() != spec["hashes"][destination]:
            raise ValueError("Model artifact failed SHA-256 verification")
        temporary.replace(directory / destination)
        manifest["files"][destination] = {"sha256": digest.hexdigest(), "bytes": total}
    with _create(directory / "manifest.json.partial") as output:
        output.write((json.dumps(manifest, indent=2) + "\n").encode())
    (directory / "manifest.json.partial").replace(directory / "manifest.json")
    return manifest


def main():
    print(json.dumps({task: fetch(task, spec) for task, spec in MODELS.items()}, indent=2))


if __name__ == "__main__":
    main()
