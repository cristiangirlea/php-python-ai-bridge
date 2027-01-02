"""Explicit task allowlist. Requests never select imports or executable code."""

import hashlib
import ipaddress
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType
from typing import Any

MAX_DOCUMENTS = 512
# Query-document pairs per forward pass. An estimate, not a measurement: at 512 tokens TinyBERT-L2 keeps
# roughly 3.5 MiB of activations per pair, far inside the model worker's 2048 MiB. The benchmark's worst-case
# row runs a full batch of 32 pairs at 512 tokens inside that limit.
RERANK_BATCH_SIZE = 32
# 32 vectors of 384 six-decimal components stay well inside the PHP client's 262144 byte response cap.
MAX_TEXTS = 32
MAX_FIELD_CHARACTERS = 8192
# Chosen to leave headroom under the 262144 byte request limit for ASCII payloads.
# Multi-byte text reaches that byte limit first and is rejected by the transport.
MAX_TOTAL_CHARACTERS = 200000
# A redact result's encoded size: the 262144 bytes a client reads, less 1024 for the job envelope around it.
MAX_RESULT_BYTES = 261120
EMBED_DIMENSIONS = 384
# What every result's "model" field says, by backend and task. The MCP server keeps its own copy
# (it cannot import the worker); tests/mcp/test_models.py fails if the two drift apart.
MODEL_NAMES = {
    "lexical": {"rerank": "lexical-demo-not-a-model", "embed": "hashing-bow-not-a-model",
                "redact": "rules-only-not-a-model", "classify": "word-list-demo-not-a-model"},
    "onnx": {"rerank": "cross-encoder/ms-marco-TinyBERT-L2-v2", "embed": "sentence-transformers/all-MiniLM-L6-v2",
             "redact": "Xenova/bert-base-NER:int8+Xenova/bert-base-NER-uncased:int8",
             "classify": "cristiangirlea/twitter-roberta-base-sentiment-latest-onnx-int8:int8"},
}
# MISC (nationalities, events, products) is deliberately not offered: it is the noisiest class and rarely personal data.
REDACT_ENTITIES = ("PER", "ORG", "LOC")
REDACT_DEFAULTS = {"entities": ["PER"], "min_score": 0.85}
# Label order of dslim/bert-base-NER and dslim/bert-base-NER-uncased, which share it; the smoke tests fail loudly if a
# re-pinned model changes it.
NER_LABELS = ("O", "B-MISC", "I-MISC", "B-PER", "I-PER", "B-ORG", "I-ORG", "B-LOC", "I-LOC")
# Default ONNX directories, each holding the tokenizer.json and model.onnx that scripts/fetch_model.py writes.
MODEL_DIRECTORIES = ("rerank", "embed", "redact", "redact-uncased", "classify")
# The id2label order in config.json of cardiffnlp/twitter-roberta-base-sentiment-latest and of its pinned export;
# the smoke tests fail loudly if a re-pinned model changes it.
CLASSIFY_LABELS = ("negative", "neutral", "positive")
# Texts per forward pass. One at a time keeps peak memory that of a single 512-token text whatever the batch, pads
# nothing, and gives a text the same score in any company: a dynamically quantized model scales each tensor by its
# own range, so texts sharing a pass would shift each other's logits.
CLASSIFY_BATCH_SIZE = 1
# The demo backend's whole vocabulary: it counts these words and knows nothing else.
DEMO_POSITIVE = frozenset("good great excellent love happy wonderful best amazing fantastic pleased perfect thanks".split())
DEMO_NEGATIVE = frozenset("bad terrible awful hate sad worst horrible poor broken angry useless disappointed".split())
RERANK_MODELS = {
    "tinybert": ("rerank", "cross-encoder/ms-marco-TinyBERT-L2-v2", 32),
    "minilm-l6": ("rerank-minilm-l6", "Xenova/ms-marco-MiniLM-L-6-v2", 8),
    "bge-base": ("rerank-bge-base", "Xenova/bge-reranker-base", 4),
}


def rerank_model() -> tuple[str, str, int]:
    choice = os.environ.get("BRIDGE_RERANK_MODEL", "tinybert")
    if choice not in RERANK_MODELS:
        raise SystemExit("BRIDGE_RERANK_MODEL must be tinybert, minilm-l6 or bge-base")
    return RERANK_MODELS[choice]


MODEL_NAMES["onnx"]["rerank"] = rerank_model()[1]


# Present only with BRIDGE_TEST_TASKS=1, for the fault tests.
TEST_TASKS = ("test.delay", "test.crash", "test.error", "test.inspect")
# Called with (completed, total) as a task advances.
Progress = Callable[[int, int], None]
# A found span of text, as (start, end) offsets.
Finder = Callable[[str], Iterator[tuple[int, int]]]


