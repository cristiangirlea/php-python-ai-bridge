"""One MCP tool per allowlisted task that has one (classify has none). The tool list is a literal in this file: nothing is read from
the worker, and the test-only tasks cannot appear whatever BRIDGE_TEST_TASKS says."""

import functools
import json
import math
import os
import random
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, cast

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import index as index_files
from .protocol import Bridge, BridgeError

TOOL_NAMES = ("bridge_health", "bridge_rerank", "bridge_embed_similarity", "bridge_redact", "bridge_search")
# Past this many documents the agent is paying output tokens to narrow text it already holds;
# a file under the root costs it nothing to reference.
BY_VALUE_DOCUMENTS = 64
BY_REFERENCE_DOCUMENTS = 512
MAX_TEXTS = 32
MAX_TEXT_CHARACTERS = 8192
MAX_TOTAL_CHARACTERS = 200000
# The protocol client refuses an encoded request over 262144 bytes; leave room for the job envelope.
REQUEST_BYTES = 262144 - 4096
MAX_FILE_BYTES = 4 * 1024 * 1024
SNIPPET_CHARACTERS = 160
# A full worker refuses submissions until finished jobs age out of its retention; a tool waits within its own call,
# for the worker's Retry-After or else this long at first and doubling, and retries for the last time when the last
# amount of the call remains.
CAPACITY_PAUSE_S, CAPACITY_MAX_PAUSE_S, CAPACITY_LAST_S = 0.25, 5.0, 1.0
PAIRS = 10
MAX_SEARCH_TOP_K = 50
# bridge_search reranks the best max(4 x top_k, 20) chunks by dot product.
CANDIDATE_FACTOR = 4
MIN_CANDIDATES = 20

# What each backend really is: the name the worker reports, then what it does, in plain words. The names
# must equal ai_bridge.tasks.MODEL_NAMES, which this package cannot import; tests/mcp/test_models.py checks.
RERANK_NAMES = {
    "tinybert": "cross-encoder/ms-marco-TinyBERT-L2-v2",
    "minilm-l6": "Xenova/ms-marco-MiniLM-L-6-v2",
    "bge-base": "Xenova/bge-reranker-base",
}
RERANK_CHOICE = os.environ.get("BRIDGE_RERANK_MODEL", "tinybert")
if RERANK_CHOICE not in RERANK_NAMES:
    raise SystemExit("BRIDGE_RERANK_MODEL must be tinybert, minilm-l6 or bge-base")
BACKENDS = {
    "lexical": {
        "rerank": ("lexical-demo-not-a-model", "deterministic word overlap between the query and each document. "
                   "This is NOT a model and knows nothing about meaning; it exists to exercise the pipeline."),
        "embed": ("hashing-bow-not-a-model", "a signed hash of word tokens, NOT a model; similarity reflects "
                  "shared words only."),
        "redact": ("rules-only-not-a-model", "checksum and pattern rules only (card numbers, IBANs, emails, IPv4 "
                   "and IPv6 addresses, phone numbers). No model runs, so names, organisations and places are not found."),
        # No tool offers classify: the entries keep this table equal to the worker's, and bridge_health lists them.
        "classify": ("word-list-demo-not-a-model", "two short word lists counted per text, NOT a model."),
    },
    "onnx": {
        "rerank": (RERANK_NAMES[RERANK_CHOICE],
                   "through ONNX Runtime on one CPU thread. The worker selects cross-encoder/ms-marco-TinyBERT-L2-v2, "
                   "Xenova/ms-marco-MiniLM-L-6-v2 (int8), or Xenova/bge-reranker-base (int8) with BRIDGE_RERANK_MODEL; "
                   "the result's model field identifies the running model. Choose by domain using docs/testing.md."),
        "embed": ("sentence-transformers/all-MiniLM-L6-v2", "through ONNX Runtime on CPU; English, truncated at "
                  "256 word pieces; unit-length mean-pooled vectors."),
        # The recall figures come from scripts/ner_measure.py's table in docs/testing.md; re-measure and update both.
        "redact": ("Xenova/bert-base-NER:int8+Xenova/bert-base-NER-uncased:int8", "checksum and pattern rules plus "
                   "dslim/bert-base-NER and dslim/bert-base-NER-uncased (the int8 ONNX conversions published as "
                   "Xenova/bert-base-NER and Xenova/bert-base-NER-uncased) for PER, ORG and LOC, both trained on "
                   "English news. The cased model reads the text, and again in title case where a sentence is all "
                   "lower case or all capitals; the uncased model reads it once more ignoring case, which finds most "
                   "lower-case names the cased model misses. On an invented sample they masked every entity in "
                   "news-style sentences and terse records and four in five in informal messages (docs/testing.md)."),
        "classify": ("Xenova/twitter-roberta-base-sentiment-latest:int8", "cardiffnlp/twitter-roberta-base-sentiment-latest "
                     "(the int8 ONNX conversion published as Xenova/twitter-roberta-base-sentiment-latest) through ONNX "
                     "Runtime on one CPU thread; English, truncated at 512 tokens; positive, neutral or negative."),
    },
}

