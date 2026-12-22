"""Measure single-source recall on local datagen QA output. See docs/testing.md."""

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from ai_bridge.server import MAX_BODY
from ai_bridge.tasks import (
    EMBED_DIMENSIONS,
    MAX_FIELD_CHARACTERS,
    MAX_TEXTS,
    MAX_TOTAL_CHARACTERS,
    MODEL_NAMES,
    RERANK_MODELS,
    validate,
)
from benchmark import wait_ready
from ner_measure import finish

SHORTLIST = 20
CUTOFFS = (1, 5, 10)
COMPONENT_SCALE = 1_000_000  # The worker sends six decimal places.


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def records(path, digest, count):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("input does not match manifest")
    lines = raw.splitlines()
    if type(count) is not int or count < 1 or len(lines) != count:
        raise ValueError("invalid input count")
    for line in lines:
        item = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(item, dict):
            raise ValueError("expected a JSON object")
        yield item


def text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARACTERS:
        raise ValueError("invalid or oversized text")
    value.encode("utf-8")  # reject unpaired surrogates
    return value


def load(corpus, dataset):
    """Check the two inputs used for retrieval. Ignore endpoints, answers and generated scores."""
    manifest = json.loads((dataset / "manifest.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    if "judge" in manifest:
        raise ValueError("use the generation output before the judge pass")
    source = manifest["corpus"]
    docs, positions = [], {}
    for doc in records(corpus, source["sha256"], source["documents"]):
        key = text(doc["id"])
        if key in positions:
            raise ValueError("duplicate document ID")
        positions[key] = len(docs)
        docs.append(text(doc["text"]))

    queries, skipped, last = [], 0, -1
    digest = manifest["files"]["data.jsonl"]["sha256"]
    for row in records(dataset / "data.jsonl", digest, manifest["counts"]["accepted"]):
        if type(row["index"]) is not int or row["index"] <= last or type(row["answerable"]) is not bool:
            raise ValueError("invalid record index or answerability")
        last = row["index"]
        question = text(row["question"])
        ids, ref = row["document_ids"], row["document_id"]
        if not isinstance(ids, list) or not ids or not all(isinstance(d, str) and d in positions for d in ids):
            raise ValueError("invalid source documents")
        if row["answerable"]:
            if ids != [ref]:
                raise ValueError("expected one matching source document")
            queries.append((question, positions[ref]))
        elif ref is not None or len(set(ids)) != len(ids):
            raise ValueError("invalid unanswerable record")
        else:
            skipped += 1
    if not queries:
        raise ValueError("no answerable questions")
    return docs, queries, skipped


def batches(texts):
    """Pack in input order using the same JSON encoding as benchmark.call."""
    def body(items):
        return {"task": "embed", "timeout_ms": 120000, "input": {"texts": items}}

    batch = []
    size = characters = 0
    overhead = len(json.dumps(body([])))
    for item in texts:
        # json.dumps defaults to ASCII and separates array elements with a comma and space.
        encoded = len(json.dumps(item))
        if batch and (len(batch) == MAX_TEXTS or characters + len(item) > MAX_TOTAL_CHARACTERS
                      or overhead + size + 2 + encoded > MAX_BODY):
            yield body(batch)
            batch = []
            size = characters = 0
        size += encoded + (2 if batch else 0)
        characters += len(item)
        batch.append(item)
    if batch:
        yield body(batch)


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def evaluate(base, docs, queries):
    models = {}

    def job(body):
        task = body["task"]
        validate(task, body["input"])
        if len(json.dumps(body)) > MAX_BODY:
            raise ValueError("job too large to send without truncation")
        result = finish(base, body)
        model = result["model"]
        if not isinstance(model, str) or not model.strip() or models.setdefault(task, model) != model:
            raise ValueError("missing or inconsistent model")
        return result

    def embed(texts):
        for body in batches(texts):
            result = job(body)
            vectors = result["vectors"]
            if (type(result["dimensions"]) is not int or result["dimensions"] != EMBED_DIMENSIONS
                    or not isinstance(vectors, list)
                    or len(vectors) != len(body["input"]["texts"])):
                raise ValueError("wrong embedding shape")
            for vector in vectors:
                if (not isinstance(vector, list) or len(vector) != EMBED_DIMENSIONS
                        or not all(finite(x) for x in vector) or abs(math.hypot(*vector) - 1) > 1e-5):
                    raise ValueError("invalid unit vector")
                # Integer dot products keep exact decimal ties in corpus order at the shortlist boundary.
                scaled = [round(x * COMPONENT_SCALE) for x in vector]
                if any(v / COMPONENT_SCALE != x for v, x in zip(scaled, vector, strict=True)):
                    raise ValueError("unexpected embedding precision")
                yield scaled

    vectors = list(embed(docs))
    ranks = []
    for (question, source), query in zip(queries, embed([q for q, _ in queries]), strict=True):
        # Stable ties follow corpus order. The worker breaks rerank ties by shortlist position.
        scores = [math.sumprod(query, vector) for vector in vectors]
        order = sorted(range(len(docs)), key=scores.__getitem__, reverse=True)
        candidates = order[:SHORTLIST]
        payload = {"query": question, "documents": [docs[i] for i in candidates]}
        ranked = job({"task": "rerank", "timeout_ms": 120000, "input": payload})["rankings"]
        if not isinstance(ranked, list) or len(ranked) != len(candidates):
            raise ValueError("wrong ranking size")
        indices = [item["index"] for item in ranked]
        if (any(type(i) is not int for i in indices) or sorted(indices) != list(range(len(candidates)))
                or not all(finite(item["score"]) for item in ranked)
                or ranked != sorted(ranked, key=lambda item: (-item["score"], item["index"]))):
            raise ValueError("invalid ranking")
        before = order.index(source)
        after = indices.index(before) if before < len(candidates) else before
        ranks.append((before + 1, after + 1))
    return ranks, models


def report(ranks):
    total = len(ranks)
    found = sum(a <= SHORTLIST for a, _ in ranks)
    rows = [f"Source in top {SHORTLIST}: {found}/{total} ({found / total:.4f})", "",
            "| k | Embed hits | Recall | Reranked hits | Recall | Gained | Lost |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for k in CUTOFFS:
        left = sum(a <= k for a, _ in ranks)
        right = sum(b <= k for _, b in ranks)
        gained = sum(b <= k < a for a, b in ranks)
        lost = sum(a <= k < b for a, b in ranks)
        rows.append(f"| {k} | {left} | {left / total:.4f} | {right} | {right / total:.4f} | {gained} | {lost} |")
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("dataset", type=Path)
    args = parser.parse_args(argv)
    base = os.environ.get("RELEVANCE_TARGET", "http://model-worker:8090")
    try:
        docs, queries, skipped = load(args.corpus, args.dataset)
        if wait_ready(base)["backend"] != "onnx":
            raise ValueError("expected the model worker")
        ranks, models = evaluate(base, docs, queries)
        if (models["embed"] != MODEL_NAMES["onnx"]["embed"]
                or models["rerank"] not in {name for _, name, _ in RERANK_MODELS.values()}):
            raise ValueError("unexpected worker models")
    except (OSError, KeyError, TypeError, ValueError, OverflowError, SystemExit):
        raise SystemExit("Check the generated inputs, worker configuration and job results.") from None
    print(f"{len(docs)} documents, {len(queries)} answerable questions, {skipped} unanswerable skipped")
    print(f"Embed: {models['embed']}\nRerank: {models['rerank']}")
    print(report(ranks))


if __name__ == "__main__":
    main()
