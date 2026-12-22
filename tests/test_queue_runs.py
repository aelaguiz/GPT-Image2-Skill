import base64
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from openai.types import ImagesResponse

from gpt_image_cli import cli, queue_runs
from test_cli import images, png  # noqa: F401 (images is a fixture)

USAGE = {"input_tokens": 3000, "output_tokens": 1000, "input_tokens_details": {"text_tokens": 1000, "image_tokens": 2000}}
GOOD = {"created": 1, "data": [{"b64_json": base64.b64encode(png()).decode()}], "usage": USAGE}


class StandIn:
    """The parts of the OpenAI client a queue run uses. Prompts containing BAD are refused."""

    def __init__(self):
        self.uploads, self.batches_made, self.contents, self.finished = [], {}, {}, False
        self.files = SimpleNamespace(create=self.upload, with_streaming_response=SimpleNamespace(content=self.download))
        self.images = SimpleNamespace(generate=lambda **_: ImagesResponse.construct(**GOOD))
        self.batches = SimpleNamespace(create=self.create, retrieve=self.retrieve)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def with_options(self, **options):
        self.retries = options["max_retries"]
        return self

    def upload(self, file, purpose, **_):
        file_id = f"file-{len(self.uploads)}"
        self.uploads.append(purpose)
        if purpose == "batch":
            self.contents[file_id] = [json.loads(line) for line in file[1].decode().splitlines()]
        return SimpleNamespace(id=file_id)

    def create(self, input_file_id, endpoint, completion_window):
        assert self.retries == 0
        batch_id = f"batch-{len(self.batches_made)}"
        self.batches_made[batch_id] = self.contents[input_file_id]
        return SimpleNamespace(id=batch_id, status="validating")

    def retrieve(self, batch_id):
        return SimpleNamespace(id=batch_id, status="completed" if self.finished else "in_progress", request_counts=None, errors=None,
                               output_file_id=f"{batch_id}:out", error_file_id=f"{batch_id}:errors")

    def download(self, file_id):
        batch_id, kind = file_id.split(":")
        lines = []
        for request in self.batches_made[batch_id]:
            bad = "BAD" in request["body"]["prompt"]
            if bad == (kind == "errors"):
                body = {"error": {"message": "refused"}} if bad else GOOD
                lines.append(json.dumps({"custom_id": request["custom_id"],
                                         "response": {"status_code": 400 if bad else 200, "body": body}}))
        return nullcontext(SimpleNamespace(stream_to_file=lambda path: path.write_text("\n".join(lines))))


@pytest.fixture
def client(monkeypatch):
    stand_in = StandIn()
    monkeypatch.setattr(cli, "OpenAI", lambda **_: stand_in)
    monkeypatch.setattr(cli, "_load_env_chain", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    return stand_in


def test_queue_then_collect_one_good_and_one_failed(client, images, tmp_path, monkeypatch, capsys):  # noqa: F811
    run, good = tmp_path / "run", tmp_path / "good.png"
    monkeypatch.delenv("OPENAI_API_KEY")
    edit = ["-i", str(images[0]), "--moderation", "low"]
    assert cli.main(["-p", "A cap", *edit, "-f", str(good), "--queue", str(run)]) == 0
    monkeypatch.setenv("IMAGE_QUEUE", str(run))
    assert cli.main(["-p", "A BAD cap", *edit, "-f", str(tmp_path / "bad.png")]) == 0
    assert cli.main(["-p", "A cap"]) == 2  # no -f
    assert not client.uploads and not good.exists()

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    assert cli.main(["draw-queue", str(run)]) == 3
    assert cli.main(["draw-queue", str(run)]) == 3
    assert client.uploads == ["vision", "batch"] and len(client.batches_made) == 1
    assert all(r["url"] == "/v1/images/edits" and r["body"]["images"] == [{"file_id": "file-0"}]
               and r["body"]["moderation"] == "low" and "extra_body" not in r["body"]
               for r in client.batches_made["batch-0"])

    client.finished = True
    for _ in range(2):  # the rerun changes nothing
        assert cli.main(["draw-queue", str(run)]) == 1
        captured = capsys.readouterr()
        assert captured.out.splitlines()[-1] == "1 done, 1 failed, 0 waiting, $0.03"
    assert good.read_bytes() == png() and not (tmp_path / "bad.png").exists()
    assert len(client.batches_made) == 1
    [done] = (run / "done").glob("*.json")
    assert json.loads(done.read_text())["dollars"] == pytest.approx(0.0255)


def test_a_picture_that_fails_its_check_still_counts_its_cost(client, tmp_path, capsys):
    client.finished = True
    assert cli.main(["-p", "A mug", "--size", "1536x864", "-f", str(tmp_path / "mug.png"), "--queue", str(tmp_path / "run")]) == 0
    assert cli.main(["draw-queue", str(tmp_path / "run")]) == 1
    captured = capsys.readouterr()
    assert "expected 1536x864" in captured.err and captured.out.endswith("0 done, 1 failed, 0 waiting, $0.03\n")


def test_half_price_waits_then_matches_a_live_call(client, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(queue_runs.time, "sleep", lambda _: setattr(client, "finished", True))
    target = tmp_path / "mug.png"
    call = ["-p", "A mug", "-f", str(target)]
    assert cli.main(call) == 0
    live, picture = capsys.readouterr(), target.read_bytes()
    target.unlink()
    assert cli.main([*call, "--half-price"]) == 0
    waited = capsys.readouterr()
    assert waited.out == live.out and target.read_bytes() == picture
    assert waited.err == "waiting for batch-0\n" + live.err and "usage {" in live.err


def test_half_price_failure_exits_1_with_its_message(client, tmp_path, monkeypatch, capsys):
    client.finished = True
    monkeypatch.setattr(queue_runs.time, "sleep", lambda _: None)
    monkeypatch.setenv("IMAGE_HALF_PRICE", "1")
    assert cli.main(["-p", "A BAD mug", "-f", str(tmp_path / "mug.png")]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.endswith("error: refused\n")