# Worker time from submission to a terminal state: the p50 of five warm jobs on one CPU, measured 2026-10-15 on a
# local Ryzen 9 9950X (docs/testing.md's "Measured latency" table): the lexical rows, and on onnx the 32- and
# 512-document rerank rows, the embed row and the redact row. The worker keeps its child processes, so only a
# child's first job of a kind loads that kind's model; that first-job cost is quoted beside each warm figure. The
# same figures appear in docs/mcp.md's tool table; a re-measurement updates all three places.
_WARM = ("median of five warm jobs on one CPU; a worker's first job of a kind also loads its model, and costs what "
         "is quoted for it; docs/testing.md")
TIMING = {
    "lexical": {task: "about 0.05 s of worker time (median of five warm jobs on one CPU, the polling floor; "
                      "docs/testing.md)" for task in ("rerank", "embed", "redact")},
    "onnx": {
        "rerank": f"0.05 s of worker time for 32 documents and 0.2 s for 512 with TinyBERT only, "
                  f"0.8 s for its first job ({_WARM}); other selections have separate measurements in docs/testing.md",
        "embed": f"0.2 s of worker time for 32 texts, 0.8 s for the first job ({_WARM})",
        "redact": f"0.7 s of worker time for 2000 characters with all three entity kinds, 2.3 s for the first job, "
                  f"which loads both models ({_WARM})",
    },
}

INSTRUCTIONS = """Tools for a private PHP-Python AI bridge worker. Every call submits a job over the bridge's HTTP
protocol, polls it to completion and returns the finished result; the worker runs each job on one of its warm
child processes, which keeps its loaded models and no reference to the job once it is done.

Economics: a tool's input is your output. Do not paste hundreds of documents into bridge_rerank; put them in a
file under the configured root and pass documents_path. bridge_embed_similarity never returns raw vectors.
bridge_redact protects whatever you forward next, not this conversation: the text is already here.
bridge_search searches an index the operator built from files under the root with
`python -m bridge_mcp.index build` and returns chunk offsets and snippets, never vectors.

The worker for this server is {backend!r}. Backends: rerank = {rerank} embed = {embed} redact = {redact}"""

# Said once and used wherever it applies, so the path parameters and the rerank index cannot drift apart.
ROOT_PATH = ("relative to the server's root directory, as it appears inside that directory; any path, relative or "
             "absolute, must stay inside that root after following symlinks")
LINE_FILE = "a JSON array of strings, or one document per non-blank line"
POSITION = "zero-based position: in documents, in the JSON array, or among the file's non-blank lines"


class Health(TypedDict):
    backend: str
    protocol: int
    models: dict[str, str]


class RerankHit(TypedDict):
    index: Annotated[int, Field(description=f"The document's {POSITION}.")]
    score: float
    snippet: str


class Rerank(TypedDict):
    model: str
    considered: int
    results: list[RerankHit]


