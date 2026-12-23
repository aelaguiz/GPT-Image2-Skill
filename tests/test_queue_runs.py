import base64
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace

import httpx2
import pytest
from openai import ConflictError, RateLimitError
from openai.types import ImagesResponse

from gpt_image_cli import cli, queue_runs
from test_cli import images, png  # noqa: F401 (images is a fixture)

USAGE = {"input_tokens": 3000, "output_tokens": 1000, "input_tokens_details": {"text_tokens": 1000, "image_tokens": 2000}}
GOOD = {"created": 1, "data": [{"b64_json": base64.b64encode(png()).decode()}], "usage": USAGE}
LOAD_ENV_CHAIN = cli._load_env_chain  # the client fixture replaces it


class StandIn:
    """The parts of the OpenAI client a queue run uses. Prompts containing BAD are refused."""

    def __init__(self):
        self.uploads, self.batches_made, self.contents, self.finished = [], {}, {}, False
        self.files = SimpleNamespace(create=self.upload, with_streaming_response=SimpleNamespace(content=self.download))
        self.live, self.cancelled, self.ends_as, self.finishes_on_cancel = 0, [], "completed", False
        self.images = SimpleNamespace(generate=self.generate)
        self.batches = SimpleNamespace(create=self.create, retrieve=self.retrieve, cancel=self.cancel)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def with_options(self, **options):
        self.retries = options["max_retries"]
        return self

    def generate(self, **_):
        self.live += 1
        return ImagesResponse.construct(**GOOD)

    def cancel(self, batch_id):
        self.cancelled.append(batch_id)
        if self.finishes_on_cancel:
            self.finished = True
            raise ConflictError("already completed", body=None, response=httpx2.Response(409, request=httpx2.Request("POST", "https://offline.test")))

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
        return SimpleNamespace(id=batch_id, status=self.ends_as if self.finished else "in_progress", request_counts=None, errors=None,
                               output_file_id=f"{batch_id}:out", error_file_id=f"{batch_id}:errors")

    def download(self, file_id):
        batch_id, kind = file_id.split(":")
        lines = []
        for request in self.batches_made[batch_id]:
            if self.ends_as == "expired":  # OpenAI lists a request it never ran with an error and no response
                if kind == "errors":
                    lines.append(json.dumps({"custom_id": request["custom_id"], "response": None,
                                             "error": {"code": "batch_expired", "message": "expired"}}))
                continue
            bad = "BAD" in request["body"]["prompt"]
            if bad == (kind == "errors"):
                body = {"error": {"message": "refused"}} if bad else GOOD
                lines.append(json.dumps({"custom_id": request["custom_id"],
                                         "response": {"status_code": 400 if bad else 200, "body": body}}))
        return nullcontext(SimpleNamespace(stream_to_file=lambda path: path.write_text("\n".join(lines))))


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("IMAGE_HALF_PRICE", "")
    monkeypatch.setenv("IMAGE_AZURE", "")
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


@pytest.fixture
def clock(monkeypatch):
    """A clock that only sleeping moves."""
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(queue_runs.time, "time", lambda: clock.now)
    monkeypatch.setattr(queue_runs.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(queue_runs.time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds))
    return clock


@pytest.fixture
def burst(client, clock, tmp_path, monkeypatch):
    """Auto mode, with 8 requests already made."""
    monkeypatch.setenv("IMAGE_HALF_PRICE", "auto")
    log = tmp_path / "home" / ".cache" / "gpt-image" / "requests.txt"
    log.parent.mkdir(parents=True)
    log.write_text(f"{clock.now}\n" * 8)
    return log


def draw(tmp_path, *more, prompt="A mug"):
    return cli.main(["-p", prompt, "-f", str(tmp_path / "mug.png"), *more])


