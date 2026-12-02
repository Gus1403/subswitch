"""Offline urllib fixture injected into cswap subprocesses by PYTHONPATH."""

import io
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path


_REAL_URLOPEN = urllib.request.urlopen


class _Response:
    def __init__(self, payload):
        self._body = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self._body.close()

    def read(self):
        return self._body.read()


def _offline_urlopen(request, *args, **kwargs):
    calls_path = os.environ.get("SUBSWITCH_TEST_PROVIDER_CALLS")
    if not calls_path:
        return _REAL_URLOPEN(request, *args, **kwargs)

    url = request.full_url if hasattr(request, "full_url") else str(request)
    endpoint = "/" + url.rstrip("/").rsplit("/", 1)[-1]
    if endpoint not in ("/profile", "/usage"):
        raise AssertionError("unexpected provider URL in offline test: %s" % url)
    with Path(calls_path).open("a", encoding="utf-8") as handle:
        handle.write(endpoint + "\n")

    if endpoint == "/usage":
        status_path = Path(os.environ["SUBSWITCH_TEST_PROVIDER_STATUS"])
        status = int(status_path.read_text(encoding="utf-8"))
        if status != 200:
            raise urllib.error.HTTPError(
                url, status, "offline fixture", {"Retry-After": "120"}, None
            )
        return _Response({"limits": [
            {"kind": "session", "percent": 12.5,
             "resets_at": "2026-08-27T18:00:00Z"},
            {"kind": "weekly_all", "percent": 34.0,
             "resets_at": "2026-09-01T00:00:00Z"},
            {"kind": "weekly_scoped", "percent": 8.0,
             "resets_at": "2026-09-01T00:00:00Z",
             "scope": {"model": {"display_name": "model-window"}}, "is_active": True},
        ]})
    return _Response({
        "account": {"email": "profile@example.test"},
        "organization": {"uuid": "profile-org"},
    })


urllib.request.urlopen = _offline_urlopen
if os.environ.get("SUBSWITCH_TEST_PROVIDER_NOW"):
    _FIXED_NOW = float(os.environ["SUBSWITCH_TEST_PROVIDER_NOW"])
    time.time = lambda: _FIXED_NOW