class SearchHit(TypedDict):
    source: Annotated[str, Field(description="The chunk's file as a path relative to the server's root; as recorded "
                                             "in the index if it lies outside the root.")]
    chunk: Annotated[int, Field(description="The chunk's zero-based number in the index.")]
    start: Annotated[int, Field(description="The code-point offset in source where the chunk starts.")]
    end: Annotated[int, Field(description="The code-point offset in source where the chunk ends, exclusive.")]
    similarity: float
    rerank_score: float | None
    snippet: str


class Search(TypedDict):
    embed_model: str
    rerank_model: str | None
    chunks: int
    considered: int
    results: list[SearchHit]


class _SearchCandidate(TypedDict):
    chunk: int
    similarity: float
    text: str
    start: int
    end: int
    source: str


class Pair(TypedDict):
    a: Annotated[int, Field(description="The zero-based position of one text in texts.")]
    b: Annotated[int, Field(description="The zero-based position of the other text in texts, after a.")]
    similarity: float


class Similarity(TypedDict):
    model: str
    matrix: Annotated[list[list[float]], Field(description="Cosine similarities with rows and columns in the order "
                                                           "of texts: matrix[i][j] compares text i with text j.")]
    pairs: list[Pair]


class Span(TypedDict):
    start: Annotated[int, Field(description="The code-point offset in the input text where the span starts.")]
    end: Annotated[int, Field(description="The code-point offset in the input text where the span ends, exclusive.")]
    label: str
    source: str
    score: float


class Redaction(TypedDict):
    model: str
    text: str
    spans: list[Span]


def _explain(error: BridgeError) -> str:
    hints = {
        "wait_timeout": "The job did not finish within the tool's deadline and was cancelled; try fewer documents.",
        "invalid_request": "The worker rejected the request as out of contract (HTTP 400).",
        "unauthorized": "The worker did not accept BRIDGE_TOKEN (HTTP 401).",
        "transport_error": "Could not reach the worker at BRIDGE_URL; is it running on the same network?",
        "deadline_exceeded": "The worker's own deadline expired before the job finished.",
    }
    if error.status == 401:
        return hints["unauthorized"]
    if error.status is not None and error.status >= 500:
        return f"The worker, or a proxy in front of it, returned HTTP {error.status}; retry shortly."
    return hints.get(error.code, f"The worker reported {error.code}; internal details are not exposed.")


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(cast(float, value))