class InvalidInput(ValueError):
    pass


class ResultTooLarge(Exception):
    """The result would not fit a response a client reads; the job fails with a code of its own."""


def _text(value: object, name: str) -> int:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARACTERS:
        raise InvalidInput(f"{name} must contain 1-{MAX_FIELD_CHARACTERS} characters")
    try:
        # JSON escapes can produce lone surrogates that no tokenizer or encoder accepts.
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidInput(f"{name} must be valid Unicode text") from None
    return len(value)


def _strings(values: object, plural: str, singular: str, limit: int, extra: int = 0) -> None:
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise InvalidInput(f"{plural} must contain 1-{limit} strings")
    if extra + sum(_text(value, f"each {singular}") for value in values) > MAX_TOTAL_CHARACTERS:
        raise InvalidInput(f"{plural} must total at most {MAX_TOTAL_CHARACTERS} characters")


def validate(task: str, payload: object, test_tasks: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise InvalidInput("input must be an object")
    if test_tasks and task in TEST_TASKS:
        if set(payload) - {"seconds", "value"}:
            raise InvalidInput("unknown input field")
        seconds = payload.get("seconds", 0.05)
        # The range check alone refuses NaN and infinity, and never converts a huge int to a float.
        if type(seconds) not in (int, float) or not 0 <= seconds <= 10:
            raise InvalidInput("seconds must be between 0 and 10")
        if task == "test.inspect":
            parts = payload.get("value", [])
            if not isinstance(parts, list) or any(not isinstance(part, str) for part in parts):
                raise InvalidInput("value must be a list of strings")
        return payload
    if task == "embed":
        if set(payload) != {"texts"}:
            raise InvalidInput("embed requires only texts")
        _strings(payload["texts"], "texts", "text", MAX_TEXTS)
        return payload
    if task == "classify":
        if set(payload) != {"texts"}:
            raise InvalidInput("classify requires only texts")
        _strings(payload["texts"], "texts", "text", MAX_TEXTS)
        return payload
    if task == "redact":
        if ("text" in payload) == ("texts" in payload) or set(payload) - {"text", "texts", "entities", "min_score"}:
            raise InvalidInput("redact requires either text or texts, with optional entities and min_score")
        if "texts" in payload:
            _strings(payload["texts"], "texts", "text", MAX_TEXTS)
        else:
            _text(payload["text"], "text")
        entities = payload.get("entities", REDACT_DEFAULTS["entities"])
        if (not isinstance(entities, list)
                or any(not isinstance(entity, str) or entity not in REDACT_ENTITIES for entity in entities)
                or len(set(entities)) != len(entities)):
            raise InvalidInput("entities must be distinct labels among PER, ORG and LOC")
        min_score = payload.get("min_score", REDACT_DEFAULTS["min_score"])
        if type(min_score) not in (int, float) or not 0 <= min_score <= 1:
            raise InvalidInput("min_score must be a number between 0 and 1")
        return payload
    if task != "rerank":
        raise InvalidInput("unknown task")
    if not {"query", "documents"} <= set(payload) or set(payload) - {"query", "documents", "top_k"}:
        raise InvalidInput("rerank requires query and documents, with an optional top_k")
    query, documents = payload["query"], payload["documents"]
    _strings(documents, "documents", "document", MAX_DOCUMENTS, extra=_text(query, "query"))
    top_k = payload.get("top_k", len(documents))
    # type() rejects bool, which int subclasses and would otherwise pass a range check.
    if type(top_k) is not int or not 1 <= top_k <= len(documents):
        raise InvalidInput("top_k must be an integer between 1 and the document count")
    return payload


def execute(task: str, payload: dict[str, Any], backend: str, model_dir: str, progress: Progress) -> dict[str, Any]:
    if task == "test.crash":
        os._exit(17)
    if task == "test.error":
        raise RuntimeError("This internal exception must not reach the client")
    if task == "test.delay":
        progress(0, 1)
        time.sleep(payload.get("seconds", 0.05))
        progress(1, 1)
        return {"value": payload.get("value")}
    if task == "test.inspect":
        return _inspect(payload.get("value", []))
    if task == "embed":
        return _embed(payload["texts"], backend, model_dir, progress)
    if task == "redact":
        return _redact(payload, backend, model_dir, progress)
    if task == "classify":
        return _classify(payload["texts"], backend, model_dir, progress)

    query, documents = payload["query"], payload["documents"]
    total = len(documents)
    # Ceiling division bounds progress to at most 66 messages so a large set
    # cannot flood the coordinator pipe.
    step = -(-total // 64)
    last = -step

    def report(completed: int) -> None:
        nonlocal last
        if completed == total or completed // step > last // step:
            progress(completed, total)
            last = completed

    report(0)
    if backend == "onnx":
        directory, model, batch_size = rerank_model()
        tokenizer, session, names = _onnx(Path(model_dir) / directory, 512)
        scores = _score_pairs(tokenizer, session, names, query, documents, report, batch_size=batch_size)
    else:
        words = set(re.findall(r"\w+", query.casefold()))
        scores = []
        for i, document in enumerate(documents):
            other = set(re.findall(r"\w+", document.casefold()))
            scores.append(len(words & other) / max(1, len(words)))
            report(i + 1)
        model = MODEL_NAMES["lexical"]["rerank"]
    if any(not math.isfinite(score) for score in scores):
        raise ValueError("model returned a non-finite score")
    rankings = [{"index": i, "score": score} for i, score in enumerate(scores)]
    rankings.sort(key=lambda item: (-item["score"], item["index"]))
    # validate() guarantees 1 <= top_k <= len(documents) whenever the key is present.
    return {"rankings": rankings[:payload.get("top_k", total)], "model": model}


def _reachable_holding(needle: str, roots: list[object]) -> int:
    """How many distinct strings reachable from the roots contain the needle, following every reference the
    collector knows of, the needle object itself excepted. The collector does not track a dict or tuple of plain
    strings, so such a container is reached through whatever holds it rather than listed on its own; the walk
    therefore starts from every tracked object and every frame's locals and follows referents until nothing new
    is found."""
    import gc

    seen, queue, held = {id(roots), id(needle)}, list(roots), 0
    while queue:
        item = queue.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (str, bytes)):
            text = item if isinstance(item, str) else item.decode("utf-8", "replace")
            held += needle in text
            continue
        queue.extend(gc.get_referents(item))
    return held


def _inspect(parts: list[str]) -> dict[str, Any]:
    """What a test may ask a worker child about itself: its process id, whether a service token variable or the text
    joined from parts reached its environment or its initial environment block (which unsetenv leaves in place), and
    how many strings reachable from any live object or any frame's locals still hold that text, which no earlier job
    of the child may have left behind. The parts are joined here so that the question itself does not hold the answer;
    the joined copy is always a new object, so it is left out of the count by identity."""
    import gc
    import sys

    needle = ("".join(parts) + "\0")[:-1]
    held = 0
    if needle:
        # Every frame's locals but this function's own, read first: before 3.13 a frame's f_locals is a dict
        # cached on the frame and brought up to date only when it is read, so a read here drops what an earlier
        # inspection left in it before the collector's objects are listed. The own frame is known by id, not
        # held: a frame object still referenced when its function returns takes over the locals.
        roots: list[object] = []
        own = id(sys._getframe())
        frame: FrameType | None
        for frame in sys._current_frames().values():
            while frame is not None:
                if id(frame) != own:
                    roots.extend(frame.f_locals.values())
                frame = frame.f_back
        gc.collect()
        roots.extend(gc.get_objects())
        held = _reachable_holding(needle, roots)
    in_block: bool | None
    needle_in_block: bool | None
    try:
        with open("/proc/self/environ", "rb") as environ:
            block = environ.read().split(b"\0")
        in_block = any(entry.startswith((b"BRIDGE_TOKEN=", b"BRIDGE_TOKENS=")) for entry in block)
        needle_in_block = bool(needle) and any(needle.encode() in entry for entry in block)
    except OSError:
        in_block = needle_in_block = None  # no procfs here
    return {"pid": os.getpid(), "token_in_environment": "BRIDGE_TOKEN" in os.environ or "BRIDGE_TOKENS" in os.environ,
            "token_file_in_environment": "BRIDGE_TOKENS_FILE" in os.environ,
            "token_in_environment_block": in_block, "held": held,
            "needle_in_environment": bool(needle) and any(needle in value for value in os.environ.values()),
            "needle_in_environment_block": needle_in_block}


def _tensors(encodings: list[Any]) -> dict[str, Any]:
    """The model inputs for a list of encodings of equal length, as int64 arrays. The only numpy touchpoint."""
    import numpy as np

    return {
        "input_ids": np.array([item.ids for item in encodings], dtype=np.int64),
        "attention_mask": np.array([item.attention_mask for item in encodings], dtype=np.int64),
        "token_type_ids": np.array([item.type_ids for item in encodings], dtype=np.int64),
    }


def _score_pairs(tokenizer: Any, session: Any, names: set[str], query: str, documents: list[str],
                 report: Callable[[int], None], batch_size: int = RERANK_BATCH_SIZE) -> list[float]:
    """One cross-encoder forward pass per batch of (query, document) pairs, scores in document order.

    The tokenizer pads each batch to its own longest pair and the attention mask hides the padding, so a
    document scores the same whichever batch it lands in.
    """
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    scores: list[float] = []
    for start in range(0, len(documents), batch_size):
        batch = documents[start:start + batch_size]
        inputs = _tensors(tokenizer.encode_batch([(query, document) for document in batch]))
        outputs = session.run(None, {key: value for key, value in inputs.items() if key in names})
        # The cross-encoder has one label, so logits are [batch, 1]; anything else is a different model.
        values = [float(value) for value in _output(session, outputs, "logits").reshape(-1)]
        if len(values) != len(batch):
            raise ValueError("model returned the wrong number of scores")
        scores.extend(values)
        report(len(scores))
    return scores


# Loaded tokenizers and sessions by model directory and tokenizer settings. A worker child loads each model it needs
# once, on first use, and keeps it for its next jobs; the coordinator never runs a task, so it holds none.
_LOADED: dict[tuple[str, int, int], tuple[Any, Any, set[str]]] = {}


def _onnx(directory: Path, max_length: int, stride: int = 0) -> tuple[Any, Any, set[str]]:
    key = (str(directory), max_length, stride)
    if key not in _LOADED:
        _LOADED[key] = _load_onnx(directory, max_length, stride)
    return _LOADED[key]


def _load_onnx(directory: Path, max_length: int, stride: int) -> tuple[Any, Any, set[str]]:
    # Optional dependencies are installed separately; no runtime downloads.
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=max_length, stride=stride)
    pad_token = "<pad>" if tokenizer.token_to_id("<pad>") is not None else "[PAD]"
    pad_id = tokenizer.token_to_id(pad_token)
    if pad_id is None:
        raise ValueError("tokenizer has no pad token")
    tokenizer.enable_padding(pad_token=pad_token, pad_id=pad_id)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(directory / "model.onnx"), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session, {item.name for item in session.get_inputs()}


