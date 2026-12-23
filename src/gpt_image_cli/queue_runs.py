"""Half-price image runs through OpenAI's Batch API.

`gpt-image … --queue DIR` saves a request in DIR/queue instead of sending it.
`gpt-image draw-queue DIR [--wait]` sends what is queued and collects what has
finished, moving each request to DIR/done or DIR/failed with its usage and cost.
Exit codes: 0 all done, 1 finished but some failed, 2 bad input, 3 some waiting.
`gpt-image … --half-price` sends one request as its own batch and waits for it.
IMAGE_HALF_PRICE=auto does that by itself when many requests come in a row.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from openai import APIError
from openai.types import ImagesResponse

from gpt_image_cli import cli

FINAL = ("completed", "expired", "cancelled", "failed")


def _write_whole(path: Path, data: bytes) -> None:
    """Rename into place, so nobody reads a half-written file."""
    tmp = path.with_name(uuid.uuid4().hex + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _save(path: Path, value: dict) -> None:
    _write_whole(path, json.dumps(value, indent=1).encode())


def _record(args: argparse.Namespace) -> tuple[str, dict, list[Path], Path | None]:
    """What a live call would send: its endpoint, body, input pictures and mask."""
    body = {}
    recorder = SimpleNamespace(images=SimpleNamespace(generate=body.update, edit=body.update))
    (cli.call_edit if args.image else cli.call_generate)(recorder, args)
    body.update(body.pop("extra_body", {}))
    images, mask = body.pop("image", []), body.pop("mask", None)
    url = "/v1/images/edits" if images else "/v1/images/generations"
    return url, body, [Path(h.name) for h in images], Path(mask.name) if mask else None


def _upload(client, path: Path) -> dict:
    uploaded = client.files.create(
        file=path, purpose="vision", expires_after={"anchor": "created_at", "seconds": 3 * 86400})
    return {"file_id": uploaded.id}


def _create(client, url: str, bodies: dict[str, dict]):
    """Send requests, keyed by custom_id, as one batch."""
    lines = [json.dumps({"custom_id": name, "method": "POST", "url": url, "body": body}) + "\n" for name, body in bodies.items()]
    jsonl = client.files.create(file=("batch.jsonl", "".join(lines).encode()), purpose="batch")
    # No retries: a timed-out create may have landed, and a retry would pay for the run twice.
    return client.with_options(max_retries=0).batches.create(
        input_file_id=jsonl.id, endpoint=url, completion_window="24h")


def _results(client, batch, folder: Path):
    """Yield (custom_id, response body, error) for each result, keeping the download in folder meanwhile."""
    for file_id in filter(None, (batch.output_file_id, batch.error_file_id)):
        results = folder / f"{file_id}.jsonl"
        with client.files.with_streaming_response.content(file_id) as download:
            download.stream_to_file(results)
        with results.open(encoding="utf-8") as lines:
            for line in lines:
                result = json.loads(line)
                response = result.get("response") or {}
                body, error = response.get("body") or {}, None
                if response.get("status_code") != 200:
                    detail = result.get("error") or body.get("error") or body
                    error = detail.get("message") or json.dumps(detail)
                yield result["custom_id"], body, error
        results.unlink()


def _no_result(batch) -> str:
    reasons = "; ".join(e.message or "" for e in batch.errors.data or []) if batch.errors else ""
    return f"no result, batch {batch.status} {reasons}".strip()


def in_a_burst() -> bool:
    """Count this request, and say whether 8 others came in the last 10 minutes."""
    log, now = Path.home() / ".cache" / "gpt-image" / "requests.txt", time.time()
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as lines:
            lines.write(f"{now}\n")
        last = log.read_text().splitlines()[-9:]  # this one and the 8 before it
        return len(last) == 9 and float(last[0]) > now - 600
    except (OSError, ValueError):
        return False


def half_price(client, args: argparse.Namespace, limit: float | None = None) -> ImagesResponse | None:
    """Draw one request as its own batch and return what a live call would.

    With a limit in seconds, cancel the batch then, and return None if it gave no picture.
    """
    client = client.with_options(max_retries=5)  # a short network drop must not lose a paid picture
    url, body, images, mask = _record(args)
    if images:
        body["images"] = [_upload(client, path) for path in images]
    if mask:
        body["mask"] = _upload(client, mask)
    batch = _create(client, url, {"image": body})
    print(f"waiting for {batch.id}", file=sys.stderr)
    deadline = time.monotonic() + limit if limit else float("inf")
    while batch.status not in FINAL:
        if time.monotonic() >= deadline:
            try:
                client.batches.cancel(batch.id)
            except APIError:
                pass  # it may have just finished, which the next line finds out
            batch = client.batches.retrieve(batch.id)
            if batch.status not in FINAL:
                return None
            break
        time.sleep(5)
        batch = client.batches.retrieve(batch.id)
    with tempfile.TemporaryDirectory() as folder:
        for _, response, error in _results(client, batch, Path(folder)):
            if error and limit and not response:  # the batch ended before OpenAI ran the request
                return None
            if error:
                raise ValueError(error)
            return ImagesResponse.construct(**response)
    if limit:
        return None
    raise ValueError(_no_result(batch))


def queue(args: argparse.Namespace, out: Path) -> int:
    if not args.file:
        print("error: --queue needs -f/--file, the path to write the picture to", file=sys.stderr)
        return 2
    root = args.queue.expanduser().resolve()
    (root / "queue").mkdir(parents=True, exist_ok=True)
    (root / "inputs").mkdir(exist_ok=True)

    def keep(path: Path) -> str:
        """Copy an input picture, because scripts overwrite their temporary ones."""
        data = path.read_bytes()
        kept = root / "inputs" / (hashlib.sha256(data).hexdigest() + path.suffix)
        if not kept.exists():
            _write_whole(kept, data)
        return kept.name

    url, body, images, mask = _record(args)
    _save(root / "queue" / f"{uuid.uuid4().hex}.json", {
        "url": url, "body": body, "images": [keep(path) for path in images],
        "mask": keep(mask) if mask else None, "out": str(out),
    })
    print(f"queued {out}")
    return 0


def _send(client, root: Path, batches: dict) -> None:
    sent = {stem for stems in batches.values() for stem in stems}
    groups, uploaded = {}, {}
    for path in sorted((root / "queue").glob("*.json")):
        if path.stem not in sent:
            item = json.loads(path.read_text())
            groups.setdefault((item["url"], item["body"]["model"]), {})[path.stem] = item

    def ref(name: str) -> dict:
        if name not in uploaded:
            uploaded[name] = _upload(client, root / "inputs" / name)
        return uploaded[name]

    for (url, _), items in groups.items():  # one batch takes one endpoint and one model
        for item in items.values():
            body = item["body"]
            if item["images"]:
                body["images"] = [ref(name) for name in item["images"]]
            if item["mask"]:
                body["mask"] = ref(item["mask"])
        batch = _create(client, url, {stem: item["body"] for stem, item in items.items()})
        batches[batch.id] = list(items)
        _save(root / "batches.json", batches)


def _dollars(usage: dict) -> float:
    """Batch prices per million tokens: text in $2.50, image in $4, output $15."""
    tokens = usage.get("input_tokens_details") or {}
    return (tokens.get("text_tokens", 0) * 2.5 + tokens.get("image_tokens", 0) * 4
            + usage.get("output_tokens", 0) * 15) / 1e6


def _finish(root: Path, stem: str, response: dict, error: str | None) -> None:
    """Write one request's pictures, or print its error, and move it out of the queue."""
    path = root / "queue" / f"{stem}.json"
    if not path.exists():  # already finished
        return
    item = json.loads(path.read_text())
    asked = item["body"]
    if not error:
        try:
            for written in cli.write_outputs(
                [SimpleNamespace(**d) for d in response.get("data") or []], Path(item["out"]), asked["n"],
                expected_format=asked["output_format"], transparent=asked.get("background") == "transparent",
                expected_size=asked["size"],
            ):
                print(written)
        except ValueError as exc:  # a disk error stops the run instead: the request stays queued, so a rerun saves the paid picture
            error = str(exc)
    if error:
        print(f"error: {item['out']}: {error}", file=sys.stderr)
    item["usage"] = response.get("usage")
    # A retried request keeps what its earlier attempts cost.
    item["dollars"] = item.get("dollars", 0) + _dollars(item["usage"] or {})
    _save(root / ("failed" if error else "done") / path.name, item)
    path.unlink()


