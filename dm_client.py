from __future__ import annotations

import asyncio
import json
import os
import shlex
import uuid

import websockets

URL = os.getenv("DND_URL", "ws://127.0.0.1:8765")
TOKEN = os.getenv("DND_DM_TOKEN", "")


async def main() -> None:
    async with websockets.connect(URL) as ws:
        await ws.send(json.dumps({"type": "hello", "role": "dm", "name": "Dungeon Master", "token": TOKEN}))
        welcome = json.loads(await ws.recv())
        if welcome.get("type") != "welcome":
            print(welcome)
            return
        print(f"Connected to {URL}. World: {welcome['world']['world_id']}")
        print("Commands: spawn <creature_id> <x> <y> <z> | ai <id> <mode> [target_id] | possess <id> | release |")
        print("          move <id> <x> <y> <z> | damage <id> <amount> | despawn <id> | give <id> <item> |")
        print("          cast <caster_id> <spell_id> [target_id] | define-creature <id> <name> <health> <speed> <team> <damage> <aggro> |")
        print("          define-item <id> <name> <type> <damage> <heal> <range> | define-spell <id> <name> <type> <damage> <heal> <range> <cooldown> | save | snapshot | assign <player_id> <entity_id|none> | chunk-create <cx> <cz> | chunk-height <cx> <cz> <x> <z> <height> | quit")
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
                    elif cmd == "ai" and len(a) in (2, 3):
                        msg = {"type": "set_ai", "entity_id": int(a[0]), "mode": a[1],
                               "target_id": int(a[2]) if len(a) == 3 else None}
                    elif cmd == "possess" and len(a) == 1:
                        msg = {"type": "possess", "entity_id": int(a[0])}
                    elif cmd == "release":
                        msg = {"type": "release"}
                    elif cmd == "move" and len(a) == 4:
                        msg = {"type": "move_entity", "entity_id": int(a[0]), "position": list(map(float, a[1:]))}
                    elif cmd == "damage" and len(a) == 2:
                        msg = {"type": "damage", "entity_id": int(a[0]), "amount": float(a[1])}
                    elif cmd == "despawn" and len(a) == 1:
                        msg = {"type": "despawn", "entity_id": int(a[0])}
                    elif cmd == "give" and len(a) == 2:
                        msg = {"type": "give_item", "entity_id": int(a[0]), "item_id": a[1]}
                    elif cmd == "cast" and len(a) in (2, 3):
                        msg = {"type": "cast_spell", "caster_id": int(a[0]), "spell_id": a[1],
                               "target_id": int(a[2]) if len(a) == 3 else None}
                    elif cmd == "define-creature" and len(a) == 7:
                        msg = {"type": "define_creature", "definition_id": a[0],
                               "definition": {"name": a[1], "max_health": int(a[2]), "speed": float(a[3]),
                                              "team": a[4], "damage": float(a[5]), "aggro": float(a[6])}}
                    elif cmd == "define-item" and len(a) == 6:
                        msg = {"type": "define_item", "definition_id": a[0],
                               "definition": {"name": a[1], "type": a[2], "damage": float(a[3]),
                                              "heal": float(a[4]), "range": float(a[5])}}
                    elif cmd == "define-spell" and len(a) == 7:
                        msg = {"type": "define_spell", "definition_id": a[0],
                               "definition": {"name": a[1], "type": a[2], "damage": float(a[3]),
                                              "heal": float(a[4]), "range": float(a[5]), "cooldown": float(a[6])}}
                    elif cmd == "chunk-create" and len(a) == 2:
                        msg = {"type": "terrain_chunk_create", "chunk_x": int(a[0]), "chunk_z": int(a[1])}
                    elif cmd == "chunk-height" and len(a) == 5:
                        msg = {"type": "terrain_chunk_patch", "chunk_x": int(a[0]), "chunk_z": int(a[1]),
                               "x": int(a[2]), "z": int(a[3]), "heights": [[float(a[4])]]}
                    elif cmd == "assign" and len(a) == 2:
                        msg = {"type": "set_player_entity", "player_id": a[0],
                               "entity_id": None if a[1].lower() == "none" else int(a[1])}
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