def missing_models(model_dir: str) -> list[str]:
    """The model directories under model_dir that lack either file, in MODEL_DIRECTORIES order."""
    return [name for name in (rerank_model()[0], *MODEL_DIRECTORIES[1:])
            if not all((Path(model_dir) / name / file).is_file() for file in ("tokenizer.json", "model.onnx"))]


def _signed_counts(words: list[str]) -> list[float]:
    # sha256 keeps the demo stable across processes; hash() is salted per process.
    vector = [0.0] * EMBED_DIMENSIONS
    for word in words:
        digest = hashlib.sha256(word.encode()).digest()
        vector[int.from_bytes(digest[:4], "big") % EMBED_DIMENSIONS] += 1.0 if digest[4] & 1 else -1.0
    return vector


def _hashing_vector(text: str) -> list[float]:
    vector = _signed_counts(re.findall(r"\w+", text.casefold()) or [text.strip()])
    if not any(vector):
        # Opposite signs in a shared bucket can cancel exactly; a single token never does.
        vector = _signed_counts([text.strip()])
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector]


def _embed(texts: list[str], backend: str, model_dir: str, progress: Progress) -> dict[str, Any]:
    total = len(texts)
    progress(0, total)
    if backend == "onnx":
        import numpy as np

        # The model was trained on 256 word pieces; longer input is truncated, not rejected.
        tokenizer, session, names = _onnx(Path(model_dir) / "embed", 256)
        inputs = _tensors(tokenizer.encode_batch(texts))
        outputs = session.run(None, {key: value for key, value in inputs.items() if key in names})
        hidden = _output(session, outputs, "last_hidden_state")
        # Mean pooling over attended tokens, then unit length, as sentence-transformers does.
        mask = inputs["attention_mask"][:, :, None].astype(hidden.dtype)
        pooled = (hidden * mask).sum(axis=1) / np.clip(mask.sum(axis=1), 1e-9, None)
        vectors = (pooled / np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)).tolist()
        model = MODEL_NAMES["onnx"]["embed"]
    else:
        vectors = [_hashing_vector(text) for text in texts]
        model = MODEL_NAMES["lexical"]["embed"]
    # Six decimals bound the JSON size; unit vectors keep dot product equal to cosine.
    vectors = [[round(float(value), 6) for value in vector] for vector in vectors]
    if any(len(vector) != EMBED_DIMENSIONS for vector in vectors):
        raise ValueError("model returned the wrong number of dimensions")
    if any(not math.isfinite(value) for vector in vectors for value in vector):
        raise ValueError("model returned a non-finite component")
    progress(total, total)
    return {"model": model, "dimensions": EMBED_DIMENSIONS, "vectors": vectors}


