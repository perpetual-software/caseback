from __future__ import annotations

import io
import json
import os
import time
from typing import Any

from caseback.agents.claude import promptcache
from caseback.agents.claude.statusline import main

from conftest import NOW

SID = "0d3c2b1a-5e4f-4a6b-8c7d-9e0f1a2b3c4d"


def payload(**cache: Any) -> dict[str, Any]:
    return {"session_id": SID, "prompt_cache": {"warm": True, "ttl": "1h", **cache}}


def test_a_warm_cache_says_when_it_goes_cold() -> None:
    assert promptcache.expires_in(payload(expires_at=NOW + 600), NOW) == NOW + 600
    assert promptcache.expires_in(payload(expires_at=NOW + 600, warm=False), NOW) == 0
    assert promptcache.expires_in(payload(expires_at=None), NOW) == 0
    assert promptcache.expires_in(payload(expires_at=NOW - 1), NOW) == 0
    assert promptcache.expires_in(payload(expires_at=NOW + 3 * 86400), NOW) == 0  # not an hour
    assert promptcache.expires_in({"session_id": SID}, NOW) == 0


def test_the_expiry_is_saved_per_session_and_cleared_when_cold() -> None:
    promptcache.save(payload(expires_at=NOW + 600), now=NOW)
    assert promptcache.expires_at(SID) == NOW + 600
    promptcache.save(payload(expires_at=None, warm=False), now=NOW)
    assert promptcache.expires_at(SID) == 0
    promptcache.save({"session_id": "../../etc/passwd", "prompt_cache": {}}, now=NOW)
    assert promptcache.expires_at("../../etc/passwd") == 0
    assert not list(promptcache.folder().parent.glob("**/passwd"))


def test_older_claude_codes_without_a_prompt_cache_write_nothing() -> None:
    promptcache.save({"session_id": SID}, now=NOW)
    assert not promptcache.folder().exists()


def test_the_status_line_saves_it() -> None:
    data = payload(expires_at=time.time() + 900)
    main([], stdin=io.StringIO(json.dumps(data)), stdout=io.StringIO())
    assert promptcache.expires_at(SID) == round(data["prompt_cache"]["expires_at"])


def test_fractional_expiry_rounding_to_the_same_second_is_not_rewritten() -> None:
    promptcache.save(payload(expires_at=NOW + 600.4), now=NOW)
    path = promptcache.folder() / SID
    os.utime(path, (NOW - 100, NOW - 100))
    promptcache.save(payload(expires_at=NOW + 600.2), now=NOW)
    assert path.stat().st_mtime == NOW - 100
