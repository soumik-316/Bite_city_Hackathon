import json, pathlib, sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from replay import diff, replay  # noqa: E402

from nw import compiler  # noqa: E402
from nw.app import app  # noqa: E402

NIGHT = pathlib.Path(__file__).parent / "data" / "Night_Watch_Night_0.json"

@pytest.mark.asyncio
async def test_night0():
    night = json.loads(NIGHT.read_text())
    from nw import engine
    engine.SESSIONS.clear()
    compiler._cache.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert diff(await replay(c, night)) == 0