def _labelled(rows: list[list[float]]) -> list[dict[str, Any]]:
    """One label and score per row of three logits: the most probable class and its softmax probability."""
    results: list[dict[str, Any]] = []
    for row in rows:
        if len(row) != len(CLASSIFY_LABELS):
            raise ValueError("model returned the wrong number of classes")
        if any(not math.isfinite(value) for value in row):
            raise ValueError("model returned a non-finite score")
        # Shifted by the largest logit, so no exponent overflows and the label's own weight is exactly one.
        top = max(row)
        share = 1.0 / sum(math.exp(value - top) for value in row)
        results.append({"label": CLASSIFY_LABELS[row.index(top)], "score": round(share, 4)})
    return results


def _word_list_logits(text: str) -> list[float]:
    # The majority of listed words decides; a tie, or no listed word at all, leaves neutral on top by a half.
    words = re.findall(r"\w+", text.casefold())
    negative = sum(word in DEMO_NEGATIVE for word in words)
    positive = sum(word in DEMO_POSITIVE for word in words)
    return [float(negative), min(negative, positive) + 0.5, float(positive)]


def _classify(texts: list[str], backend: str, model_dir: str, progress: Progress) -> dict[str, Any]:
    total = len(texts)
    progress(0, total)
    results: list[dict[str, Any]] = []
    if backend == "onnx":
        # RoBERTa reads at most 512 tokens, its two special tokens included; longer input is truncated, not rejected.
        tokenizer, session, names = _onnx(Path(model_dir) / "classify", 512)
        for start in range(0, total, CLASSIFY_BATCH_SIZE):
            batch = texts[start:start + CLASSIFY_BATCH_SIZE]
            inputs = _tensors(tokenizer.encode_batch(batch))
            outputs = session.run(None, {key: value for key, value in inputs.items() if key in names})
            rows = _output(session, outputs, "logits").tolist()
            if len(rows) != len(batch):
                raise ValueError("model returned the wrong number of results")
            results.extend(_labelled(rows))
            progress(len(results), total)
        model = MODEL_NAMES["onnx"]["classify"]
    else:
        for text in texts:
            results.extend(_labelled([_word_list_logits(text)]))
            progress(len(results), total)
        model = MODEL_NAMES["lexical"]["classify"]
    return {"model": model, "results": results}


