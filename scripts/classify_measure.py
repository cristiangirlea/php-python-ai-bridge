"""Informational throughput and peak memory of the classify task on the ONNX backend. Asserts correctness, never speed.

The worker's own classify path runs in this process, not over HTTP, so that the session's thread count can be set:
the worker itself gives every child one thread. Each thread count is measured in a fresh process that holds only the
classify model, so its peak resident set size is its own. The texts are generated here; nothing is downloaded and
accuracy is not measured. The output is a Markdown block for docs/testing.md; progress goes to stderr.
"""

import datetime
import json
import os
import resource
import statistics
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from ai_bridge import tasks  # noqa: E402  (standard library only at import)
from benchmark import cpu_model, sentence  # noqa: E402

# ONNX Runtime posts telemetry from import on unless this is set; set here, it holds for this process and its children.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

BATCH = tasks.MAX_TEXTS
# Deterministic inputs: the same text on every run and every runner. A long text is far past the model's 512 tokens.
SETS = (
    (f"{BATCH} short texts of 12 words", [sentence(i, 12) for i in range(BATCH)]),
    (f"{BATCH} long texts of 6000 characters, each truncated to 512 tokens",
     [(sentence(i, 1200) * 2)[:6000] for i in range(BATCH)]),
)


def numbers(name: str, default: str, low: int, high: int) -> list[int]:
    try:
        values = [int(value) for value in os.environ.get(name, default).split(",")]
    except ValueError:
        values = []
    if not values or any(not low <= value <= high for value in values):
        raise SystemExit(f"{name} must be integers from {low} to {high}, separated by commas")
    return values


def peak_mib() -> float:
    # Linux reports the peak resident set size in KiB.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def load(model_dir: str, threads: int) -> None:
    """The worker's own loader with only the thread count changed, kept where the classify task looks its model up."""
    import onnxruntime

    create = onnxruntime.InferenceSession

    def session(path: str, options: Any, **settings: Any) -> Any:
        options.intra_op_num_threads = threads
        return create(path, options, **settings)

    directory = Path(model_dir) / "classify"
    with patch.object(onnxruntime, "InferenceSession", session):
        tasks._LOADED[(str(directory), 512, 0)] = tasks._load_onnx(directory, 512, 0)


def run_once(model_dir: str, texts: list[str]) -> tuple[float, list[dict]]:
    events: list[tuple[int, int]] = []
    started = time.monotonic()
    result = tasks.execute("classify", tasks.validate("classify", {"texts": texts}), "onnx", model_dir,
                           lambda completed, total: events.append((completed, total)))
    elapsed = time.monotonic() - started
    entries = result["results"]
    if (result["model"] != tasks.MODEL_NAMES["onnx"]["classify"] or len(entries) != len(texts)
            or any(entry["label"] not in tasks.CLASSIFY_LABELS or not 0 <= entry["score"] <= 1 for entry in entries)
            or events[:1] != [(0, len(texts))] or events[-1:] != [(len(texts), len(texts))]):
        raise SystemExit("classify did not return one label and score per text")
    return elapsed, entries


def measure(model_dir: str, threads: int, runs: int) -> dict:
    """One process's figures: the peak through the load, then per set the run times and the peak so far."""
    load(model_dir, threads)
    measured: dict = {"threads": threads, "load_peak_mib": peak_mib(), "sets": []}
    for label, texts in SETS:
        _, first = run_once(model_dir, texts)
        times = []
        for run in range(runs):
            elapsed, entries = run_once(model_dir, texts)
            if entries != first:
                raise SystemExit("classify gave a different result for the same texts")
            times.append(elapsed)
            print(f"{threads} thread(s), {label}, run {run + 1}: {elapsed:.2f} s", file=sys.stderr)
        measured["sets"].append({"label": label, "texts": len(texts), "times": times, "peak_mib": peak_mib()})
    return measured


def cgroup(name: str) -> str:
    try:
        return Path("/sys/fs/cgroup", name).read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def table(measurements: list[dict], runs: int) -> str:
    versions = ", ".join(f"{name} {metadata.version(name)}" for name in ("onnxruntime", "tokenizers", "numpy"))
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    lines = [
        f"Measured {now} UTC, commit `{os.environ.get('BENCH_COMMIT', 'unknown')}`, runner: "
        f"{os.environ.get('BENCH_RUNNER', 'unspecified')}, CPU: {cpu_model()}.",
        f"{versions}; cgroup cpu.max `{cgroup('cpu.max')}`, memory.max `{cgroup('memory.max')}`.",
        f"Model `{tasks.MODEL_NAMES['onnx']['classify']}`, {tasks.CLASSIFY_BATCH_SIZE} text per forward pass, in a "
        f"fresh process per thread count that holds this model only. N={runs} runs per row after one run of the "
        "set; the peak is the process's resident set size up to the end of that row.",
        "",
        "| Threads | Case | N | min s | p50 s | max s | texts/s at p50 | peak RSS through load MiB | peak RSS MiB |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for measured in measurements:
        for row in measured["sets"]:
            median = statistics.median(row["times"])
            lines.append(f"| {measured['threads']} | {row['label']} | {len(row['times'])} | {min(row['times']):.2f} | "
                         f"{median:.2f} | {max(row['times']):.2f} | {row['texts'] / median:.1f} | "
                         f"{measured['load_peak_mib']:.0f} | {row['peak_mib']:.0f} |")
    return "\n".join(lines)


def main() -> None:
    model_dir = os.environ.get("BRIDGE_MODEL_DIR", "/cache/models")
    runs = numbers("CLASSIFY_RUNS", "5", 1, 100)[0]
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        print(json.dumps(measure(model_dir, int(sys.argv[2]), runs)))
        return
    measurements = []
    for threads in numbers("CLASSIFY_THREADS", "1,4", 1, 64):
        child = subprocess.run([sys.executable, __file__, "--child", str(threads)], stdout=subprocess.PIPE, text=True)
        if child.returncode != 0:
            raise SystemExit(f"the run with {threads} thread(s) failed")
        measurements.append(json.loads(child.stdout))
    print(table(measurements, runs))


if __name__ == "__main__":
    main()