def _name(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _rankings(result: dict[str, Any], count: int, top_k: int) -> list[dict[str, Any]]:
    # The same rules as RerankResult in the PHP client: exact count, unique indexes, stable descending order.
    rankings = result.get("rankings")
    if not _name(result.get("model")) or not isinstance(rankings, list) or len(rankings) != min(top_k, count):
        raise ToolError("The worker returned an invalid ranking.")
    seen: set[int] = set()
    previous: tuple[int, float] | None = None
    for item in rankings:
        if (not isinstance(item, dict) or type(item.get("index")) is not int or not 0 <= item["index"] < count
                or item["index"] in seen or not _number(item.get("score"))
                or (previous is not None and (item["score"] > previous[1]
                                              or (item["score"] == previous[1] and item["index"] < previous[0])))):
            raise ToolError("The worker returned an invalid ranking.")
        seen.add(item["index"])
        previous = (item["index"], item["score"])
    return cast(list[dict[str, Any]], rankings)


def _vectors(result: dict[str, Any], count: int) -> list[list[float]]:
    # The same rules as EmbedResult: one vector of the declared dimension per text, finite, unit length.
    vectors, dimensions = result.get("vectors"), result.get("dimensions")
    if (not _name(result.get("model")) or type(dimensions) is not int or dimensions < 1
            or not isinstance(vectors, list) or len(vectors) != count):
        raise ToolError("The worker returned invalid embeddings.")
    for vector in vectors:
        if (not isinstance(vector, list) or len(vector) != dimensions or not all(_number(value) for value in vector)
                or abs(math.sqrt(sum(value * value for value in vector)) - 1.0) > 1e-3):
            raise ToolError("The worker returned invalid embeddings.")
    return cast(list[list[float]], vectors)


def _spans(result: dict[str, Any], text: str) -> list[Span]:
    # The same rules as RedactResult: spans sorted, disjoint and inside the original text, and the text is the
    # original with each span replaced by [LABEL], so nothing a span covers comes back.
    spans = result.get("spans")
    if (not _name(result.get("model")) or not isinstance(result.get("text"), str) or not result["text"]
            or not isinstance(spans, list)):
        raise ToolError("The worker returned an invalid redaction.")
    cursor = 0
    pieces = []
    for span in spans:
        if (not isinstance(span, dict) or type(span.get("start")) is not int or type(span.get("end")) is not int
                or span["start"] < cursor or span["start"] >= span["end"] or span["end"] > len(text)
                or not isinstance(span.get("label"), str) or not span["label"]
                or not isinstance(span.get("source"), str) or not span["source"]
                or not _number(span.get("score")) or not 0 <= span["score"] <= 1):
            raise ToolError("The worker returned an invalid redaction.")
        pieces += [text[cursor:span["start"]], "[" + span["label"] + "]"]
        cursor = span["end"]
    if result["text"] != "".join(pieces) + text[cursor:]:
        raise ToolError("The worker returned an invalid redaction.")
    return cast(list[Span], spans)


def _check_texts(texts: list[str], singular: str, limit: int, extra: int = 0) -> None:
    if not 1 <= len(texts) <= limit:
        raise ToolError(f"Give between 1 and {limit} {singular}s.")
    total = extra
    for index, text in enumerate(texts):
        if not isinstance(text, str) or not text.strip():
            raise ToolError(f"{singular} {index} is empty.")
        if len(text) > MAX_TEXT_CHARACTERS:
            raise ToolError(f"{singular} {index} has {len(text)} characters; the limit is {MAX_TEXT_CHARACTERS}.")
        total += len(text)
    if total > MAX_TOTAL_CHARACTERS:
        raise ToolError(f"The {singular}s total {total} characters; the limit is {MAX_TOTAL_CHARACTERS}.")


def _confine(root: Path | None, path_text: str, argument: str) -> Path:
    """Resolve a path the agent gave, following symlinks, and refuse it unless it lies inside the root."""
    if root is None:
        raise ToolError(f"{argument} needs a configured root: start the server with BRIDGE_MCP_ROOT set to the "
                        "directory whose files may be read.")
    candidate = Path(path_text)
    try:
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
    except (OSError, ValueError) as error:
        raise ToolError(f"Cannot resolve {path_text!r}: {type(error).__name__}.") from None
    if not resolved.is_relative_to(root):
        raise ToolError(f"{argument} must stay inside the configured root ({root}).")
    return resolved


def _documents_from(root: Path | None, path_text: str) -> list[str]:
    resolved = _confine(root, path_text, "documents_path")
    try:
        if not resolved.is_file():
            raise ToolError(f"No file at {path_text!r} under the configured root.")
        if resolved.stat().st_size > MAX_FILE_BYTES:
            raise ToolError(f"{path_text!r} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB.")
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ToolError(f"{path_text!r} is not UTF-8 text.") from None
    except OSError as error:
        raise ToolError(f"Cannot read {path_text!r}: {type(error).__name__}.") from None
    if text.lstrip().startswith("["):
        try:
            documents = json.loads(text)
        except ValueError:
            raise ToolError(f"{path_text!r} starts with '[' but is not a JSON array.") from None
        if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents):
            raise ToolError(f"{path_text!r} must be a JSON array of strings.")
    else:
        documents = [line.strip() for line in text.splitlines() if line.strip()]
    if not documents:
        raise ToolError(f"{path_text!r} contains no documents.")
    if len(documents) > BY_REFERENCE_DOCUMENTS:
        raise ToolError(f"{path_text!r} holds {len(documents)} documents; the worker takes at most "
                        f"{BY_REFERENCE_DOCUMENTS}. Split the file.")
    return documents