def _output(session: Any, outputs: list[Any], name: str) -> Any:
    # Take an output by name; position is only a fallback for exports without names.
    names = [item.name for item in session.get_outputs()]
    return outputs[names.index(name)] if name in names else outputs[0]


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _card_ranges(text: str, groups: list[tuple[int, int]]) -> dict[int, list[tuple[int, int]]]:
    """Every whole-group range of 13 to 19 digits that passes Luhn, by digit count, each list in start order."""
    found: dict[int, list[tuple[int, int]]] = {}
    for first in range(len(groups)):
        digits = ""
        for last in range(first, len(groups)):
            digits += text[groups[last][0]:groups[last][1]]
            if len(digits) > 19:
                break
            if len(digits) >= 13 and _luhn(digits):
                found.setdefault(len(digits), []).append((first, last))
    return found


def _cards(text: str) -> Iterator[tuple[int, int]]:
    # Cards are written in separated groups, so only whole-group ranges are tried: a card beside
    # an expiry is still found, while a random digit run gains no Luhn-valid sub-window.
    for run in re.finditer(r"(?<!\d)\d(?:[ -]?\d){12,}(?!\d)", text):
        groups = [(run.start() + group.start(), run.start() + group.end()) for group in re.finditer(r"\d+", run.group())]
        # Ranges are found once per run and each list is walked forward once, so a long run stays linear.
        ranges = _card_ranges(text, groups)
        lengths = sorted(ranges, reverse=True)
        positions = dict.fromkeys(lengths, 0)
        cursor = 0
        while cursor < len(groups):
            # Longest range first, then leftmost, so the most conservative valid mask wins.
            found = None
            for length in lengths:
                candidates, index = ranges[length], positions[length]
                while index < len(candidates) and candidates[index][0] < cursor:
                    index += 1
                positions[length] = index
                if index < len(candidates):
                    found = candidates[index]
                    break
            if found is None:
                break
            first, last = found
            yield groups[first][0], groups[last][1]
            cursor = last + 1


def _iban(candidate: str) -> bool:
    compact = candidate.replace(" ", "")
    if not 15 <= len(compact) <= 34:
        return False
    return int("".join(str(int(char, 36)) for char in compact[4:] + compact[:4])) % 97 == 1


IBAN_PATTERN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
LOWER_IBAN_PATTERN = re.compile(r"\b[a-z]{2}\d{2}(?: ?[a-z0-9]){11,30}\b")
# The countries of the SWIFT IBAN Registry, release 99 of December 2024 (checked against its published country list on
# 2026-10-01; the experimental national formats outside it are not included). A lower-case candidate needs one, since
# lower-case prose after a code-like word
# such as "ab12" is far more common than a written-out IBAN in lower case and would otherwise pass mod 97 one time
# in 97; upper-case candidates need only the checksum, as before.
IBAN_COUNTRIES = frozenset(
    "AD AE AL AT AZ BA BE BG BH BI BR BY CH CR CY CZ DE DJ DK DO EE EG ES FI FK FO FR GB GE GI GL GR GT HN HR HU IE "
    "IL IQ IS IT JO KW KZ LB LC LI LT LU LV LY MC MD ME MK MN MR MT MU NI NL NO OM PK PL PS PT QA RO RS RU SA SC SD SE "
    "SI SK SM SO ST SV TL TN TR UA VA VG XK YE".split())


