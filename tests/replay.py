"""Replay a Night_Watch_Night_*.json file against an app (in-process) or a base URL."""
import asyncio, json, sys

import httpx


async def replay(client, night: dict):
    deliveries = night["deliveries"]
    waves = list(night.get("waves", []))
    out, i = [], 0
    while i < len(deliveries):
        d = deliveries[i]
        if d["wave"] == "seq":
            r = await client.post("/decide", json=d["event"])
            out.append((d, r.status_code, r.json()))
            i += 1
            continue
        j = i
        while j < len(deliveries) and deliveries[j]["wave"] == d["wave"] and deliveries[j].get("block") == d.get("block"):
            j += 1
        block = deliveries[i:j]
        order = next((w["order"] for w in waves if w.get("kind") == d["wave"]), None)
        waves = [w for w in waves if w.get("order") != order]
        if order:
            block.sort(key=lambda x: order.index(x["event"]["seq"]))
        async def send(x, delay):
            await asyncio.sleep(delay)
            r = await client.post("/decide", json=x["event"])
            return (x, r.status_code, r.json())
        out += await asyncio.gather(*(send(x, 0.05 * k) for k, x in enumerate(block)))
        i = j
    return out


def diff(out):
    bad = 0
    for d, status, body in out:
        exp = d["body"]
        if status != d["status"] or any(body.get(k) != v for k, v in exp.items() if k != "explanation"):
            bad += 1
            print("MISMATCH seq", d["event"]["seq"], status, "\n  got", body, "\n  exp", exp)
    print(f"{len(out) - bad}/{len(out)} deliveries match")
    return bad


if __name__ == "__main__":
    night = json.load(open(sys.argv[1]))
    base = sys.argv[2]
    async def main():
        async with httpx.AsyncClient(base_url=base, timeout=10) as c:
            sys.exit(1 if diff(await replay(c, night)) else 0)
    asyncio.run(main())