def _index_from(root: Path | None, path_text: str, cache: index_files.IndexCache) -> index_files.LoadedIndex:
    resolved = _confine(root, path_text, "index_path")
    sidecar = resolved
    try:
        if resolved.is_dir():
            # The sidecar inside a named directory can itself be a symlink, so it is confined again.
            sidecar = _confine(root, str(resolved / index_files.SIDECAR), "index_path")
        if not sidecar.is_file():
            raise ToolError(f"No index at {path_text!r} under the configured root; the operator builds one with "
                            "python -m bridge_mcp.index build.")
        return cache.get(sidecar, within=root)
    except index_files.InvalidIndex as error:
        # Suppressed exception contexts must not retain failed loads across index steps.
        traceback.clear_frames(error.__traceback__)
        raise ToolError(f"{path_text!r} is not a usable index: {error}.") from None
    except OSError as error:
        traceback.clear_frames(error.__traceback__)
        raise ToolError(f"Cannot read the index at {path_text!r}: {type(error).__name__}.") from None


def _encoded(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _source(loaded: index_files.LoadedIndex, root: Path, number: int) -> str:
    """A chunk's source file relative to the root, which is how the agent names files; else as recorded."""
    recorded = loaded.sources[number]
    try:
        return (loaded.directory / recorded).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return recorded


def _snippet(text: str, query: str | None = None) -> str:
    """At most SNIPPET_CHARACTERS of text with whitespace collapsed: the start, or with a query, a window around
    the first query word the text contains, so a long search chunk shows why it matched."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= SNIPPET_CHARACTERS:
        return collapsed
    start = 0
    if query:
        # Whole words of three letters or more, the longest first: a short word such as "is" inside "this"
        # would otherwise pull the window back to the start. Matched in the collapsed text itself, since
        # casefolding first could change lengths and shift offsets.
        for word in sorted({word for word in re.findall(r"\w+", query) if len(word) >= 3}, key=lambda w: (-len(w), w)):
            match = re.search(rf"\b{re.escape(word)}\b", collapsed, re.IGNORECASE)
            if match:
                start = max(0, min(match.start() - SNIPPET_CHARACTERS // 3, len(collapsed) - SNIPPET_CHARACTERS + 1))
                break
    prefix = "…" if start else ""
    window = SNIPPET_CHARACTERS - len(prefix)
    if start + window >= len(collapsed):
        return prefix + collapsed[start:]
    return prefix + collapsed[start:start + window - 1] + "…"


def build_server(bridge: Bridge, backend: str, root: Path | None, timeout_ms: int) -> MCPServer:
    if backend not in BACKENDS:
        raise ValueError(f"unknown worker backend {backend!r}")
    if type(timeout_ms) is not int or not 100 <= timeout_ms <= 300000:
        raise ValueError("timeout must be between 100 and 300000 milliseconds")
    if root is not None:
        root = root.resolve()
        if not root.is_dir():
            raise ValueError(f"BRIDGE_MCP_ROOT is not a directory: {root}")
    described = {task: f"{name}: {explanation}" for task, (name, explanation) in BACKENDS[backend].items()}
    names = {task: name for task, (name, _) in BACKENDS[backend].items()}
    seconds = timeout_ms / 1000
    timing = TIMING[backend]
    cache = index_files.IndexCache()
    # Serialize index-reading steps so scoring cannot pin an evicted index during another load.
    index_step = threading.Lock()
    mcp = MCPServer("bridge_mcp", title="PHP-Python AI bridge", version="0.1",
                    instructions=INSTRUCTIONS.format(backend=backend, **described))

    async def run(task: str, payload: dict[str, Any], ctx: Context, deadline: float | None = None) -> dict[str, Any]:
        """Run one job within the call's time budget; a tool that runs several jobs passes one deadline to all."""
        def on_progress(completed: int, total: int) -> None:
            # The SDK sends nothing when the host gave no progress token, so this is unconditional.
            anyio.from_thread.run(ctx.report_progress, completed, total, f"{task} {completed}/{total}")

        # A burst of calls can fill the worker; waiting inside the call's own deadline turns that into a delay rather
        # than an error the agent gives up on. Any other refusal comes back at once.
        deadline = time.monotonic() + seconds if deadline is None else deadline
        started, pause = deadline - seconds, CAPACITY_PAUSE_S
        while True:
            remaining = deadline - time.monotonic()
            try:
                return await anyio.to_thread.run_sync(
                    functools.partial(bridge.run, task, payload, remaining, on_progress, 0.1))
            except BridgeError as error:
                if error.code != "capacity_exceeded":
                    raise ToolError(_explain(error)) from None
                retry_after = error.retry_after
            # The last retry comes when the final CAPACITY_LAST_S of the call is left for the job itself. The jitter
            # keeps calls refused together from retrying together; a Retry-After of 0 still pauses, never spins.
            if retry_after is None:
                wanted = pause * random.uniform(0.5, 1.0)
                pause = min(pause * 2, CAPACITY_MAX_PAUSE_S)
            else:
                wanted = max(retry_after, CAPACITY_PAUSE_S)
            wait = min(wanted, deadline - time.monotonic() - CAPACITY_LAST_S)
            if wait <= 0:
                raise ToolError(f"The worker stayed at capacity (HTTP 429) for the whole call; the tool waited "
                                f"{time.monotonic() - started:.1f} s of its {seconds:g} s. "
                                "The worker's active or retained-result limit was full; try again shortly.")
            # Nothing is sent to the host meanwhile: MCP logging is deprecated as of the 2026-07-28 specification,
            # and progress must only increase while each job's own starts at zero.
            await anyio.sleep(wait)

    @mcp.tool(
        name="bridge_health", title="Bridge worker health",
        description="Report whether the bridge worker answers and which backend it runs, so you know whether the "
                    "other tools are backed by real models or by the deterministic demos. Instant.",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def bridge_health() -> Health:
        try:
            health = await anyio.to_thread.run_sync(bridge.health)
        except BridgeError as error:
            raise ToolError(_explain(error)) from None
        return {"backend": health["backend"], "protocol": health["protocol"], "models": dict(names)}

    @mcp.tool(
        name="bridge_rerank", title="Rerank candidate documents",
        description=f"Rank candidate documents against a query and return only the best top_k with a short snippet "
                    f"of each. Give the documents by value only when there are a few ({BY_VALUE_DOCUMENTS} at most); "
                    f"for a real candidate set write them to a file under the configured root and pass "
                    f"documents_path (up to {BY_REFERENCE_DOCUMENTS} documents). Each result's index is the "
                    f"document's {POSITION}. If you have already read the documents, rank them yourself: this tool "
                    f"earns its place on text you have not read. Takes {timing['rerank']}. "
                    f"Backend: {described['rerank']}",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def bridge_rerank(
        query: Annotated[str, Field(description="What the documents are ranked against.", min_length=1,
                                    max_length=MAX_TEXT_CHARACTERS)],
        ctx: Context,
        documents: Annotated[list[str] | None, Field(
            description=f"Documents by value, at most {BY_VALUE_DOCUMENTS}; prefer documents_path.",
            max_length=BY_VALUE_DOCUMENTS)] = None,
        documents_path: Annotated[str | None, Field(
            description=f"A file path {ROOT_PATH}. The file is {LINE_FILE}.")] = None,
        top_k: Annotated[int, Field(description="How many of the best documents to return.", ge=1,
                                    le=BY_REFERENCE_DOCUMENTS)] = 10,
    ) -> Rerank:
        if not query.strip():
            raise ToolError("query is empty.")
        if (documents is None) == (documents_path is None):
            raise ToolError("Give exactly one of documents or documents_path.")
        if documents is None:
            assert documents_path is not None  # exactly one of the two, as checked above
            chosen = _documents_from(root, documents_path)
        else:
            chosen = documents
        _check_texts(chosen, "document", BY_VALUE_DOCUMENTS if documents is not None else BY_REFERENCE_DOCUMENTS,
                     extra=len(query))
        result = await run("rerank", {"query": query, "documents": chosen, "top_k": min(top_k, len(chosen))}, ctx)
        rankings = _rankings(result, len(chosen), top_k)
        return {"model": result["model"], "considered": len(chosen),
                "results": [{"index": item["index"], "score": item["score"], "snippet": _snippet(chosen[item["index"]])}
                            for item in rankings]}

    @mcp.tool(
        name="bridge_embed_similarity", title="Semantic similarity between texts",
        description=f"Embed 2 to {MAX_TEXTS} texts and return their cosine similarity matrix and the most similar "
                    f"pairs, for grouping or deduplicating short texts; a pair names each text by its zero-based "
                    f"position in texts. Vectors themselves are never returned: build "
                    f"an index with the HTTP protocol from a script instead. Takes {timing['embed']}. "
                    f"Backend: {described['embed']}",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def bridge_embed_similarity(
        texts: Annotated[list[str], Field(description="The texts to compare.", min_length=2, max_length=MAX_TEXTS)],
        ctx: Context,
    ) -> Similarity:
        _check_texts(texts, "text", MAX_TEXTS)
        result = await run("embed", {"texts": texts}, ctx)
        vectors = _vectors(result, len(texts))
        matrix = [[round(sum(x * y for x, y in zip(a, b)), 4) for b in vectors] for a in vectors]
        pairs = sorted((Pair(a=a, b=b, similarity=matrix[a][b])
                        for a in range(len(texts)) for b in range(a + 1, len(texts))),
                       key=lambda pair: (-pair["similarity"], pair["a"], pair["b"]))[:PAIRS]
        return {"model": result["model"], "matrix": matrix, "pairs": pairs}

    @mcp.tool(
        name="bridge_redact", title="Mask personal data in a text",
        description=f"Replace personal data in one text with [LABEL] placeholders and list every span found with "
                    f"the rule or model that found it. This protects whatever you send the text to next; the text "
                    f"itself is already in this conversation. Assistive, not a compliance control. Takes {timing['redact']}. "
                    f"Backend: {described['redact']}",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def bridge_redact(
        text: Annotated[str, Field(description="The text to mask.", min_length=1, max_length=MAX_TEXT_CHARACTERS)],
        ctx: Context,
        entities: Annotated[list[Literal["PER", "ORG", "LOC"]], Field(
            description="Entity kinds the model pass masks; rules always run.", max_length=3)] = ("PER",),  # type: ignore[assignment]  # a tuple, since a list default would be shared by every call
        min_score: Annotated[float, Field(description="Minimum model confidence to mask.", ge=0, le=1)] = 0.85,
    ) -> Redaction:
        if not text.strip():
            raise ToolError("text is empty.")
        if len(set(entities)) != len(entities):
            raise ToolError("entities must be distinct.")
        result = await run("redact", {"text": text, "entities": list(entities), "min_score": min_score}, ctx)
        spans = _spans(result, text)
        return {"model": result["model"], "text": result["text"], "spans": spans}

    @mcp.tool(
        name="bridge_search", title="Search an index of local files",
        description=f"Search an index built from files under the configured root and return the best top_k chunks "
                    f"with their source file, code-point offsets and a snippet, never vectors. The operator builds "
                    f"the index first with `python -m bridge_mcp.index build` (the mcp-index compose service); pass "
                    f"its directory as index_path. The query is embedded with one embed job and the index is scored "
                    f"by cosine similarity; unless rerank is false, the best max({CANDIDATE_FACTOR} x top_k, "
                    f"{MIN_CANDIDATES}) chunks are then reranked by the worker, so you pay for none of their text. "
                    f"Read the source between the offsets for the full chunk. An index built with another embedding "
                    f"model is refused. Takes {timing['embed']}, plus with rerank {timing['rerank']}. "
                    f"Backends: embed = {described['embed']} rerank = {described['rerank']}",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def bridge_search(
        query: Annotated[str, Field(description="What to look for.", min_length=1, max_length=MAX_TEXT_CHARACTERS)],
        index_path: Annotated[str, Field(description=f"An index directory, or its index.json, as a path {ROOT_PATH}.")],
        ctx: Context,
        top_k: Annotated[int, Field(description="How many chunks to return.", ge=1, le=MAX_SEARCH_TOP_K)] = 5,
        rerank: Annotated[bool, Field(description="Rerank the candidates with the worker's rerank task.")] = True,
    ) -> Search:
        # Loading, embedding and reranking all consume the same call budget.
        deadline = time.monotonic() + seconds
        _check_texts([query], "query", 1)

        def enter_index_step() -> None:
            if not index_step.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise ToolError(f"loading the index used the whole {seconds:g} s budget")

        def facts() -> tuple[str, int, int]:
            enter_index_step()
            loaded = None
            try:
                loaded = _index_from(root, index_path, cache)
                if time.monotonic() >= deadline:
                    raise ToolError(f"loading the index used the whole {seconds:g} s budget")
                return loaded.model, loaded.dimensions, loaded.count
            finally:
                del loaded
                index_step.release()

        model, dimensions, count = await anyio.to_thread.run_sync(facts)
        assert root is not None  # _index_from refuses every path without one
        # Vectors from different models are not comparable, so the gate comes before any job is spent.
        if model != names["embed"]:
            raise ToolError(f"The index at {index_path!r} was built with {model!r}; this worker embeds with "
                            f"{names['embed']!r} (bridge_health reports it). Rebuild the index against this worker.")
        result = await run("embed", {"texts": [query]}, ctx, deadline)
        query_vector = _vectors(result, 1)[0]
        if (result["model"], result["dimensions"]) != (model, dimensions):
            raise ToolError(f"The worker embedded the query with {result['model']!r}, but the index was built with "
                            f"{model!r}. The worker changed since start-up; check bridge_health.")

        def select() -> tuple[str, int, list[_SearchCandidate]]:
            enter_index_step()
            loaded = None
            try:
                loaded = _index_from(root, index_path, cache)
                if time.monotonic() >= deadline:
                    raise ToolError(f"loading the index used the whole {seconds:g} s budget")
                if (result["model"], result["dimensions"]) != (loaded.model, loaded.dimensions):
                    raise ToolError(f"The worker embedded the query with {result['model']!r}, but the index was built with "
                                    f"{loaded.model!r}. The worker changed since start-up; check bridge_health.")
                wanted = min(loaded.count, max(CANDIDATE_FACTOR * top_k, MIN_CANDIDATES))
                candidates: list[_SearchCandidate] = []
                for number, similarity in index_files.search(loaded, query_vector, wanted):
                    chunk = loaded.chunks[number]
                    candidates.append({"chunk": number, "similarity": similarity, "text": chunk["text"],
                                       "start": chunk["start"], "end": chunk["end"],
                                       "source": _source(loaded, root, chunk["source"])})
                return loaded.model, loaded.count, candidates
            except Exception as error:
                # Failed scoring frames must release their index before another step starts.
                traceback.clear_frames(error.__traceback__)
                raise
            finally:
                del loaded
                index_step.release()

        model, count, candidates = await anyio.to_thread.run_sync(select)
        rerank_model = None
        ordered: list[tuple[_SearchCandidate, float | None]] = [(candidate, None) for candidate in candidates]
        if rerank:
            # Keep the query and the candidates inside the worker's character budget and the request's byte
            # limit; multi-byte text reaches the bytes first.
            characters, encoded, kept = MAX_TOTAL_CHARACTERS - len(query), REQUEST_BYTES - _encoded(query), []
            for candidate in candidates:
                text = candidate["text"]
                characters -= len(text)
                encoded -= _encoded(text) + 1
                if characters < 0 or encoded < 0:
                    break
                kept.append(candidate)
            candidates = kept
            texts = [candidate["text"] for candidate in candidates]
            wanted_k = min(top_k, len(candidates))
            reranked = await run("rerank", {"query": query, "documents": texts, "top_k": wanted_k}, ctx, deadline)
            rankings = _rankings(reranked, len(texts), wanted_k)
            rerank_model = reranked["model"]
            ordered = [(candidates[item["index"]], item["score"]) for item in rankings]
        results: list[SearchHit] = []
        for candidate, score in ordered[:top_k]:
            results.append({"source": candidate["source"], "chunk": candidate["chunk"],
                            "start": candidate["start"], "end": candidate["end"],
                            "similarity": round(candidate["similarity"], 4),
                            "rerank_score": score, "snippet": _snippet(candidate["text"], query)})
        return {"embed_model": model, "rerank_model": rerank_model, "chunks": count,
                "considered": len(candidates), "results": results}

    return mcp