def _iban_matches(text: str) -> Iterator[re.Match[str]]:
    yield from IBAN_PATTERN.finditer(text)
    for match in LOWER_IBAN_PATTERN.finditer(text):
        if match.group()[:2].upper() in IBAN_COUNTRIES:
            yield match


def _ibans(text: str) -> Iterator[tuple[int, int]]:
    for match in _iban_matches(text):
        candidate = match.group()
        # The greedy match can swallow following upper-case tokens; drop trailing groups until it checks.
        while len(candidate.replace(" ", "")) >= 15:
            if _iban(candidate):
                yield match.start(), match.start() + len(candidate)
                break
            if " " not in candidate:
                break
            candidate = candidate[:candidate.rfind(" ")]


DATE_SHAPES = re.compile(r"\d{4}[-./]\d{2}[-./]\d{2}|\d{2}[-./]\d{2}[-./]\d{2,4}")


def _phone(candidate: str) -> bool:
    digits = sum(char.isdigit() for char in candidate)
    if not 7 <= digits <= 15 or DATE_SHAPES.fullmatch(candidate):
        return False
    # A bare digit run is only taken for a phone number from ten digits; shorter ones need a
    # leading plus or separators, or they are order numbers, amounts and identifiers.
    return digits >= 10 or candidate[0] == "+" or not candidate.isdigit()


# Runs of hex digits, colons and dots that hold a colon and do not start inside a word: an IPv6 address in any written
# form, an IPv4-mapped tail included, and also times, ratios and MAC addresses, which the standard parser then rejects.
IPV6_CANDIDATE = re.compile(r"(?<![\w:.])(?=[0-9A-Fa-f.]*:)[0-9A-Fa-f:][0-9A-Fa-f:.]*")
IPV6_ZONE = re.compile(r"%[\w.-]+")


def _is_ipv6(candidate: str) -> bool:
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return False
    return True


def _ipv6s(text: str) -> Iterator[tuple[int, int]]:
    for match in IPV6_CANDIDATE.finditer(text):
        candidate = match.group().rstrip(".")  # a sentence's full stop is not part of the address
        if candidate.endswith(":") and not _is_ipv6(candidate):
            candidate = candidate[:-1]  # nor is the colon of "address: message" in a log line
        end = match.start() + len(candidate)
        if (candidate.count(":") < 2 or not candidate.strip(":.")  # a bare "::" hides nothing
                or (end < len(text) and (text[end].isalnum() or text[end] == "_")) or not _is_ipv6(candidate)):
            continue
        zone = IPV6_ZONE.match(text, end)  # a zone identifier names the host's interface, so it goes too
        yield match.start(), zone.end() if zone else end


# Letters of any script in the local part and the domain labels, and a top-level label of letters or punycode,
# tried first so that "xn--p1ai" is not cut to "xn".
EMAIL_PATTERN = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[^\W_](?:[\w-]*[^\W_])?(?:\.[^\W_](?:[\w-]*[^\W_])?)*"
                           r"\.(?:[Xx][Nn]--[A-Za-z0-9-]+|[^\W\d_]{2,})")


def _matches(pattern: re.Pattern[str], accept: Callable[[str], bool] | None = None) -> Finder:
    def find(text: str) -> Iterator[tuple[int, int]]:
        for match in pattern.finditer(text):
            if accept is None or accept(match.group()):
                yield match.start(), match.end()
    return find


# Precedence for overlapping candidates: checksummed and exact rules before patterns. Every
# pattern is anchored on its left so scanning stays linear in the text length.
RULES: tuple[tuple[str, Finder, float], ...] = (
    ("CARD", _cards, 1.0),
    ("IBAN", _ibans, 1.0),
    ("EMAIL", _matches(EMAIL_PATTERN), 1.0),
    ("IPV4", _matches(re.compile(r"\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b")), 1.0),
    ("IPV6", _ipv6s, 1.0),
    ("PHONE", _matches(re.compile(r"(?<!\w)\+?\d[\d ().-]{5,}\d(?!\w)"), _phone), 0.8),
)


# What may sit between two pieces of one name: nothing, or a hyphen, full stop or apostrophe ("A. Okonkwo",
# "Mei-Ling", "O'Neill"). A space is not one: two names side by side stay two entities.
JOINERS = frozenset({"", "-", ".", "'", "\u2019"})