def _collect(client, root: Path, batches: dict) -> None:
    for batch_id, stems in list(batches.items()):
        batch = client.batches.retrieve(batch_id)
        if batch.status not in FINAL:
            c = batch.request_counts
            print(f"{batch_id} {batch.status}" + (f": {c.completed} done, {c.failed} failed of {c.total}" if c else ""))
            continue
        for stem, response, error in _results(client, batch, root):
            _finish(root, stem, response, error)
        for stem in stems:
            _finish(root, stem, {}, _no_result(batch))
        del batches[batch_id]
        _save(root / "batches.json", batches)


def draw(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gpt-image draw-queue", description="Draw the requests saved with --queue at half price; results can take up to 24 hours.")
    parser.add_argument("dir", type=Path, help="The --queue directory.")
    parser.add_argument("--wait", action="store_true", help="Check every 60 seconds until nothing is waiting.")
    args = parser.parse_args(argv)
    root = args.dir.expanduser().resolve()
    if not (root / "queue").is_dir():
        print(f"error: nothing was queued in {root}", file=sys.stderr)
        return 2
    cli._load_env_chain()
    if not os.environ.get("OPENAI_API_KEY"):
        print("error: OPENAI_API_KEY is not set in the environment, .env, or ~/.env.", file=sys.stderr)
        return 2
    for name in ("done", "failed"):
        (root / name).mkdir(exist_ok=True)
    saved = root / "batches.json"
    with cli.OpenAI() as client:
        while True:
            batches = json.loads(saved.read_text()) if saved.exists() else {}
            _send(client, root, batches)
            _collect(client, root, batches)
            done, failed, waiting = (list((root / name).glob("*.json")) for name in ("done", "failed", "queue"))
            if failed:
                print(f"to retry the failed ones, move them from {root}/failed to {root}/queue and run this again")
            dollars = sum(json.loads(path.read_text())["dollars"] for path in done + failed)
            print(f"{len(done)} done, {len(failed)} failed, {len(waiting)} waiting, ${dollars:.2f}", flush=True)
            if not (args.wait and waiting):
                return 3 if waiting else 1 if failed else 0
            time.sleep(60)
