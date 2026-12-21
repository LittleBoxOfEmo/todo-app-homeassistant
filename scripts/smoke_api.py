"""Standalone smoke test of custom_components/todo_app/api.py against a running server.

Usage:
    python3 smoke_api.py http://127.0.0.1:8795 tda_xxx [list_id]

Needs only aiohttp. Exercises every client method and checks that a write
produces a "changed" message on the WebSocket.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sys

import aiohttp

API_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "todo_app" / "api.py"
spec = importlib.util.spec_from_file_location("todo_app_api", API_PATH)
api = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
spec.loader.exec_module(api)  # type: ignore[union-attr]


def check(cond: bool, label: str) -> None:
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


async def next_json(ws: aiohttp.ClientWebSocketResponse, kind: str, timeout: float = 5) -> dict:
    async def _wait() -> dict:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT and msg.data != "pong":
                data = json.loads(msg.data)
                if data.get("type") == kind:
                    return data
        raise RuntimeError("socket closed")

    return await asyncio.wait_for(_wait(), timeout)


async def main(url: str, token: str) -> None:
    async with aiohttp.ClientSession() as session:
        client = api.TodoAppClient(session, url + "/", token)

        check((await client.health())["ok"] is True, "health")
        me = await client.get_me()
        check(bool(me["id"]) and "email" in me, f"get_me -> {me['email']}")

        bad = api.TodoAppClient(session, url, "tda_wrong")
        try:
            await bad.get_me()
            check(False, "bad token raises")
        except api.TodoAppAuthError:
            check(True, "bad token raises TodoAppAuthError")

        lists = await client.get_lists()
        check(len(lists) >= 1, f"get_lists -> {[(l['name'], l['type']) for l in lists]}")
        grocery = next(l for l in lists if l["type"] == "grocery")

        # WebSocket: hello, then a write must produce "changed".
        ws = await client.ws_connect(heartbeat=30)
        hello = await next_json(ws, "hello")
        check(hello["type"] == "hello", f"ws hello ({client.ws_url.with_query(None)})")
        await ws.send_str("ping")
        pong = await asyncio.wait_for(ws.receive(), 5)
        check(pong.data == "pong", "ws ping -> pong")

        t = await client.create_task(grocery["id"], "2 l milk", note="lactose free", due_date="2030-01-02")
        check(t["title"] and t["note"] == "lactose free" and t["due_date"] == "2030-01-02",
              f"create_task -> title={t['title']!r} quantity={t['quantity']!r}")
        changed = await next_json(ws, "changed")
        check(isinstance(changed.get("rev"), int), f"ws changed after write (rev {changed['rev']})")

        t2 = await client.create_task(grocery["id"], "Bread")
        tasks = await client.get_tasks(grocery["id"])
        check([x["id"] for x in tasks][:2] == [t2["id"], t["id"]], "get_tasks order (new on top)")

        u = await client.update_task(t["id"], title="Oat milk", note=None, due_date=None)
        check(u["title"] == "Oat milk" and u["note"] is None and u["due_date"] is None, "update_task clears fields")
        u = await client.update_task(t["id"], done=True)
        check(u["done"] is True and u["done_at"], "update_task done")
        open_only = await client.get_tasks(grocery["id"], include_done=False)
        open_ids = {x["id"] for x in open_only}
        check(all(not x["done"] for x in open_only) and t2["id"] in open_ids and t["id"] not in open_ids,
              "get_tasks include_done=0")

        await client.update_task(t["id"], done=False)
        m = await client.move_task(t2["id"], t["id"])
        tasks = await client.get_tasks(grocery["id"])
        check([x["id"] for x in tasks][:2] == [t["id"], t2["id"]], f"move_task (pos {m['position']})")
        await client.move_task(t2["id"], None)
        tasks = await client.get_tasks(grocery["id"])
        check(tasks[0]["id"] == t2["id"], "move_task to top")

        sa = await client.smart_add("milk, eggs and bread", list_name="groc")
        check(sa["list_id"] == grocery["id"] and len(sa["tasks"]) == 3,
              f"smart_add -> {[x['title'] for x in sa['tasks']]} ai={sa['ai']}")
        try:
            await client.smart_add("x", list_name="nope-no-such-list")
            check(False, "smart_add unknown list raises")
        except api.TodoAppNotFoundError as err:
            check(True, f"smart_add unknown list -> NotFound ({err})")

        await client.delete_task(t2["id"])
        tasks = await client.get_tasks(grocery["id"])
        check(all(x["id"] != t2["id"] for x in tasks), "delete_task")

        stores = await client.get_stores()
        check(isinstance(stores, list), f"get_stores -> {len(stores)} stores")
        presence = await client.get_presence()
        check("store_id" in presence, f"get_presence -> {presence}")
        try:
            await client.set_presence(zone="zone.nowhere", state="enter")
            check(False, "set_presence unknown zone raises")
        except api.TodoAppNotFoundError as err:
            check(True, f"set_presence unknown zone -> NotFound ({err})")
        r = await client.set_presence(state="leave", source="smoke")
        check(r["ok"] is True and r["store_id"] is None, "set_presence leave")
        pres = await next_json(ws, "presence")
        check(pres.get("source") == "smoke", f"ws presence message {pres}")

        await ws.close()
        print("ALL PASSED")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
