"""Try an Azure OpenAI address before OpenAI.

IMAGE_AZURE is "address key", or a path to a file with that line; a path to no file means no Azure.
Azure serves the same models at the same speed, so callers need no change. It allows a few pictures
a minute for each model, so one waits up to a minute for its turn. Whatever Azure won't draw goes to
OpenAI as it would have.
"""
from __future__ import annotations

import argparse
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from openai import APIError, OpenAI, RateLimitError


def draw(args: argparse.Namespace, call: Any) -> Any:
    """Return what a live call would, or None when Azure drew nothing."""
    setting = os.environ.get("IMAGE_AZURE") or ""
    if setting.startswith(("~", "/")):
        setting = dotenv_values(Path(setting).expanduser()).get("IMAGE_AZURE") or ""
    if not setting:
        return None
    address, key = setting.split()
    asked = args.model
    args.model = re.sub(r"-\d{4}-\d\d-\d\d$", "", asked)  # Azure names each deployment after its model
    deadline = time.monotonic() + (0 if args.live else 60)
    try:
        with OpenAI(base_url=f"{address}/openai/v1/", api_key=key, max_retries=0, timeout=300) as client:
            while True:
                try:
                    return call(client, args)
                except RateLimitError as exc:
                    if time.monotonic() >= deadline:
                        reason = exc.message
                        break
                    time.sleep(random.uniform(6, 12))  # a turn comes free every 6 seconds
    except APIError as exc:
        reason = exc.message
    finally:
        args.model = asked
    print(f"not drawn on Azure ({reason}): drawing it on OpenAI", file=sys.stderr)
    return None