def test_auto_draws_the_ninth_request_in_ten_minutes_at_half_price(client, clock, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("IMAGE_HALF_PRICE", "auto")
    client.finished = True
    for _ in range(8):
        assert draw(tmp_path) == 0
    assert client.live == 8 and not client.batches_made
    live = capsys.readouterr()
    for made in (1, 2):  # half-price requests count too
        assert draw(tmp_path) == 0
        assert client.live == 8 and len(client.batches_made) == made
    half = capsys.readouterr()
    assert half.err.count("--live draws at once") == 2 and half.err.count("usage {") == 2
    assert half.out == live.out[:len(half.out)]
    clock.now += 600
    assert draw(tmp_path) == 0
    assert client.live == 9 and len(client.batches_made) == 2


def test_auto_draws_live_when_its_count_is_unusable(client, burst, tmp_path):
    burst.write_text("not a time\n" * 8)
    assert draw(tmp_path) == 0
    burst.unlink()
    burst.mkdir()
    assert draw(tmp_path) == 0
    assert client.live == 2 and not client.batches_made


def test_auto_cancels_after_five_minutes_and_draws_live(client, burst, clock, tmp_path, capsys):
    started = clock.now
    assert draw(tmp_path) == 0
    assert clock.now - started == 300 and client.cancelled == ["batch-0"] and client.live == 1
    assert "drawing it live" in capsys.readouterr().err and (tmp_path / "mug.png").read_bytes() == png()


def test_auto_uses_a_batch_that_finished_as_it_was_cancelled(client, burst, tmp_path):
    client.finishes_on_cancel = True
    assert draw(tmp_path) == 0
    assert client.cancelled == ["batch-0"] and client.live == 0 and (tmp_path / "mug.png").read_bytes() == png()


def test_auto_draws_live_after_an_expired_batch_but_not_after_a_refusal(client, burst, tmp_path, capsys):
    client.finished = True
    assert draw(tmp_path, prompt="A BAD mug") == 1
    assert client.live == 0 and capsys.readouterr().err.endswith("error: refused\n")
    client.ends_as = "expired"
    assert draw(tmp_path) == 0
    assert client.live == 1 and not client.cancelled


def test_auto_draws_live_when_no_batch_can_be_made(client, burst, tmp_path, monkeypatch, capsys):
    refusal = httpx2.Response(429, request=httpx2.Request("POST", "https://offline.test"))
    monkeypatch.setattr(client.batches, "create", lambda **_: (_ for _ in ()).throw(RateLimitError("too many batches", body=None, response=refusal)))
    assert draw(tmp_path) == 0
    assert client.live == 1 and "too many batches" in capsys.readouterr().err
    monkeypatch.setenv("IMAGE_HALF_PRICE", "1")
    assert draw(tmp_path) == 1
    assert client.live == 1


def test_live_wins_over_the_environment(client, burst, tmp_path, monkeypatch):
    for setting in ("auto", "1"):
        monkeypatch.setenv("IMAGE_HALF_PRICE", setting)
        assert draw(tmp_path, "--live") == 0
    assert client.live == 2 and not client.batches_made
    with pytest.raises(SystemExit) as stopped:
        draw(tmp_path, "--live", "--half-price")
    assert stopped.value.code == 2


def test_auto_is_read_from_the_home_env_file(client, burst, tmp_path, monkeypatch):
    client.finished = True
    monkeypatch.delenv("IMAGE_HALF_PRICE")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "home" / ".env").write_text("IMAGE_HALF_PRICE=auto\n")
    monkeypatch.setattr(cli, "_load_env_chain", LOAD_ENV_CHAIN)
    assert draw(tmp_path) == 0
    assert os.environ["IMAGE_HALF_PRICE"] == "auto" and len(client.batches_made) == 1 and client.live == 0


def test_half_price_1_never_falls_back(client, burst, clock, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("IMAGE_HALF_PRICE", "1")
    started, tick = clock.now, queue_runs.time.sleep

    def sleep(seconds):
        tick(seconds)
        client.finished = clock.now - started > 3600

    monkeypatch.setattr(queue_runs.time, "sleep", sleep)
    client.ends_as = "expired"
    assert draw(tmp_path) == 1
    assert client.live == 0 and not client.cancelled and capsys.readouterr().err.endswith("error: expired\n")
    assert len(burst.read_text().splitlines()) == 8  # only auto mode counts