def _entities(window: Any, probabilities: list[list[float]], entities: list[str], min_score: float,
              text: str) -> list[dict[str, Any]]:
    # Each word takes its first word piece's label, the usual BERT aggregation; later pieces only extend it.
    words: list[list[Any]] = []
    for position, word_id in enumerate(window.word_ids):
        if word_id is None:
            continue
        start, end = window.offsets[position]
        if words and words[-1][4] == word_id:
            words[-1][1] = end
            continue
        row = probabilities[position]
        label_id = max(range(len(row)), key=row.__getitem__)
        words.append([start, end, NER_LABELS[label_id], float(row[label_id]), word_id])
    pieces: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for start, end, label, score, _ in words:
        prefix, _, kind = label.partition("-")
        if prefix == "B" or (prefix == "I" and (current is None or current["label"] != kind)):
            current = {"start": start, "end": end, "label": kind, "scores": [score]}
            pieces.append(current)
        elif prefix == "I":
            assert current is not None  # the branch above took an I- piece without one
            current["end"] = end
            current["scores"].append(score)
        else:
            current = None
    # The model often starts a new entity at the full stop of an initial and is less sure of what follows, so touching
    # pieces are joined before the threshold and scored by their most confident piece: the initial carries the
    # surname, and an unsure piece never hides a confident one, as an average over "Jean-Luc Moreau" did.
    joined: list[dict[str, Any]] = []
    for piece in pieces:
        score = sum(piece["scores"]) / len(piece["scores"])
        if joined and joined[-1]["label"] == piece["label"] and text[joined[-1]["end"]:piece["start"]] in JOINERS:
            joined[-1]["end"] = piece["end"]
            joined[-1]["score"] = max(joined[-1]["score"], score)
        else:
            joined.append({"start": piece["start"], "end": piece["end"], "label": piece["label"], "score": score})
    return [{"start": piece["start"], "end": piece["end"], "label": piece["label"], "source": "model:" + piece["label"],
             "score": round(piece["score"], 4), "priority": len(RULES)}
            for piece in joined if piece["label"] in entities and piece["score"] >= min_score]


# A sentence ends at . ! or ? before whitespace, or at a line break.
SENTENCE_END = re.compile(r"[.!?](?=\s)|\n")
LETTERS = re.compile(r"[^\W\d_]+")
# What follows a surname written first in capitals in records: a comma and a given name ("WIERZBICKI, Tomasz").
GIVEN_NAME_AFTER = re.compile(r",\s+([^\W\d_]+)")


def _cased_variant(text: str) -> str | None:
    return _recase(text)[0]


def _recase(text: str) -> tuple[str | None, list[tuple[int, int]]]:
    """(copy, ranges): a copy of text, offset for offset, with each sentence written all in lower case or all in
    capitals in title case, or (None, []) when no sentence is. The model was trained on cased news and finds almost no lower-case name;
    sentence case and mixed case are left alone, since title-casing "the board approved" makes "Board" an
    organisation, except for a surname in capitals before a comma and a given name, the records convention, which
    the model otherwise takes for a place or misses. A character whose case change would alter its length stays.
    The ranges are the runs of rewritten sentences, the only part a second reading needs."""
    chars, start = list(text), 0
    ranges: list[tuple[int, int]] = []
    for end in [match.end() for match in SENTENCE_END.finditer(text)] + [len(text)]:
        cased = [char for char in text[start:end] if char.isupper() or char.islower()]
        uncased = bool(cased) and not (any(char.isupper() for char in cased) and any(char.islower() for char in cased))
        for word in LETTERS.finditer(text, start, end):
            given = GIVEN_NAME_AFTER.match(text, word.end())
            surname_first = (len(word.group()) > 1 and word.group().isupper() and given is not None
                             and given.group(1)[0].isupper() and not given.group(1).isupper())
            if uncased or surname_first:
                for index in range(word.start(), word.end()):
                    changed = text[index].upper() if index == word.start() else text[index].lower()
                    if len(changed) == 1:
                        chars[index] = changed
        if chars[start:end] != list(text[start:end]):
            if ranges and ranges[-1][1] == start:
                ranges[-1] = (ranges[-1][0], end)
            else:
                ranges.append((start, end))
        start = end
    variant = "".join(chars)
    return (variant, ranges) if variant != text else (None, [])


def _probabilities(session: Any, names: set[str], window: Any) -> list[list[float]]:
    import numpy as np

    inputs = _tensors([window])
    outputs = session.run(None, {key: value for key, value in inputs.items() if key in names})
    logits = _output(session, outputs, "logits")[0]
    shifted = np.exp(logits - logits.max(axis=-1, keepdims=True))
    rows: list[list[float]] = (shifted / shifted.sum(axis=-1, keepdims=True)).tolist()
    return rows


