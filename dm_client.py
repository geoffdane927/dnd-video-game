from __future__ import annotations

import asyncio
import json
import os
import shlex
import uuid

import websockets

URL = os.getenv("DND_URL", "ws://127.0.0.1:8765")
TOKEN = os.getenv("DND_DM_TOKEN", "change-this-dm-token")


async def main() -> None:
    async with websockets.connect(URL) as ws:
        await ws.send(json.dumps({"type": "hello", "role": "dm", "name": "Dungeon Master", "token": TOKEN}))
        welcome = json.loads(await ws.recv())
        if welcome.get("type") != "welcome":
            print(welcome)
            return
        print(f"Connected to {URL}. World: {welcome['world']['world_id']}")
        print("Commands: spawn <creature_id> <x> <y> <z> | ai <id> <mode> | possess <id> | release |")
        print("          move <id> <x> <y> <z> | damage <id> <amount> | save | snapshot | quit")
        async def reader():
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "event":
                    print(f"[{msg.get('revision')}] {msg.get('event')}: {msg.get('data')}")
                elif msg.get("type") in ("error", "ack", "snapshot"):
                    print(msg)
        task = asyncio.create_task(reader())
        try:
            while True:
                line = await asyncio.to_thread(input, "DM> ")
                try:
                    args = shlex.split(line)
                    if not args:
                        continue
                    cmd, *a = args
                    msg = None
                    if cmd == "spawn" and len(a) == 4:
                        msg = {"type": "spawn", "creature_id": a[0], "position": list(map(float, a[1:]))}
                    elif cmd == "ai" and len(a) == 2:
                        msg = {"type": "set_ai", "entity_id": int(a[0]), "mode": a[1]}
                    elif cmd == "possess" and len(a) == 1:
                        msg = {"type": "possess", "entity_id": int(a[0])}
                    elif cmd == "release":
                        msg = {"type": "release"}
                    elif cmd == "move" and len(a) == 4:
                        msg = {"type": "move_entity", "entity_id": int(a[0]), "position": list(map(float, a[1:]))}
                    elif cmd == "damage" and len(a) == 2:
                        msg = {"type": "damage", "entity_id": int(a[0]), "amount": float(a[1])}
                    elif cmd == "save":
                        msg = {"type": "save_world", "request_id": str(uuid.uuid4())}
                    elif cmd == "snapshot":
                        msg = {"type": "request_snapshot"}
                    elif cmd == "quit":
                        break
                    else:
                        print("Invalid command or arguments.")
                    if msg:
                        await ws.send(json.dumps(msg))
                except (ValueError, IndexError) as exc:
                    print(f"Invalid input: {exc}")
        finally:
            task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
