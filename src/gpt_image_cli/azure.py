"""Draw on the addresses a machine sets before the caller's own OPENAI_API_KEY.

Two settings, both optional, read from the environment or from the file IMAGE_AZURE is a path to:
IMAGE_OPENAI_KEYS is "name=key name=key", OpenAI accounts used in that order, each until its balance
runs out. IMAGE_AZURE is "address key", an Azure OpenAI address, tried after them. They serve the same
models at the same speed, so callers need no change.

A machine whose callers belong to different companies can name the ones these are for: IMAGE_ONLY_FOR is
the first 12 characters of the SHA-256 of each such OPENAI_API_KEY, with spaces between.

A picture waits up to a minute when an account is at its speed limit, and never moves to another
OpenAI account because of one.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from openai import APIError, AuthenticationError, OpenAI, PermissionDeniedError, RateLimitError

USED_UP = "credit_balance_exhausted"  # OpenAI sends this as a rate limit too, though waiting never helps


def draw(args: argparse.Namespace, call: Any) -> tuple[Any, str]:
    """Return what a live call would and who drew it, or (None, "openai") to use the caller's own key."""
    settings: Any = os.environ
    only_for = (settings.get("IMAGE_ONLY_FOR") or "").split()
    if only_for and hashlib.sha256(settings["OPENAI_API_KEY"].encode()).hexdigest()[:12] not in only_for:
        return None, "openai"
    path = os.path.expandvars(settings.get("IMAGE_AZURE") or "")  # a caller may copy the setting with its $NAMES unfilled
    if path.startswith(("~", "/")):
        path = Path(path).expanduser()
        if not path.is_file():
            print(f"IMAGE_AZURE names a file that isn't there ({path}): drawing on your own OPENAI_API_KEY", file=sys.stderr)
        settings = dotenv_values(path)
    at_limit = None
    for entry in (settings.get("IMAGE_OPENAI_KEYS") or "").split():
        name, key = entry.split("=", 1)
        try:
            return _in_turn(args, call, base_url="https://api.openai.com/v1", api_key=key), name
        except (AuthenticationError, PermissionDeniedError) as exc:
            print(f"not drawn on {name} ({exc.message}): trying the next", file=sys.stderr)
        except RateLimitError as exc:
            if exc.code != USED_UP:
                at_limit = exc
                break
    if settings.get("IMAGE_AZURE"):
        address, key = settings["IMAGE_AZURE"].split()
        asked = args.model
        args.model = re.sub(r"-\d{4}-\d\d-\d\d$", "", asked)  # Azure names each deployment after its model
        try:
            return _in_turn(args, call, base_url=f"{address}/openai/v1/", api_key=key, timeout=300), "azure"
        except APIError as exc:
            print(f"not drawn on Azure ({exc.message})", file=sys.stderr)
        finally:
            args.model = asked
    if at_limit:
        raise at_limit
    return None, "openai"


def _in_turn(args: argparse.Namespace, call: Any, **account: Any) -> Any:
    """Make the call, waiting up to a minute while the account is at its speed limit. `--live` never waits."""
    deadline = time.monotonic() + (0 if args.live else 60)
    with OpenAI(**account, max_retries=0) as client:
        while True:
            try:
                return call(client, args)
            except RateLimitError as exc:
                if exc.code == USED_UP or time.monotonic() >= deadline:
                    raise
                time.sleep(random.uniform(6, 12))  # Azure frees a turn every 6 seconds