def _ner(text: str, entities: list[str], min_score: float, model_dir: str, progress: Progress) -> list[dict[str, Any]]:
    # Overlapping 512 piece windows cover long text; offsets stay relative to the whole text. The cased model reads the
    # text, and each run of uncased sentences again from its title-cased copy, and only that run, so a second reading
    # costs a window or two and cannot relabel a sentence that needed no help. The uncased model then reads the whole
    # text as written: case means nothing to it, so it finds a lower-case name in a sentence that holds a capital,
    # which neither cased reading can, while the cased model keeps what capitals tell in news and records. Where
    # readings find the same span, _merge keeps the more confident.
    cased = _onnx(Path(model_dir) / "redact", 512, stride=64)
    uncased = _onnx(Path(model_dir) / "redact-uncased", 512, stride=64)
    variant, ranges = _recase(text)
    # _recase returns ranges only with a copy, so the filter drops nothing.
    readings = ([(cased, 0, text)] + [(cased, start, variant[start:end]) for start, end in ranges if variant is not None]
                + [(uncased, 0, text)])
    windows: list[tuple[Any, set[str], int, str, Any]] = []
    for (tokenizer, session, names), offset, reading in readings:
        encoding = tokenizer.encode(reading)
        windows.extend((session, names, offset, reading, window) for window in [encoding, *encoding.overflowing])
    progress(0, len(windows))
    candidates: list[dict[str, Any]] = []
    for index, (session, names, offset, reading, window) in enumerate(windows):
        for span in _entities(window, _probabilities(session, names, window), entities, min_score, reading):
            candidates.append({**span, "start": span["start"] + offset, "end": span["end"] + offset})
        progress(index + 1, len(windows))
    return candidates


def _merge(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Leftmost first, then longest, then the stronger source, then the more confident: of two model readings of the
    # same words, a sure "person" beats an unsure "place". A candidate overlapping the kept span extends it instead of
    # being dropped, so no part of either stays visible.
    spans: list[dict[str, Any]] = []
    for span in sorted(candidates,
                       key=lambda span: (span["start"], span["start"] - span["end"], span["priority"], -span["score"])):
        if spans and span["start"] < spans[-1]["end"]:
            spans[-1]["end"] = max(spans[-1]["end"], span["end"])
            continue
        spans.append({key: span[key] for key in ("start", "end", "label", "source", "score")})
    return spans


def _redact_text(text: str, entities: list[str], min_score: float, model_dir: str,
                 progress: Progress | None, scanned: Callable[[], None] | None = None) -> dict[str, Any]:
    """One text's masked copy and its spans. The model reads the text only when given a progress to report to."""
    candidates = []
    for priority, (label, find, score) in enumerate(RULES):
        for start, end in find(text):
            candidates.append({"start": start, "end": end, "label": label, "source": "rule:" + label.lower(),
                               "score": score, "priority": priority})
    if scanned is not None:
        scanned()
    if progress is not None:
        candidates.extend(_ner(text, entities, min_score, model_dir, progress))
    spans = _merge(candidates)
    pieces, cursor = [], 0
    for span in spans:
        pieces.append(text[cursor:span["start"]])
        pieces.append("[" + span["label"] + "]")
        cursor = span["end"]
    pieces.append(text[cursor:])
    return {"text": "".join(pieces), "spans": spans}


def _redact(payload: dict[str, Any], backend: str, model_dir: str, progress: Progress) -> dict[str, Any]:
    entities = payload.get("entities", REDACT_DEFAULTS["entities"])
    min_score = payload.get("min_score", REDACT_DEFAULTS["min_score"])
    # Nothing to ask the model when no entity is wanted, so the model is not even loaded.
    ran_model = backend == "onnx" and bool(entities)
    result: dict[str, Any] = {"model": MODEL_NAMES["onnx" if ran_model else "lexical"]["redact"]}
    if "texts" in payload:
        texts = payload["texts"]
        # A batch counts whole texts: how many windows a text takes is not known until the model reads it.
        progress(0, len(texts))
        result["results"] = []
        for index, text in enumerate(texts):
            result["results"].append(_redact_text(text, entities, min_score, model_dir,
                                                  (lambda *_: None) if ran_model else None))
            progress(index + 1, len(texts))
    else:
        # A rules-only job reports its start once the rules have read the text, so 0 of 1 means only masking is left.
        result.update(_redact_text(payload["text"], entities, min_score, model_dir, progress if ran_model else None,
                                   None if ran_model else lambda: progress(0, 1)))
        if not ran_model:
            progress(1, 1)
    # Counted as the server encodes it, where each non-ASCII character is its escape.
    if len(json.dumps(result, separators=(",", ":"))) > MAX_RESULT_BYTES:
        raise ResultTooLarge
    return result
