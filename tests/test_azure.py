import base64
import json
from types import SimpleNamespace

import httpx2
import pytest
from openai import BadRequestError, RateLimitError
from test_cli import api, png  # noqa: F401

from gpt_image_cli import azure as azure_module
from gpt_image_cli import cli

DATED = "gpt-image-2.5-flare-2026-09-08"


@pytest.fixture
def azure(api, monkeypatch):  # noqa: F811
    """Our Azure resource. `refuse` holds the errors it answers with, in turn; `asked` is every (address, key, model) tried."""
    state = SimpleNamespace(asked=[], refuse=[], slept=[], openai=api[0])

    class Azure:
        def __init__(self, base_url, api_key, max_retries, timeout):
            assert max_retries == 0
            self.address, self.key, self.images = base_url, api_key, self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def generate(self, **values):
            state.asked.append((self.address, self.key, values["model"]))
            if state.refuse:
                error = state.refuse.pop(0)
                response = httpx2.Response(429 if error is RateLimitError else 400, request=httpx2.Request("POST", self.address))
                raise error("Azure said no", response=response, body=None)
            return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(png()).decode())], usage={"output_tokens": 340})

    monkeypatch.setattr(azure_module, "OpenAI", Azure)
    monkeypatch.setattr(azure_module, "time", SimpleNamespace(monotonic=lambda: sum(state.slept), sleep=state.slept.append))
    monkeypatch.setenv("IMAGE_AZURE", "https://one.example key-1")
    return state


def draw(tmp_path, *more):
    return cli.main(["-p", "a chip", "-f", str(tmp_path / "a.png"), *more])


def paid_by(capsys):
    err = capsys.readouterr().err
    line = next(line for line in err.splitlines() if line.startswith("usage "))
    return json.loads(line[len("usage "):])["paid_by"], err


@pytest.mark.parametrize("price", [(), ("--live",), ("--half-price",)])
def test_azure_draws_whatever_price_was_asked_for(azure, tmp_path, capsys, price):
    assert draw(tmp_path, "--model", DATED, *price) == 0
    assert [model for _, _, model in azure.asked] == ["gpt-image-2.5-flare"]
    assert not azure.openai and (tmp_path / "a.png").exists()
    assert paid_by(capsys)[0] == "azure"


def test_a_picture_waits_its_turn(azure, tmp_path, capsys):
    azure.refuse = [RateLimitError] * 3
    assert draw(tmp_path) == 0
    assert len(azure.asked) == 4 and len(azure.slept) == 3 and not azure.openai
    assert paid_by(capsys)[0] == "azure"


def test_after_a_minute_openai_draws_it_and_live_never_waits(azure, tmp_path, capsys):
    azure.refuse = [RateLimitError] * 50
    assert draw(tmp_path) == 0
    assert 60 <= sum(azure.slept) < 73 and len(azure.openai) == 1
    who, err = paid_by(capsys)
    assert who == "openai" and "not drawn on Azure" in err
    azure.asked.clear(), azure.slept.clear()
    assert draw(tmp_path, "--live") == 0
    assert len(azure.asked) == 1 and not azure.slept and len(azure.openai) == 2


def test_what_azure_will_not_draw_goes_straight_to_openai_as_asked(azure, tmp_path, capsys):
    azure.refuse = [BadRequestError]
    assert draw(tmp_path, "--model", DATED) == 0
    assert len(azure.asked) == 1 and azure.asked[0] == ("https://one.example/openai/v1/", "key-1", "gpt-image-2.5-flare")
    assert azure.openai[0][1]["model"] == DATED and "Azure said no" in paid_by(capsys)[1]


def test_the_setting_can_name_a_file_and_empty_or_no_file_turns_it_off(azure, tmp_path, monkeypatch):
    (tmp_path / "images.env").write_text('IMAGE_AZURE="https://one.example key-1"\n')
    monkeypatch.setenv("IMAGE_AZURE", str(tmp_path / "images.env"))
    assert draw(tmp_path) == 0 and len(azure.asked) == 1 and not azure.openai
    for off in ("", str(tmp_path / "no-such.env")):
        azure.openai.clear()
        monkeypatch.setenv("IMAGE_AZURE", off)
        assert draw(tmp_path) == 0 and len(azure.asked) == 1 and len(azure.openai) == 1
