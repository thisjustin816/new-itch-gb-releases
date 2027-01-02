"""Read-only development comparison for reviewed local Ollama builds."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

from bs4 import BeautifulSoup
import requests

import bot
import classifier
import evaluate
import local_model
import storage

# Reviewed Linux GGUF Q4_K_M text models with Apache-2.0 license layers.
# A changed manifest (including its license/config) always needs human review.
BASE = "qwen2.5:7b-instruct-q4_K_M"
CANDIDATE = "qwen3:4b-instruct-2507-q4_K_M"
ALIAS = "qwen3:4b-instruct"
PINS = {
    BASE: "845dbda0ea48ed749caafd9e6037047aa19acfcfd82e704d7ca97d631a0b697e",
    CANDIDATE: "0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0",
}
ROOT = Path(__file__).resolve().parent
INPUTS = ("bot.py", "classifier.py", "config/prompt.md", "config/tag_trust.txt",
          "local_model.py", "model_watch.py", "evaluate.py", "requirements.txt", "storage.py")
MAX_BYTES = 5_000_000_000
INFERENCE_SECONDS = 600  # Allow the last in-flight production request to finish.


def report(message):
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            print(message, file=out)


def manifest(tag):
    if tag not in (*PINS, ALIAS):
        raise ValueError("Unreviewed model")
    family, version = tag.split(":")
    url = f"https://registry.ollama.ai/v2/library/{family}/manifests/{version}"
    with requests.get(url, timeout=(5, 15), allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise RuntimeError(f"Registry returned HTTP {response.status_code} for {tag}")
        raw = response.raw.read(65537, decode_content=True)
    if len(raw) > 65536:
        raise ValueError("Oversized manifest")
    parsed = json.loads(raw)
    layers = parsed["layers"]
    kinds = [layer["mediaType"] for layer in layers]
    allowed = {"application/vnd.ollama.image." + kind for kind in
               ("model", "system", "template", "license", "params")}
    if (parsed["schemaVersion"] != 2 or not set(kinds) <= allowed
            or kinds.count("application/vnd.ollama.image.model") != 1
            or kinds.count("application/vnd.ollama.image.license") != 1):
        raise ValueError("Unsupported model layers or missing license")
    sizes = [layer["size"] for layer in layers]
    if any(type(n) is not int or n <= 0 for n in sizes) or sum(sizes) > MAX_BYTES:
        raise ValueError("Unsupported model size")
    return hashlib.sha256(raw).hexdigest(), sum(sizes)


def catalog(family, body):
    """Names from the public catalog are hints for review, never pull inputs."""
    prefix = "/library/" + family + ":"
    tags = {a["href"][len(prefix):] for a in BeautifulSoup(body, "html.parser").select("a[href]")
            if a["href"].startswith(prefix)}
    if not tags or (family == "qwen3" and CANDIDATE.split(":")[1] not in tags):
        raise RuntimeError("Ollama catalog incomplete")
    return {family + ":" + tag for tag in tags
            if re.fullmatch(r"[4-8]b-instruct(?:-[0-9]{4,8})?-q4_K_M", tag)}


def check_catalog():
    tags = set()
    for family in ("qwen3", "qwen3.5"):
        url = f"https://ollama.com/library/{family}/tags"
        response = requests.get(url, timeout=(5, 15), allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError("Ollama catalog unavailable")
        tags.update(catalog(family, response.content))
    for tag in sorted(tags - set(PINS)):
        report(f"Unreviewed Instruct build `{tag}`. Review compatibility and license before adding.")


def discover():
    model = os.getenv("OLLAMA_MODEL") or local_model.DEFAULT_MODEL
    pin = os.getenv("OLLAMA_MODEL_DIGEST") or local_model.DEFAULT_DIGEST
    if model != BASE or not 12 <= len(pin) <= 64 or not PINS[BASE].startswith(pin):
        raise RuntimeError("Production pin differs from the reviewed baseline")
    for tag in (BASE, CANDIDATE, ALIAS):
        digest, size = manifest(tag)
        report(f"- `{tag}` → `{digest}` ({size:,} bytes)")
        if digest != PINS[CANDIDATE if tag == ALIAS else tag]:
            raise RuntimeError(f"Registry change for {tag}. Review weights, compatibility and license before pulling.")
    if PINS[BASE] == PINS[CANDIDATE]:
        raise RuntimeError("Duplicate candidate digest")
    report(f"\nOllama {local_model.VERSION}, CPU, 4 threads, 8192 context. "
           "The two Qwen 3 tags refer to one reviewed Apache-2.0 build.")


def development():
    rows = json.loads((ROOT / "evaluation/labels.json").read_text())
    rows = [r for r in rows if r["split"] == "development"]
    if (not rows or len(rows) > 400 or len({r["url"] for r in rows}) != len(rows)
            or any(type(r["expected"]) is not bool or storage.canonical(r["url"]) != r["url"] for r in rows)):
        raise ValueError("Invalid development set")
    return rows


def fingerprint(rows):
    key = hashlib.sha256(json.dumps(rows, sort_keys=True).encode())
    for name in INPUTS:
        key.update(hashlib.sha256((ROOT / name).read_bytes()).digest())
    return key.hexdigest()


def sample(rows):
    """Fetch each development snapshot once, before loading either model."""
    fixed, pending = [], []
    for i, row in enumerate(rows):
        if i:
            time.sleep(0.45)
        try:
            page = bot.page_data(row["url"])
        except bot.RateLimited:
            raise RuntimeError("itch rate-limited development reads. Comparison stopped.") from None
        except (bot.ItchHTTPError, requests.RequestException, ValueError, RuntimeError):
            continue
        decision = classifier.rule(page)
        if decision is None:
            pending.append((row, page))
        else:
            fixed.append(dict(row, prediction=decision[0]))
    report(f"\nDevelopment pages {len(fixed)+len(pending)}/{len(rows)}. "
           f"Rules decided {len(fixed)}. Paired inference needs {len(pending)} pages.")
    if len(fixed) + len(pending) < 0.8 * len(rows) or not pending:
        raise RuntimeError("Insufficient development coverage or no model cases")
    return fixed, pending


def infer(tag, pending):
    if tag not in PINS:
        raise ValueError("Unsupported model")
    results = []
    # Keep only one set of weights on disk. Reuse the checksum-pinned runtime.
    with tempfile.TemporaryDirectory() as directory:
        if shutil.disk_usage(directory).free < MAX_BYTES + 2_000_000_000:
            raise RuntimeError("Insufficient free disk for a local model")
        model = classifier.Classifier()
        model.model, model.expected = tag, PINS[tag]
        model.env["OLLAMA_MODELS"] = directory
        started = time.monotonic()
        try:
            model.ensure()
            if model.identity != tag + "@" + PINS[tag]:
                raise RuntimeError("Loaded model does not match the verified digest")
            setup = time.monotonic() - started
            deadline = time.monotonic() + INFERENCE_SECONDS
            for row, page in pending:
                if time.monotonic() >= deadline:
                    results.append(dict(row, prediction=None, seconds=0, missed="budget"))
                    continue
                start = time.monotonic()
                try:
                    verdict, _ = model.classify(page)
                except requests.ReadTimeout:
                    results.append(dict(row, prediction=None, seconds=time.monotonic()-start, missed="timeout"))
                    continue
                except Exception as exc:
                    raise RuntimeError(f"{tag} stopped after {len(results)}/{len(pending)} cases "
                                       f"({type(exc).__name__})") from None
                results.append(dict(row, prediction=verdict, seconds=time.monotonic()-start))
        finally:
            model.close()
        report(f"\n{tag} setup took {setup:.1f}s. Inference includes cold load.")
    if not any(r["prediction"] is not None for r in results):
        raise RuntimeError(f"{tag} returned no predictions within the time limit")
    return results


def compare(rows, fixed, baseline, candidate):
    if not baseline or [(r["id"], r["expected"]) for r in baseline] != [(r["id"], r["expected"]) for r in candidate]:
        raise ValueError("Incomplete pairs")
    pairs = [(a,b) for a,b in zip(baseline, candidate)
             if a["prediction"] is not None and b["prediction"] is not None]
    if not pairs:
        raise RuntimeError("No matched model predictions")
    total_pending = len(baseline)
    lines = ["", "Only matched predictions are scored. Total seconds include unmatched attempts and timeouts."]
    for tag, results in ((BASE, baseline), (CANDIDATE, candidate)):
        timeouts = sum(r.get("missed") == "timeout" for r in results)
        skipped = sum(r.get("missed") == "budget" for r in results)
        lines.append(f"- {tag}: {timeouts} timed out, {skipped} skipped for time.")
    lines += ["", "| Model | Cases | Scored | FP | FN | Precision | Recall | Total inference seconds |",
             "|---|---|---|---|---|---|---|---|"]
    for index, (tag, attempts) in enumerate(((BASE, baseline), (CANDIDATE, candidate))):
        seconds = sum(r["seconds"] for r in attempts)
        results = [pair[index] for pair in pairs]
        for name, cases, total in (("model only", results, total_pending),
                                   ("pipeline", fixed+results, len(rows))):
            s = evaluate.score(cases)
            lines.append(f"| {tag} | {name} | {len(cases)}/{total} | {s['fp']} | {s['fn']} | "
                         f"{s['precision']} | {s['recall']} | {seconds:.1f} |")
    baseline, candidate = zip(*pairs)
    old, new = evaluate.score(baseline), evaluate.score(candidate)
    introduced = sum(not a["expected"] and not a["prediction"] and b["prediction"]
                     for a, b in pairs)
    faster = sum(r["seconds"] for r in candidate) <= sum(r["seconds"] for r in baseline)
    better = (new["fp"], new["fn"]) < (old["fp"], old["fn"])
    review = (len(pairs) == total_pending and not introduced and new["fn"] <= old["fn"] and better and faster
              and len(candidate) >= 10 and {r["expected"] for r in candidate} == {True, False})
    lines += ["", f"New false positives on previously correct pages: {introduced}.",
              "Review the candidate manually before considering a holdout run." if review else
              "Keep the production pin. Incomplete model coverage or no clear improvement under the false-positive and runtime limits.",
              "Development only. No holdout, promotion, publishing or production database access."]
    return "\n".join(lines)


def main(mode):
    if mode == "discover":
        report("## Weekly model watch\n")
    discover()
    rows = development()
    key = fingerprint(rows)
    if mode == "discover":
        check_catalog()
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("key=" + key, file=output)
        return
    if mode != "compare" or key != os.environ.get("WATCH_KEY"):
        raise RuntimeError("Unexpected comparison inputs")
    memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**3
    report(f"Runner has {memory:.1f} GiB RAM and {os.cpu_count()} logical CPUs.")
    if memory < 12:
        raise RuntimeError("Need at least 12 GiB RAM")
    fixed, pending = sample(rows)
    # Maximize paired coverage on CPU without truncating any production prompts.
    pending.sort(key=lambda item: len(json.dumps(item[1]["evidence"], ensure_ascii=False)))
    report(f"Shortest evidence first. Stop starting requests after {INFERENCE_SECONDS}s per model.")
    baseline = infer(BASE, pending)
    attempted = sum(r.get("missed") != "budget" for r in baseline)
    candidate = infer(CANDIDATE, pending[:attempted])
    candidate.extend(baseline[attempted:])  # Same unattempted suffix for both models.
    result = compare(rows, fixed, baseline, candidate)
    report(result)
    Path("comparison.md").write_text(result+"\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Avoid echoing untrusted page or model output into Markdown.
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        report(f"\nComparison unavailable ({detail}). Keep the production pin.")
        sys.exit(1)
