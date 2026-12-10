import json, pathlib, sys

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from replay import diff, replay  # noqa: E402

from nw import compiler  # noqa: E402
from nw.app import app  # noqa: E402

NIGHT = pathlib.Path(__file__).parent / "data" / "Night_Watch_Night_0.json"

ATO02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
ATO03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}


@pytest.fixture(autouse=True)
def fake_compiler(monkeypatch):
    async def fake(text):
        return ATO03 if "failed to log in" in text else ATO02
    monkeypatch.setattr(compiler, "compile_text", fake)
    compiler._cache.clear()


@pytest.mark.asyncio
async def test_night0():
    night = json.loads(NIGHT.read_text())
    from nw import engine
    engine.SESSIONS.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert diff(await replay(c, night)) == 0
