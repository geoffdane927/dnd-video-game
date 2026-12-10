from __future__ import annotations

import asyncio
import json
import math
import os
import random
import signal
import time
import uuid
from pathlib import Path
from typing import Any

import websockets
from websockets.server import WebSocketServerProtocol

HOST = os.getenv("DND_HOST", "0.0.0.0")
PORT = int(os.getenv("DND_PORT", "8765"))
DM_TOKEN = os.getenv("DND_DM_TOKEN", "")
WORLD_PATH = Path(os.getenv("DND_WORLD", "worlds/server_world.json"))
TICK_RATE = 10
MAX_MESSAGE_BYTES = 256 * 1024
MAX_PLAYER_SPEED = 8.0  # metres per second, horizontal root movement
MAX_PLAYER_VERTICAL_SPEED = 6.0  # metres per second
PLAYER_MOVE_BURST = MAX_PLAYER_SPEED  # one second of movement may be buffered
PLAYER_VERTICAL_BURST = MAX_PLAYER_VERTICAL_SPEED

CREATURES = {
    "goblin": {"name": "Goblin", "max_health": 24, "speed": 3.2, "team": "hostile", "damage": 4, "aggro": 14, "visual": {"model_id": "goblin", "animation_set": "humanoid", "color": "#78a85b", "scale": 0.9}},
    "guard": {"name": "Town Guard", "max_health": 65, "speed": 2.5, "team": "friendly", "damage": 8, "aggro": 0, "visual": {"model_id": "town_guard", "animation_set": "armored_humanoid", "color": "#6d8fc4", "scale": 1.0}},
    "wolf": {"name": "Dire Wolf", "max_health": 42, "speed": 5.0, "team": "hostile", "damage": 7, "aggro": 18, "visual": {"model_id": "dire_wolf", "animation_set": "quadruped", "color": "#8b8174", "scale": 1.1}},
    "skeleton": {"name": "Skeleton", "max_health": 35, "speed": 2.7, "team": "hostile", "damage": 6, "aggro": 12, "visual": {"model_id": "skeleton", "animation_set": "humanoid", "color": "#d8d2bc", "scale": 1.0}},
    "dummy": {"name": "Training Dummy", "max_health": 1000, "speed": 0, "team": "neutral", "damage": 0, "aggro": 0, "visual": {"model_id": "training_dummy", "animation_set": "static", "color": "#95643e", "scale": 1.0}},
}
ITEMS = {
    "iron_sword": {"name": "Iron Sword", "type": "weapon", "weapon_class": "melee", "damage": 12, "range": 2.4, "cooldown": 0.55, "visual": {"model_id": "iron_sword", "icon_id": "iron_sword_icon", "color": "#b8c0ca", "scale": 1.0}},
    "wooden_staff": {"name": "Wooden Staff", "type": "weapon", "weapon_class": "melee", "damage": 6, "range": 2.0, "cooldown": 0.7, "visual": {"model_id": "wooden_staff", "icon_id": "wooden_staff_icon", "color": "#9b7448", "scale": 1.0}},
    "shortbow": {"name": "Shortbow", "type": "weapon", "weapon_class": "bow", "damage": 9, "range": 18.0, "cooldown": 1.6, "projectile_speed": 22.0, "visual": {"model_id": "shortbow", "icon_id": "shortbow_icon", "color": "#8a6039", "scale": 1.0}},
    "health_potion": {"name": "Health Potion", "type": "consumable", "heal": 30, "visual": {"model_id": "health_potion", "icon_id": "health_potion_icon", "color": "#d94c61", "scale": 1.0}},
}
SPELLS = {
    "fire_bolt": {"name": "Fire Bolt", "type": "projectile", "damage": 18, "range": 24, "cooldown": 2.0, "visual": {"effect_id": "fire_bolt", "particle_style": "flame", "color": "#ff7138"}},
    "heal": {"name": "Heal", "type": "healing", "heal": 22, "range": 12, "cooldown": 4.0, "visual": {"effect_id": "healing_burst", "particle_style": "glow", "color": "#6fe59a"}},
    "frost_nova": {"name": "Frost Nova", "type": "area", "damage": 10, "range": 6, "cooldown": 6.0, "visual": {"effect_id": "frost_nova", "particle_style": "ice_shards", "color": "#73d8ff"}},
}


def vec3(value: Any, field: str = "position") -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{field} must be a three-number array")
    result = [float(v) for v in value]
    if not all(math.isfinite(v) and abs(v) <= 1_000_000 for v in result):
        raise ValueError(f"{field} contains an invalid coordinate")
    return result


def distance(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def rotation3(value: Any) -> list[float]:
    """Validate an Euler rotation in radians and wrap angles to [-pi, pi]."""
    angles = vec3(value, "rotation")
    return [math.remainder(angle, math.tau) for angle in angles]


def clean_height_grid(value: Any, expected_size: int = 65) -> list[list[float]] | None:
    """Reject malformed or non-finite terrain data before it enters the live world."""
    if not isinstance(value, list) or len(value) != expected_size:
        return None
    result = []
    try:
        for row in value:
            if not isinstance(row, list) or len(row) != expected_size:
                return None
            clean_row = [float(height) for height in row]
            if not all(math.isfinite(height) and abs(height) <= 100_000 for height in clean_row):
                return None
            result.append(clean_row)
    except (TypeError, ValueError, OverflowError):
        return None
    return result


def clean_visual(definition: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    raw = definition.get("visual", {})
    if not isinstance(raw, dict):
        raise ValueError("visual must be an object")
    result = {}
    for key in allowed:
        if key not in raw:
            continue
        if key == "scale":
            value = float(raw[key])
            if not math.isfinite(value):
                raise ValueError("visual scale must be finite")
            result[key] = max(0.05, min(20.0, value))
        else:
            result[key] = str(raw[key])[:64]
    return result


class Session:
    def __init__(self) -> None:
        self.world: dict[str, Any] = {
            "world_id": "campaign",
            "revision": 0,
            "terrain": {"size": 65, "spacing": 2.0, "heights": [[0.0] * 65 for _ in range(65)],
                        "chunks": {"0,0": {"chunk_x": 0, "chunk_z": 0, "size": 65, "spacing": 2.0,
                                           "heights": [[0.0] * 65 for _ in range(65)]}}},
            "entities": {},
            "players": {},
            "definitions": {"creatures": CREATURES, "items": ITEMS, "spells": SPELLS},
            "next_entity_id": 1,
        }
        self.world["terrain"]["chunks"]["0,0"]["heights"] = self.world["terrain"]["heights"]
        self.clients: dict[WebSocketServerProtocol, dict[str, Any]] = {}
        self.lock = asyncio.Lock()
        self.last_spell: dict[str, float] = {}
        self.last_attack: dict[str, float] = {}
        self.dirty = False
        self.last_saved_at = time.monotonic()
        self.load()

    def load(self) -> None:
        if not WORLD_PATH.exists():
            return
        try:
            saved = json.loads(WORLD_PATH.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("Saved campaign root must be a JSON object")
            terrain = saved.get("terrain", {})
            if not isinstance(terrain, dict):
                terrain = {}
            heights = terrain.get("heights")
            clean_heights = clean_height_grid(heights)
            try:
                spacing = float(terrain.get("spacing", 2.0))
            except (TypeError, ValueError, OverflowError):
                spacing = 2.0
            if not math.isfinite(spacing) or not 0.05 <= spacing <= 100.0:
                spacing = 2.0
            if clean_heights is not None:
                self.world["terrain"] = {
                    "size": 65,
                    "spacing": spacing,
                    "heights": clean_heights,
                }
            loaded_chunks = terrain.get("chunks", {})
            if isinstance(loaded_chunks, dict):
                clean_chunks = {}
                for key, chunk in loaded_chunks.items():
                    heights_chunk = clean_height_grid(chunk.get("heights")) if isinstance(chunk, dict) else None
                    if heights_chunk is None:
                        continue
                    try:
                        chunk_x = int(chunk.get("chunk_x", 0))
                        chunk_z = int(chunk.get("chunk_z", 0))
                        chunk_spacing = float(chunk.get("spacing", spacing))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if (abs(chunk_x) > 100_000 or abs(chunk_z) > 100_000
                            or not math.isfinite(chunk_spacing)
                            or not 0.05 <= chunk_spacing <= 100.0
                            or str(key) != f"{chunk_x},{chunk_z}"):
                        continue
                    clean_chunks[str(key)] = {
                        "chunk_x": chunk_x, "chunk_z": chunk_z,
                        "size": 65, "spacing": chunk_spacing,
                        "heights": heights_chunk,
                    }
                if clean_chunks:
                    self.world["terrain"]["chunks"] = clean_chunks
            self.world["terrain"]["chunks"]["0,0"] = {
                "chunk_x": 0, "chunk_z": 0, "size": 65,
                "spacing": self.world["terrain"]["spacing"],
                "heights": self.world["terrain"]["heights"],
            }
            saved_entities = saved.get("entities", [])
            if not isinstance(saved_entities, list):
                saved_entities = []
            clean_entities = {}
            for raw_entity in saved_entities:
                if not isinstance(raw_entity, dict):
                    continue
                try:
                    entity_id = int(raw_entity.get("id"))
                    definition_id = str(raw_entity.get("definition_id", "")).strip()[:64]
                    position = vec3(raw_entity.get("position"))
                    rotation = rotation3(raw_entity.get("rotation", [0, 0, 0]))
                    home_position = vec3(raw_entity.get("home_position", position), "home_position")
                    health = float(raw_entity.get("health", 0))
                    max_health = float(raw_entity.get("max_health", health))
                except (TypeError, ValueError, OverflowError):
                    continue
                if (entity_id <= 0 or not definition_id or not math.isfinite(health)
                        or not math.isfinite(max_health) or max_health < 0
                        or health < 0 or health > max_health):
                    continue
                if str(entity_id) in clean_entities:
                    continue
                raw_inventory = raw_entity.get("inventory", [])
                inventory = ([str(item)[:48] for item in raw_inventory
                              if isinstance(item, (str, int)) and str(item)]
                             if isinstance(raw_inventory, list) else [])
                ai_mode = str(raw_entity.get("ai_mode", "idle"))
                if ai_mode not in {"idle", "wander", "friendly", "hostile", "follow", "hold"}:
                    ai_mode = "idle"
                team = str(raw_entity.get("team", "neutral"))
                if team not in {"friendly", "hostile", "neutral"}:
                    team = "neutral"
                entity = dict(raw_entity)
                entity.update({
                    "id": entity_id, "definition_id": definition_id,
                    "position": position, "rotation": rotation,
                    "health": health, "max_health": max_health,
                    "alive": bool(raw_entity.get("alive", health > 0)) and health > 0,
                    "inventory": inventory,
                    "ai_mode": ai_mode,
                    "team": team,
                    "name": str(raw_entity.get("name", raw_entity.get("definition_id", "Entity")))[:64],
                    "home_position": home_position,
                    "possessed_by": None,
                })
                clean_entities[str(entity_id)] = entity
            self.world["entities"] = clean_entities
            try:
                saved_next_id = int(saved.get("next_entity_id", 1))
            except (TypeError, ValueError, OverflowError):
                saved_next_id = 1
            self.world["next_entity_id"] = max(
                1, saved_next_id,
                max((int(k) for k in self.world["entities"]), default=0) + 1,
            )
            saved_definitions = saved.get("definitions", {})
            if not isinstance(saved_definitions, dict):
                saved_definitions = {}
            for category in ("creatures", "items", "spells"):
                if isinstance(saved_definitions.get(category), dict):
                    self.world["definitions"][category].update(saved_definitions[category])
            try:
                self.world["revision"] = max(0, int(saved.get("revision", 0)))
            except (TypeError, ValueError, OverflowError):
                self.world["revision"] = 0
        except (ValueError, TypeError, KeyError, OSError) as exc:
            print(f"World load warning: {exc}")

    def snapshot_world(self) -> dict[str, Any]:
        world = dict(self.world)
        terrain = dict(self.world["terrain"])
        terrain["chunks"] = {"0,0": self.world["terrain"]["chunks"]["0,0"]}
        terrain["available_chunks"] = sorted(self.world["terrain"]["chunks"].keys())
        world["terrain"] = terrain
        return world

    def save(self) -> None:
        WORLD_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "format_version": 2,
            "revision": self.world["revision"],
            "terrain": self.world["terrain"],
            "entities": list(self.world["entities"].values()),
            "next_entity_id": self.world["next_entity_id"],
            "definitions": self.world["definitions"],
        }
        temp = WORLD_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        temp.replace(WORLD_PATH)
        self.dirty = False
        self.last_saved_at = time.monotonic()

    async def save_if_dirty(self, force: bool = False) -> bool:
        """Persist campaign changes periodically without writing for every network event."""
        if not self.dirty:
            return False
        if not force and time.monotonic() - self.last_saved_at < 5.0:
            return False
        try:
            self.save()
        except (OSError, TypeError, ValueError) as exc:
            print(f"Campaign autosave failed; changes remain pending: {exc}")
            return False
        return True

    async def send(self, ws: WebSocketServerProtocol, message: dict[str, Any]) -> None:
        await ws.send(json.dumps(message, separators=(",", ":")))

    async def broadcast(self, message: dict[str, Any], exclude=None) -> None:
        dead = []
        payload = json.dumps(message, separators=(",", ":"))
        for ws in list(self.clients):
            if ws is exclude:
                continue
            try:
                await ws.send(payload)
            except websockets.ConnectionClosed:
                dead.append(ws)
        for ws in dead:
            self.clients.pop(ws, None)

    async def emit(self, event: str, data: dict[str, Any]) -> None:
        self.world["revision"] += 1
        self.dirty = True
        await self.broadcast({"type": "event", "event": event, "revision": self.world["revision"], "data": data})

    def entity(self, entity_id: Any) -> dict[str, Any]:
        entity = self.world["entities"].get(str(entity_id))
        if entity is None:
            raise ValueError("Entity not found")
        return entity

    async def handle(self, ws: WebSocketServerProtocol, raw: str) -> None:
        if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Message too large")
        msg = json.loads(raw)
        if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
            raise ValueError("Message must be a JSON object with a type")
        kind = msg["type"]

        if kind == "hello":
            if ws in self.clients:
                raise ValueError("This connection is already authenticated")
            role = msg.get("role", "player")
            if role not in ("dm", "player"):
                raise ValueError("role must be dm or player")
            if role == "dm" and (not DM_TOKEN or msg.get("token") != DM_TOKEN):
                await self.send(ws, {"type": "error", "code": "AUTH_FAILED", "message": "Invalid DM token"})
                await ws.close(code=4401, reason="Invalid DM token")
                return
            client_id = str(uuid.uuid4())
            player_name = str(msg.get("name", "Player"))[:32]
            self.clients[ws] = {"id": client_id, "role": role, "name": player_name, "entity_id": None, "last_pose_time": time.monotonic(), "move_budget": PLAYER_MOVE_BURST, "vertical_move_budget": PLAYER_VERTICAL_BURST}
            if role == "player":
                self.world["players"][client_id] = {"id": client_id, "name": player_name, "position": [0.0, 0.0, 0.0], "rotation": [0.0, 0.0, 0.0], "health": 100, "max_health": 100, "entity_id": None}
            await self.send(ws, {"type": "welcome", "protocol": "dnd-vr/1", "client_id": client_id,
                                 "role": role, "tick_rate": TICK_RATE, "world": self.snapshot_world()})
            await self.emit("player_joined", {"client_id": client_id, "name": player_name, "role": role})
            return

        client = self.clients.get(ws)
        if not client:
            raise ValueError("Send hello before other messages")
        role = client["role"]
        if kind == "ping":
            await self.send(ws, {"type": "pong", "time": msg.get("time"), "server_time": time.time()})
            return
        if kind == "player_state":
            if role != "player":
                raise ValueError("Only player clients send player_state")
            p = self.world["players"][client["id"]]
            if p["health"] <= 0:
                raise ValueError("Knocked-out players cannot move; request respawn")
            new_position = vec3(msg.get("position"))
            new_rotation = rotation3(msg.get("rotation", [0, 0, 0]))
            now = time.monotonic()
            elapsed = max(0.0, min(1.0, now - client.get("last_pose_time", now)))
            old_position = p["position"]
            horizontal_distance = math.hypot(new_position[0] - old_position[0], new_position[2] - old_position[2])
            vertical_distance = abs(new_position[1] - old_position[1])
            horizontal_budget = min(PLAYER_MOVE_BURST, client.get("move_budget", PLAYER_MOVE_BURST) + MAX_PLAYER_SPEED * elapsed)
            vertical_budget = min(PLAYER_VERTICAL_BURST, client.get("vertical_move_budget", PLAYER_VERTICAL_BURST) + MAX_PLAYER_VERTICAL_SPEED * elapsed)
            if horizontal_distance > horizontal_budget:
                raise ValueError("Player movement exceeds the server speed limit")
            if vertical_distance > vertical_budget:
                raise ValueError("Player vertical movement exceeds the server speed limit")
            # The player root is defined as the feet/origin. Permit jumping and falling,
            # but never accept a pose that places the avatar below sampled solid terrain.
            ground_height = self.terrain_height(new_position[0], new_position[2])
            if ground_height is not None and new_position[1] < ground_height - 0.15:
                raise ValueError("Player pose is below the terrain surface")
            requested_position = list(new_position)
            new_position = self.resolve_player_collisions(client["id"], old_position, new_position)
            if any(abs(new_position[i] - requested_position[i]) > 1e-5 for i in range(3)):
                await self.send(ws, {"type": "event", "event": "player_state_corrected",
                                     "revision": self.world["revision"], "data": {
                                         "player_id": client["id"], "position": new_position,
                                         "rotation": new_rotation, "reason": "collision"}})
            p["position"] = new_position
            p["rotation"] = new_rotation
            client["last_pose_time"] = now
            client["move_budget"] = horizontal_budget - horizontal_distance
            client["vertical_move_budget"] = vertical_budget - vertical_distance
            if p.get("entity_id") is not None:
                avatar = self.entity(p["entity_id"])
                avatar["position"] = list(p["position"])
                avatar["rotation"] = list(p["rotation"])
                self.dirty = True
                await self.broadcast({"type": "event", "event": "entity_state", "data": {
                    "entity_id": avatar["id"], "position": avatar["position"],
                    "rotation": avatar["rotation"], "controlled_by": client["id"]
                }}, exclude=ws)
            await self.broadcast({"type": "event", "event": "player_state", "data": p}, exclude=ws)
            return
        if kind == "player_respawn":
            if role != "player":
                raise ValueError("Only player clients can respawn themselves")
            p = self.world["players"][client["id"]]
            if p["health"] > 0:
                raise ValueError("You can only respawn after being knocked out")
            p["health"] = p["max_health"]
            spawn_position = [0.0, 0.0, 0.0]
            spawn_ground = self.terrain_height(spawn_position[0], spawn_position[2])
            if spawn_ground is not None:
                spawn_position[1] = spawn_ground
            p["position"] = list(spawn_position)
            if p.get("entity_id") is not None:
                avatar = self.entity(p["entity_id"])
                avatar["health"] = avatar["max_health"]
                avatar["alive"] = True
                avatar["position"] = list(spawn_position)
                await self.emit("entity_healed", {"entity_id": avatar["id"],
                                                  "amount": avatar["max_health"],
                                                  "health": avatar["health"]})
            await self.emit("player_respawned", {"player": p})
            return
        if kind == "chat":
            text = str(msg.get("text", "")).strip()[:1000]
            if text:
                await self.emit("chat", {"client_id": client["id"], "name": client["name"], "text": text})
            return
        if kind == "request_snapshot":
            await self.send(ws, {"type": "snapshot", "revision": self.world["revision"], "world": self.snapshot_world()})
            return
        if role != "dm" and kind not in ("cast_spell", "player_attack", "use_item", "request_chunks"):
            raise ValueError("This action requires Dungeon Master permission")

        if kind == "spawn":
            creature_id = str(msg.get("creature_id", "goblin"))
            definition = self.world["definitions"]["creatures"].get(creature_id)
            if not definition:
                raise ValueError("Unknown creature_id")
            pos = vec3(msg.get("position"))
            ground = self.terrain_height(pos[0], pos[2])
            if ground is not None:
                pos[1] = ground
            eid = self.world["next_entity_id"]
            self.world["next_entity_id"] += 1
            entity = {"id": eid, "definition_id": creature_id, "name": definition["name"],
                      "position": pos, "rotation": [0.0, 0.0, 0.0], "health": definition["max_health"],
                      "max_health": definition["max_health"], "team": definition["team"],
                      "ai_mode": "hostile" if definition["team"] == "hostile" else "idle",
                      "possessed_by": None, "inventory": [], "alive": True, "home_position": list(pos), "wander_target": None}
            self.world["entities"][str(eid)] = entity
            await self.emit("entity_spawned", {"entity": entity})
        elif kind == "despawn":
            eid = str(msg.get("entity_id"))
            entity = self.entity(eid)
            entity_id = entity["id"]
            # Clear every control/assignment reference before removing the entity.
            for player in self.world["players"].values():
                if player.get("entity_id") == entity_id:
                    player["entity_id"] = None
                    await self.emit("player_updated", {"player": player})
            for connected in self.clients.values():
                if connected.get("entity_id") == entity_id:
                    connected["entity_id"] = None
            entity["possessed_by"] = None
            del self.world["entities"][eid]
            await self.emit("entity_despawned", {"entity_id": entity_id})
        elif kind == "possess":
            entity = self.entity(msg.get("entity_id"))
            if not entity.get("alive", True):
                raise ValueError("Cannot possess a defeated entity")
            if entity["possessed_by"] is not None:
                raise ValueError("Entity is already possessed")
            entity["possessed_by"] = client["id"]
            client["entity_id"] = entity["id"]
            await self.emit("possession_changed", {"entity_id": entity["id"], "client_id": client["id"], "possessed": True})
        elif kind == "release":
            entity_id = client.get("entity_id")
            if entity_id is None:
                raise ValueError("You are not possessing an entity")
            entity = self.entity(entity_id)
            entity["possessed_by"] = None
            client["entity_id"] = None
            await self.emit("possession_changed", {"entity_id": entity["id"], "client_id": client["id"], "possessed": False})
        elif kind == "set_ai":
            entity = self.entity(msg.get("entity_id"))
            mode = msg.get("mode")
            if mode not in ("idle", "wander", "friendly", "hostile", "follow", "hold"):
                raise ValueError("Invalid AI mode")
            entity["ai_mode"] = mode
            entity["ai_target"] = msg.get("target_id")
            await self.emit("entity_updated", {"entity": entity})
        elif kind == "move_entity":
            entity = self.entity(msg.get("entity_id"))
            entity["position"] = vec3(msg.get("position"))
            self.snap_entity_to_ground(entity)
            entity["rotation"] = rotation3(msg.get("rotation", entity.get("rotation", [0, 0, 0])))
            await self.emit("entity_moved", {"entity_id": entity["id"], "position": entity["position"], "rotation": entity["rotation"]})
        elif kind == "damage":
            entity = self.entity(msg.get("entity_id"))
            amount = max(0.0, min(100000.0, float(msg.get("amount", 0))))
            entity["health"] = max(0.0, entity["health"] - amount)
            if entity["health"] <= 0:
                entity["alive"] = False
            await self.emit("entity_damaged", {"entity_id": entity["id"], "amount": amount, "health": entity["health"], "alive": entity["alive"]})
            for synced_player in self.sync_player_from_entity(entity):
                await self.emit("player_health_changed", {"player": synced_player})
        elif kind == "request_chunks":
            requested = msg.get("chunks", [])
            if not isinstance(requested, list) or len(requested) > 64:
                raise ValueError("chunks must be an array containing at most 64 coordinates")
            result = {}
            for coordinate in requested:
                if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
                    raise ValueError("each chunk coordinate must be [chunk_x, chunk_z]")
                key = f"{int(coordinate[0])},{int(coordinate[1])}"
                if key in self.world["terrain"]["chunks"]:
                    result[key] = self.world["terrain"]["chunks"][key]
            await self.send(ws, {"type": "terrain_chunks", "chunks": result})
        elif kind == "terrain_chunk_create":
            chunk_x, chunk_z = int(msg.get("chunk_x", 0)), int(msg.get("chunk_z", 0))
            key = f"{chunk_x},{chunk_z}"
            if key in self.world["terrain"]["chunks"]:
                raise ValueError("Terrain chunk already exists")
            heights_chunk = msg.get("heights", [[0.0] * 65 for _ in range(65)])
            if (not isinstance(heights_chunk, list) or len(heights_chunk) != 65
                    or any(not isinstance(row, list) or len(row) != 65 for row in heights_chunk)):
                raise ValueError("New terrain chunk must contain a 65x65 heightmap")
            clean_heights = [[float(v) for v in row] for row in heights_chunk]
            if not all(math.isfinite(v) and abs(v) <= 10000 for row in clean_heights for v in row):
                raise ValueError("Chunk heights must be finite and within +/-10000")
            if "heights" not in msg:
                chunks = self.world["terrain"]["chunks"]
                west = chunks.get(f"{chunk_x - 1},{chunk_z}")
                east = chunks.get(f"{chunk_x + 1},{chunk_z}")
                north = chunks.get(f"{chunk_x},{chunk_z - 1}")
                south = chunks.get(f"{chunk_x},{chunk_z + 1}")
                if west:
                    for row in range(65): clean_heights[row][0] = west["heights"][row][64]
                if east:
                    for row in range(65): clean_heights[row][64] = east["heights"][row][0]
                if north:
                    clean_heights[0] = list(north["heights"][64])
                if south:
                    clean_heights[64] = list(south["heights"][0])
            chunk = {"chunk_x": chunk_x, "chunk_z": chunk_z, "size": 65,
                     "spacing": float(self.world["terrain"]["spacing"]), "heights": clean_heights}
            self.world["terrain"]["chunks"][key] = chunk
            await self.emit("terrain_chunk_created", {"key": key, "chunk": chunk})
        elif kind == "terrain_chunk_patch":
            chunk_x, chunk_z = int(msg.get("chunk_x", 0)), int(msg.get("chunk_z", 0))
            key = f"{chunk_x},{chunk_z}"
            chunk = self.world["terrain"]["chunks"].get(key)
            if chunk is None:
                raise ValueError("Terrain chunk does not exist")
            x, z = int(msg.get("x", -1)), int(msg.get("z", -1))
            values = msg.get("heights")
            if not isinstance(values, list) or not values or len(values) > 65:
                raise ValueError("heights must be a non-empty patch no larger than 65 rows")
            if any(not isinstance(row, list) or len(row) != len(values[0]) or len(row) > 65 for row in values):
                raise ValueError("terrain patch must be rectangular and at most 65x65")
            if x < 0 or z < 0 or z + len(values) > 65 or x + len(values[0]) > 65:
                raise ValueError("terrain patch is outside chunk bounds")
            clean = [[float(v) for v in row] for row in values]
            if not all(math.isfinite(v) and abs(v) <= 10000 for row in clean for v in row):
                raise ValueError("Terrain heights must be finite and within +/-10000")
            for rz, row in enumerate(clean):
                chunk["heights"][z + rz][x:x + len(row)] = row
            if key == "0,0":
                self.world["terrain"]["heights"] = chunk["heights"]
            await self.emit("terrain_chunk_changed", {"key": key, "chunk_x": chunk_x,
                                                       "chunk_z": chunk_z, "x": x, "z": z,
                                                       "heights": clean})
            for entity_id in self.snap_all_entities_to_terrain():
                entity = self.world["entities"][str(entity_id)]
                await self.broadcast({"type": "event", "event": "entity_state", "data": {
                    "entity_id": entity_id, "position": entity["position"], "rotation": entity["rotation"]}})
        elif kind == "terrain_patch":
            terrain = self.world["terrain"]
            x, z = int(msg.get("x", -1)), int(msg.get("z", -1))
            values = msg.get("heights")
            if not isinstance(values, list) or not values or len(values) > 128:
                raise ValueError("heights must be a non-empty patch no larger than 128 rows")
            if any(not isinstance(row, list) or len(row) != len(values[0]) or len(row) > 128 for row in values):
                raise ValueError("terrain patch must be rectangular and at most 128x128")
            if x < 0 or z < 0 or z + len(values) > terrain["size"] or x + len(values[0]) > terrain["size"]:
                raise ValueError("terrain patch is outside world bounds")
            clean = [[float(v) for v in row] for row in values]
            if not all(math.isfinite(v) and abs(v) <= 10000 for row in clean for v in row):
                raise ValueError("Terrain heights must be finite and within +/-10000")
            for rz, row in enumerate(clean):
                terrain["heights"][z + rz][x:x + len(row)] = row
            terrain["chunks"]["0,0"]["heights"] = terrain["heights"]
            await self.emit("terrain_changed", {"x": x, "z": z, "heights": clean})
            for entity_id in self.snap_all_entities_to_terrain():
                entity = self.world["entities"][str(entity_id)]
                await self.broadcast({"type": "event", "event": "entity_state", "data": {
                    "entity_id": entity_id, "position": entity["position"], "rotation": entity["rotation"]}})
        elif kind == "define_creature":
            definition_id = str(msg.get("definition_id", "")).lower()[:48]
            definition = msg.get("definition")
            if not definition_id or not isinstance(definition, dict):
                raise ValueError("definition_id and definition object required")
            clean = {"name": str(definition.get("name", definition_id))[:64],
                     "max_health": max(1, min(100000, int(definition.get("max_health", 30)))),
                     "speed": max(0, min(100, float(definition.get("speed", 2)))),
                     "team": definition.get("team", "neutral"),
                     "damage": max(0, min(10000, float(definition.get("damage", 0)))),
                     "aggro": max(0, min(1000, float(definition.get("aggro", 0)))),
                     "visual": clean_visual(definition, ("model_id", "animation_set", "color", "scale"))}
            if clean["team"] not in ("friendly", "hostile", "neutral"):
                raise ValueError("team must be friendly, hostile, or neutral")
            self.world["definitions"]["creatures"][definition_id] = clean
            await self.emit("definition_updated", {"category": "creature", "id": definition_id, "definition": clean})
        elif kind == "define_item":
            definition_id = str(msg.get("definition_id", "")).lower()[:48]
            definition = msg.get("definition")
            if not definition_id or not isinstance(definition, dict):
                raise ValueError("definition_id and definition object required")
            item_type = str(definition.get("type", "misc"))[:24]
            weapon_class = str(definition.get("weapon_class", "melee"))
            if item_type == "weapon" and weapon_class not in ("melee", "bow"):
                raise ValueError("weapon_class must be melee or bow")
            clean = {"name": str(definition.get("name", definition_id))[:64],
                     "type": item_type, "weapon_class": weapon_class,
                     "damage": max(0, min(10000, float(definition.get("damage", 0)))),
                     "heal": max(0, min(10000, float(definition.get("heal", 0)))),
                     "range": max(0, min(1000, float(definition.get("range", 0)))),
                     "cooldown": max(0.1, min(30.0, float(definition.get("cooldown", 0.55)))),
                     "projectile_speed": max(1.0, min(200.0, float(definition.get("projectile_speed", 22.0)))),
                     "visual": clean_visual(definition, ("model_id", "icon_id", "color", "scale"))}
            self.world["definitions"]["items"][definition_id] = clean
            await self.emit("definition_updated", {"category": "item", "id": definition_id, "definition": clean})
        elif kind == "define_spell":
            definition_id = str(msg.get("definition_id", "")).lower()[:48]
            definition = msg.get("definition")
            if not definition_id or not isinstance(definition, dict):
                raise ValueError("definition_id and definition object required")
            clean = {"name": str(definition.get("name", definition_id))[:64],
                     "type": str(definition.get("type", "projectile"))[:24],
                     "damage": max(0, min(10000, float(definition.get("damage", 0)))),
                     "heal": max(0, min(10000, float(definition.get("heal", 0)))),
                     "range": max(0, min(1000, float(definition.get("range", 10)))),
                     "cooldown": max(0, min(3600, float(definition.get("cooldown", 1)))),
                     "visual": clean_visual(definition, ("effect_id", "particle_style", "color"))}
            self.world["definitions"]["spells"][definition_id] = clean
            await self.emit("definition_updated", {"category": "spell", "id": definition_id, "definition": clean})
        elif kind == "give_item":
            entity = self.entity(msg.get("entity_id"))
            item_id = str(msg.get("item_id", ""))
            if item_id not in self.world["definitions"]["items"]:
                raise ValueError("Unknown item_id")
            entity["inventory"].append(item_id)
            await self.emit("inventory_changed", {"entity_id": entity["id"], "inventory": entity["inventory"]})
        elif kind == "equip_item":
            entity = self.entity(msg.get("entity_id"))
            item_id = str(msg.get("item_id", ""))
            item = self.world["definitions"]["items"].get(item_id)
            if item_id not in entity.get("inventory", []):
                raise ValueError("Entity does not own that item")
            if not item or item.get("type") != "weapon":
                raise ValueError("Only owned weapons can be equipped")
            entity["equipped_weapon"] = item_id
            await self.emit("equipment_changed", {"entity_id": entity["id"],
                                                   "equipped_weapon": item_id})
        elif kind == "player_attack":
            if role != "player":
                raise ValueError("player_attack is a player-only action")
            player = self.world["players"][client["id"]]
            if player.get("entity_id") is None:
                raise ValueError("DM must assign a character before attacking")
            attacker = self.entity(player["entity_id"])
            target = self.entity(msg.get("target_id"))
            item_id = str(msg.get("item_id", ""))
            item = self.world["definitions"]["items"].get(item_id)
            if item_id not in attacker["inventory"] or not item or item.get("type") != "weapon":
                raise ValueError("You do not have that weapon")
            if not target.get("alive", True):
                raise ValueError("Target is already defeated")
            if distance(attacker["position"], target["position"]) > float(item.get("range", 2.0)):
                raise ValueError("Target is out of weapon range")
            attack_key = f"player:{attacker['id']}:{target['id']}"
            now = time.monotonic()
            if now - self.last_attack.get(attack_key, 0.0) < 0.55:
                raise ValueError("Attack is on cooldown")
            self.last_attack[attack_key] = now
            # Record who is pressuring this NPC so its next AI decision can react.
            target["threat"] = target.get("threat", {})
            target["threat"][client["id"]] = target["threat"].get(client["id"], 0.0) + 1.0
            target["last_hit_time"] = now
            target["last_hit_by"] = client["id"]
            target["incoming_attack_until"] = now + 0.75
            damage = max(0.0, min(10000.0, float(item.get("damage", 0))))
            if target.get("blocking_until", 0.0) > now:
                damage *= 0.2
                await self.emit("combat_action", {"actor_id": target["id"], "action": "block_impact",
                                                   "weapon_id": target.get("equipped_weapon"),
                                                   "target_id": attacker["id"], "duration": 0.25})
            target["health"] = max(0.0, target["health"] - damage)
            target["alive"] = target["health"] > 0
            await self.emit("entity_damaged", {"entity_id": target["id"], "amount": damage,
                                               "health": target["health"], "alive": target["alive"]})
            for synced_player in self.sync_player_from_entity(target):
                await self.emit("player_health_changed", {"player": synced_player})
            action = "bow_release" if item.get("weapon_class") == "bow" else "slash"
            await self.emit("combat_action", {"actor_id": attacker["id"], "action": action,
                                               "weapon_id": item_id, "target_id": target["id"],
                                               "origin": attacker["position"], "target_position": target["position"],
                                               "duration": 0.55})
            if item.get("weapon_class") == "bow":
                await self.emit("projectile_fired", {"shooter_id": attacker["id"], "target_id": target["id"],
                                                      "weapon_id": item_id, "origin": attacker["position"],
                                                      "target_position": target["position"],
                                                      "speed": item.get("projectile_speed", 22.0), "damage": damage})
            await self.emit("player_attack", {"attacker_id": attacker["id"], "target_id": target["id"],
                                              "item_id": item_id, "damage": damage})
        elif kind == "use_item":
            if role != "player":
                raise ValueError("use_item is a player-only action")
            player = self.world["players"][client["id"]]
            if player.get("entity_id") is None:
                raise ValueError("DM must assign a character before using items")
            user = self.entity(player["entity_id"])
            item_id = str(msg.get("item_id", ""))
            item = self.world["definitions"]["items"].get(item_id)
            if item_id not in user["inventory"] or not item:
                raise ValueError("You do not have that item")
            if float(item.get("heal", 0)) <= 0:
                raise ValueError("This item has no usable effect")
            before = user["health"]
            user["health"] = min(user["max_health"], user["health"] + float(item["heal"]))
            user["inventory"].remove(item_id)
            actual_healing = user["health"] - before
            await self.emit("entity_healed", {"entity_id": user["id"], "amount": actual_healing,
                                              "health": user["health"]})
            for synced_player in self.sync_player_from_entity(user):
                await self.emit("player_health_changed", {"player": synced_player})
            await self.emit("inventory_changed", {"entity_id": user["id"], "inventory": user["inventory"]})
        elif kind == "cast_spell":
            caster = self.entity(msg.get("caster_id"))
            if role == "player":
                player = self.world["players"][client["id"]]
                if player.get("entity_id") != caster["id"]:
                    raise ValueError("Players may only cast spells as their assigned character")
            spell_id = str(msg.get("spell_id", ""))
            spell = self.world["definitions"]["spells"].get(spell_id)
            if not spell:
                raise ValueError("Unknown spell_id")
            now = time.monotonic()
            key = f"{caster['id']}:{spell_id}"
            if now - self.last_spell.get(key, 0) < spell["cooldown"]:
                raise ValueError("Spell is on cooldown")
            target_id = msg.get("target_id")
            target = self.entity(target_id) if target_id is not None else None
            if target and distance(caster["position"], target["position"]) > spell["range"]:
                raise ValueError("Target is out of spell range")
            self.last_spell[key] = now
            targets = [target] if target else []
            if target is None and spell.get("type") == "area":
                targets = [e for e in self.world["entities"].values()
                           if e["id"] != caster["id"] and distance(caster["position"], e["position"]) <= spell["range"]]
            damage = max(0.0, min(100000.0, float(spell.get("damage", 0))))
            healing = max(0.0, min(100000.0, float(spell.get("heal", 0))))
            for affected in targets:
                if damage > 0 and affected.get("alive", True):
                    affected["health"] = max(0.0, affected["health"] - damage)
                    affected["alive"] = affected["health"] > 0
                    await self.emit("entity_damaged", {"entity_id": affected["id"], "amount": damage,
                                                       "health": affected["health"], "alive": affected["alive"]})
                if healing > 0 and affected.get("alive", True):
                    before = affected["health"]
                    affected["health"] = min(affected["max_health"], affected["health"] + healing)
                    actual_healing = affected["health"] - before
                    if actual_healing > 0:
                        await self.emit("entity_healed", {"entity_id": affected["id"], "amount": actual_healing,
                                                          "health": affected["health"]})
                for synced_player in self.sync_player_from_entity(affected):
                    await self.emit("player_health_changed", {"player": synced_player})
            await self.emit("spell_cast", {"caster_id": caster["id"], "target_id": target_id,
                                           "spell_id": spell_id, "origin": caster["position"],
                                           "affected_ids": [e["id"] for e in targets]})
        elif kind == "save_world":
            try:
                self.save()
            except (OSError, TypeError, ValueError) as exc:
                await self.send(ws, {"type": "error", "code": "SAVE_FAILED", "message": str(exc)})
                return
            await self.send(ws, {"type": "ack", "request_id": msg.get("request_id"), "saved": True})
        elif kind == "set_player_entity":
            player_id = str(msg.get("player_id"))
            player = self.world["players"].get(player_id)
            if not player:
                raise ValueError("Player not found")
            new_entity_id = int(msg["entity_id"]) if msg.get("entity_id") is not None else None
            if new_entity_id is not None:
                entity = self.entity(new_entity_id)
                if not entity.get("alive", True):
                    raise ValueError("Cannot assign a defeated character")
                if any(other["id"] != player_id and other.get("entity_id") == new_entity_id
                       for other in self.world["players"].values()):
                    raise ValueError("That character is already assigned to another player")
            player["entity_id"] = new_entity_id
            if new_entity_id is None:
                player["health"], player["max_health"] = 100, 100
            else:
                player["health"] = entity["health"]
                player["max_health"] = entity["max_health"]
            await self.emit("player_updated", {"player": player})
        else:
            raise ValueError(f"Unknown message type: {kind}")

    def sync_player_from_entity(self, entity: dict[str, Any]) -> list[dict[str, Any]]:
        """Keep a player's health bar in sync with their assigned world character."""
        synced = []
        for player in self.world["players"].values():
            if player.get("entity_id") == entity["id"]:
                player["health"] = entity["health"]
                player["max_health"] = entity["max_health"]
                synced.append(player)
        return synced

    def sync_entity_from_player(self, player: dict[str, Any]):
        """Mirror player combat damage onto their assigned character entity."""
        entity_id = player.get("entity_id")
        entity = self.world["entities"].get(str(entity_id)) if entity_id is not None else None
        if entity:
            entity["health"] = player["health"]
            entity["alive"] = player["health"] > 0
        return entity

    def terrain_height(self, world_x: float, world_z: float):
        terrain = self.world["terrain"]
        size = int(terrain.get("size", 65))
        spacing = float(terrain.get("spacing", 2.0))
        half = (size - 1) * spacing * 0.5
        chunk_width = (size - 1) * spacing
        chunk_x = math.floor((world_x + half) / chunk_width)
        chunk_z = math.floor((world_z + half) / chunk_width)
        key = f"{chunk_x},{chunk_z}"
        chunk = terrain.get("chunks", {}).get(key)
        heights = chunk.get("heights") if chunk else (terrain.get("heights") if key == "0,0" else None)
        if not isinstance(heights, list) or len(heights) != size:
            return None
        origin_x = -half + chunk_x * chunk_width
        origin_z = -half + chunk_z * chunk_width
        gx = (world_x - origin_x) / spacing
        gz = (world_z - origin_z) / spacing
        if gx < 0 or gz < 0 or gx > size - 1 or gz > size - 1:
            return None
        x0, z0 = min(int(gx), size - 2), min(int(gz), size - 2)
        tx, tz = gx - x0, gz - z0
        h00, h10 = float(heights[z0][x0]), float(heights[z0][x0 + 1])
        h01, h11 = float(heights[z0 + 1][x0]), float(heights[z0 + 1][x0 + 1])
        return ((1 - tx) * (1 - tz) * h00 + tx * (1 - tz) * h10
                + (1 - tx) * tz * h01 + tx * tz * h11)

    def snap_entity_to_ground(self, entity: dict[str, Any]) -> None:
        height = self.terrain_height(entity["position"][0], entity["position"][2])
        if height is not None:
            entity["position"][1] = height

    def snap_all_entities_to_terrain(self) -> list[int]:
        changed = []
        for entity in self.world["entities"].values():
            before = entity["position"][1]
            self.snap_entity_to_ground(entity)
            if abs(entity["position"][1] - before) > 1e-5:
                changed.append(entity["id"])
        return changed

    def _player_path_blocked(self, player_id: str, start: list[float],
                             end: list[float]) -> bool:
        """Capsule approximation: 0.35 m player radius and 1.8 m height."""
        player = self.world["players"][player_id]
        assigned_id = player.get("entity_id")
        dx, dz = end[0] - start[0], end[2] - start[2]
        length_sq = dx * dx + dz * dz
        for entity in self.world["entities"].values():
            if not entity.get("alive", True) or entity["id"] == assigned_id:
                continue
            obstacle = entity["position"]
            ground = self.terrain_height(obstacle[0], obstacle[2])
            base_y = ground if ground is not None else obstacle[1]
            if end[1] >= base_y + 1.8 or end[1] + 1.8 <= base_y:
                continue
            if length_sq <= 1e-9:
                t = 1.0
            else:
                t = max(0.0, min(1.0, ((obstacle[0] - start[0]) * dx
                                       + (obstacle[2] - start[2]) * dz) / length_sq))
            closest_x, closest_z = start[0] + t * dx, start[2] + t * dz
            closest = math.hypot(obstacle[0] - closest_x, obstacle[2] - closest_z)
            start_distance = math.hypot(obstacle[0] - start[0], obstacle[2] - start[2])
            end_distance = math.hypot(obstacle[0] - end[0], obstacle[2] - end[2])
            # Allow a character that spawned overlapped to move out of the overlap.
            if start_distance < 0.8 and end_distance > start_distance:
                continue
            if closest < 0.8:
                return True
        for other_id, other in self.world["players"].items():
            if other_id == player_id:
                continue
            obstacle = other["position"]
            if end[1] >= obstacle[1] + 1.8 or end[1] + 1.8 <= obstacle[1]:
                continue
            if length_sq <= 1e-9:
                t = 1.0
            else:
                t = max(0.0, min(1.0, ((obstacle[0] - start[0]) * dx
                                       + (obstacle[2] - start[2]) * dz) / length_sq))
            closest_x, closest_z = start[0] + t * dx, start[2] + t * dz
            closest = math.hypot(obstacle[0] - closest_x, obstacle[2] - closest_z)
            start_distance = math.hypot(obstacle[0] - start[0], obstacle[2] - start[2])
            end_distance = math.hypot(obstacle[0] - end[0], obstacle[2] - end[2])
            if start_distance < 0.7 and end_distance > start_distance:
                continue
            if closest < 0.7:
                return True
        return False

    def resolve_player_collisions(self, player_id: str, old: list[float],
                                  desired: list[float]) -> list[float]:
        """Resolve a player capsule against NPCs/players, preferring wall sliding."""
        if not self._player_path_blocked(player_id, old, desired):
            return desired
        # Try each horizontal axis independently so diagonal movement slides along
        # the obstacle instead of stopping completely.
        x_slide = [desired[0], desired[1], old[2]]
        z_slide = [old[0], desired[1], desired[2]]
        x_clear = not self._player_path_blocked(player_id, old, x_slide)
        z_clear = not self._player_path_blocked(player_id, old, z_slide)
        if x_clear and z_clear:
            return x_slide if abs(desired[0] - old[0]) >= abs(desired[2] - old[2]) else z_slide
        if x_clear:
            return x_slide
        if z_clear:
            return z_slide
        return [old[0], desired[1], old[2]]

    def resolve_entity_collisions(self) -> list[int]:
        entities = [e for e in self.world["entities"].values() if e.get("alive", True)]
        buckets: dict[tuple[int, int], list[dict[str, Any]]] = {}
        cell_size = 1.2
        for entity in entities:
            x, z = entity["position"][0], entity["position"][2]
            key = (math.floor(x / cell_size), math.floor(z / cell_size))
            buckets.setdefault(key, []).append(entity)
        changed = set()
        for key, group in buckets.items():
            nearby = []
            for dx in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    nearby.extend(buckets.get((key[0] + dx, key[1] + dz), []))
            for entity in group:
                for other in nearby:
                    if other["id"] <= entity["id"]:
                        continue
                    dx = other["position"][0] - entity["position"][0]
                    dz = other["position"][2] - entity["position"][2]
                    distance_xz = math.hypot(dx, dz)
                    minimum = 0.9
                    if distance_xz >= minimum:
                        continue
                    if distance_xz < 1e-6:
                        dx, dz = 0.01, 0.0
                        distance_xz = 0.01
                    push = (minimum - distance_xz) * 0.5
                    nx, nz = dx / distance_xz, dz / distance_xz
                    entity["position"][0] -= nx * push
                    entity["position"][2] -= nz * push
                    other["position"][0] += nx * push
                    other["position"][2] += nz * push
                    self.snap_entity_to_ground(entity)
                    self.snap_entity_to_ground(other)
                    changed.add(entity["id"])
                    changed.add(other["id"])
        if changed:
            self.dirty = True
        return list(changed)

    async def ai_tick(self) -> None:
        assigned_ids = {p.get("entity_id") for p in self.world["players"].values() if p.get("entity_id") is not None}
        now = time.monotonic()
        for entity in list(self.world["entities"].values()):
            if (not entity.get("alive", True) or entity.get("possessed_by")
                    or entity["id"] in assigned_ids
                    or entity.get("ai_mode") not in ("wander", "hostile", "follow", "friendly")):
                continue
            previous_position = list(entity["position"])
            definition = self.world["definitions"]["creatures"].get(entity["definition_id"], {})
            speed = float(definition.get("speed", 2.0))
            if entity.get("blocking_until", 0.0) and entity["blocking_until"] <= now:
                entity["blocking_until"] = 0.0
                await self.emit("combat_action", {"actor_id": entity["id"], "action": "block_end",
                                                   "weapon_id": entity.get("equipped_weapon")})
            # Decay combat threat so an old hit does not make an NPC chase
            # a player forever after that player has left the encounter.
            threat_scores = entity.get("threat")
            if isinstance(threat_scores, dict):
                for player_id, score in list(threat_scores.items()):
                    try:
                        decayed = max(0.0, float(score) * 0.995)
                    except (TypeError, ValueError):
                        decayed = 0.0
                    if decayed < 0.05:
                        threat_scores.pop(player_id, None)
                    else:
                        threat_scores[player_id] = decayed
            if entity["ai_mode"] == "hostile":
                players = [p for p in self.world["players"].values() if p.get("health", 0) > 0]
                if players:
                    threat = entity.get("threat", {})
                    target = max(players, key=lambda p: (
                        float(threat.get(p["id"], 0.0)) * 3.0
                        - distance(entity["position"], p["position"]) * 0.08
                    ))
                    target_distance = distance(entity["position"], target["position"])
                    if target_distance < float(definition.get("aggro", 10)):
                        weapon = self._equipped_weapon(entity)
                        # Switch between owned melee/ranged weapons to suit the engagement distance.
                        inventory = entity.get("inventory", [])
                        item_defs = self.world["definitions"]["items"]
                        melee = [(iid, item_defs[iid]) for iid in inventory if iid in item_defs
                                 and item_defs[iid].get("type") == "weapon"
                                 and item_defs[iid].get("weapon_class") != "bow"]
                        bows = [(iid, item_defs[iid]) for iid in inventory if iid in item_defs
                                and item_defs[iid].get("type") == "weapon"
                                and item_defs[iid].get("weapon_class") == "bow"]
                        preferred = (max(melee, key=lambda pair: float(pair[1].get("damage", 0)))
                                     if target_distance < 5.0 and melee else
                                     max(bows, key=lambda pair: float(pair[1].get("damage", 0)))
                                     if target_distance > 7.0 and bows else None)
                        if preferred and (not weapon or preferred[0] != weapon[0]):
                            weapon = preferred
                            entity["equipped_weapon"] = preferred[0]
                            await self.emit("equipment_changed", {"entity_id": entity["id"],
                                "equipped_weapon": preferred[0], "reason": "ai_range_switch"})
                        if weapon:
                            weapon_id, weapon_def = weapon
                            is_bow = weapon_def.get("weapon_class") == "bow"
                            reach = max(0.5, float(weapon_def.get("range", 2.0)))
                            desired_distance = min(reach * (0.72 if is_bow else 0.82), 12.0 if is_bow else reach)
                            health_ratio = entity["health"] / max(1.0, entity["max_health"])
                            # A recently hit melee fighter may dodge once per 2.2 seconds.
                            recent_hit = now - entity.get("last_hit_time", 0.0) < 0.45
                            if (recent_hit and health_ratio < 0.8
                                    and now >= entity.get("next_dodge_time", 0.0)):
                                dx = entity["position"][0] - target["position"][0]
                                dz = entity["position"][2] - target["position"][2]
                                length = max(0.001, math.hypot(dx, dz))
                                side = -1.0 if entity["id"] % 2 else 1.0
                                dodge_from = list(entity["position"])
                                dodge = [entity["position"][0] + (-dz / length) * 2.0 * side,
                                         entity["position"][1],
                                         entity["position"][2] + (dx / length) * 2.0 * side]
                                entity["next_dodge_time"] = now + 2.2
                                entity["last_hit_time"] = 0.0
                                entity["position"][0], entity["position"][2] = dodge[0], dodge[2]
                                self.snap_entity_to_ground(entity)
                                await self.emit("combat_action", {"actor_id": entity["id"],
                                    "action": "dodge", "weapon_id": weapon_id,
                                    "target_player_id": target["id"], "from": dodge_from,
                                    "to": list(entity["position"]), "duration": 0.35})
                            # Wounded melee enemies disengage to recover space; archers flee if rushed.
                            should_retreat = ((health_ratio < 0.28 and not is_bow and target_distance < 6.0)
                                              or (is_bow and target_distance < 4.0))
                            if should_retreat:
                                dx = entity["position"][0] - target["position"][0]
                                dz = entity["position"][2] - target["position"][2]
                                length = max(0.001, math.hypot(dx, dz))
                                entity["position"][0] += dx / length * min(speed / TICK_RATE, 0.6)
                                entity["position"][2] += dz / length * min(speed / TICK_RATE, 0.6)
                                entity["rotation"][1] = math.atan2(-dx, -dz)
                                self.snap_entity_to_ground(entity)
                                await self.emit("combat_action", {"actor_id": entity["id"],
                                    "action": "retreat", "weapon_id": weapon_id,
                                    "target_player_id": target["id"], "duration": 0.2})
                            elif target_distance > desired_distance:
                                self._move_toward(entity, target["position"], speed / TICK_RATE)
                            elif is_bow:
                                # Archers circle while maintaining a firing lane instead of standing still.
                                if target_distance > 3.5:
                                    dx = target["position"][0] - entity["position"][0]
                                    dz = target["position"][2] - entity["position"][2]
                                    length = max(0.001, math.hypot(dx, dz))
                                    side = -1.0 if entity["id"] % 2 else 1.0
                                    entity["position"][0] += (-dz / length) * speed / TICK_RATE * 0.45 * side
                                    entity["position"][2] += (dx / length) * speed / TICK_RATE * 0.45 * side
                                    entity["rotation"][1] = math.atan2(dx, dz)
                                    self.snap_entity_to_ground(entity)
                                key = f"npc:{entity['id']}:{target['id']}:{weapon_id}"
                                cooldown = max(0.1, min(30.0, float(weapon_def.get("cooldown", 1.6))))
                                if now - self.last_attack.get(key, 0.0) >= cooldown:
                                    self.last_attack[key] = now
                                    damage = max(0.0, min(10000.0, float(weapon_def.get("damage", 0))))
                                    origin = list(entity["position"]); destination = list(target["position"])
                                    await self.emit("combat_action", {"actor_id": entity["id"],
                                        "action": "bow_draw", "weapon_id": weapon_id,
                                        "target_player_id": target["id"], "duration": 0.45})
                                    await self.emit("combat_action", {"actor_id": entity["id"],
                                        "action": "bow_release", "weapon_id": weapon_id,
                                        "target_player_id": target["id"], "origin": origin,
                                        "target_position": destination, "duration": 0.25})
                                    await self.emit("projectile_fired", {"shooter_id": entity["id"],
                                        "target_player_id": target["id"], "weapon_id": weapon_id,
                                        "projectile_id": str(uuid.uuid4()), "origin": origin,
                                        "target_position": destination,
                                        "speed": weapon_def.get("projectile_speed", 22.0), "damage": damage})
                                    target["health"] = max(0, target["health"] - damage)
                                    avatar = self.sync_entity_from_player(target)
                                    if avatar:
                                        await self.emit("entity_damaged", {"entity_id": avatar["id"],
                                            "amount": damage, "health": avatar["health"], "alive": avatar["alive"]})
                                    entity.setdefault("threat", {})[target["id"]] = entity.get("threat", {}).get(target["id"], 0.0) + damage
                                    await self.emit("player_damaged", {"client_id": target["id"],
                                        "entity_id": entity["id"], "item_id": weapon_id,
                                        "amount": damage, "health": target["health"],
                                        "knocked_out": target["health"] <= 0})
                                    await self.emit("npc_attack", {"attacker_id": entity["id"],
                                        "target_player_id": target["id"], "item_id": weapon_id,
                                        "damage": damage, "attack_type": "ranged"})
                            else:
                                # Block only when an opponent has recently committed to an attack,
                                # rather than raising guard on a blind repeating timer.
                                incoming = entity.get("incoming_attack_until", 0.0) > now
                                if incoming and entity.get("blocking_until", 0.0) <= now:
                                    entity["blocking_until"] = now + 0.7
                                    entity["next_block_time"] = now + 1.4
                                    await self.emit("combat_action", {"actor_id": entity["id"],
                                        "action": "block_start", "weapon_id": weapon_id,
                                        "target_player_id": target["id"], "duration": 0.7})
                                key = f"npc:{entity['id']}:{target['id']}:{weapon_id}"
                                cooldown = max(0.1, min(30.0, float(weapon_def.get("cooldown", 0.55))))
                                if target_distance <= reach and now - self.last_attack.get(key, 0.0) >= cooldown:
                                    self.last_attack[key] = now
                                    damage = max(0.0, min(10000.0, float(weapon_def.get("damage", 0))))
                                    await self.emit("combat_action", {"actor_id": entity["id"],
                                        "action": "slash", "weapon_id": weapon_id,
                                        "target_player_id": target["id"], "origin": entity["position"],
                                        "target_position": target["position"], "duration": 0.55})
                                    target["health"] = max(0, target["health"] - damage)
                                    entity.setdefault("threat", {})[target["id"]] = entity.get("threat", {}).get(target["id"], 0.0) + damage
                                    await self.emit("player_damaged", {"client_id": target["id"],
                                        "entity_id": entity["id"], "item_id": weapon_id,
                                        "amount": damage, "health": target["health"],
                                        "knocked_out": target["health"] <= 0})
                                    await self.emit("npc_attack", {"attacker_id": entity["id"],
                                        "target_player_id": target["id"], "item_id": weapon_id,
                                        "damage": damage, "attack_type": "melee"})
                        else:
                            if target_distance > 1.6:
                                self._move_toward(entity, target["position"], speed / TICK_RATE)
                            else:
                                key = f"{entity['id']}:{target['id']}"
                                if now - self.last_attack.get(key, 0.0) >= 1.25:
                                    self.last_attack[key] = now
                                    damage = max(0.0, float(definition.get("damage", 0)))
                                    target["health"] = max(0, target["health"] - damage)
                                    avatar = self.sync_entity_from_player(target)
                                    if avatar:
                                        await self.emit("entity_damaged", {"entity_id": avatar["id"],
                                            "amount": damage, "health": avatar["health"], "alive": avatar["alive"]})
                                    await self.emit("player_damaged", {"client_id": target["id"],
                                        "entity_id": entity["id"], "amount": damage,
                                        "health": target["health"], "knocked_out": target["health"] <= 0})
                                    await self.emit("npc_attack", {"attacker_id": entity["id"],
                                        "target_player_id": target["id"], "damage": damage,
                                        "attack_type": "unarmed"})
            elif entity["ai_mode"] == "follow":
                target = self.world["entities"].get(str(entity.get("ai_target")))
                if target and distance(entity["position"], target["position"]) > 1.5:
                    self._move_toward(entity, target["position"], speed / TICK_RATE)
            elif entity["ai_mode"] == "friendly":
                players = [p for p in self.world["players"].values() if p.get("health", 0) > 0]
                if players:
                    protected_player = min(players, key=lambda p: distance(entity["position"], p["position"]))
                    # Companions prioritize threats close to the party, not distant enemies.
                    threats = [enemy for enemy in self.world["entities"].values()
                               if enemy.get("alive", True) and enemy.get("team") == "hostile"
                               and distance(enemy["position"], protected_player["position"]) <= 10.0]
                    if threats:
                        target = min(threats, key=lambda enemy: distance(
                            enemy["position"], protected_player["position"]))
                        target_distance = distance(entity["position"], target["position"])
                        weapon = self._equipped_weapon(entity)
                        if weapon:
                            weapon_id, weapon_def = weapon
                            reach = max(0.5, float(weapon_def.get("range", 2.0)))
                            is_bow = weapon_def.get("weapon_class") == "bow"
                        else:
                            weapon_id, weapon_def = None, {"damage": definition.get("damage", 0),
                                                          "range": 1.6, "cooldown": 1.25}
                            reach, is_bow = 1.6, False
                        if target_distance > reach * (0.75 if is_bow else 0.85):
                            self._move_toward(entity, target["position"], speed / TICK_RATE)
                        elif target_distance <= reach:
                            attack_key = f"friendly:{entity['id']}:{target['id']}:{weapon_id or 'unarmed'}"
                            cooldown = max(0.2, min(30.0, float(weapon_def.get("cooldown", 1.25))))
                            if now - self.last_attack.get(attack_key, 0.0) >= cooldown:
                                self.last_attack[attack_key] = now
                                damage = max(0.0, min(10000.0, float(weapon_def.get("damage", 0))))
                                action = "bow_release" if is_bow else "slash"
                                if is_bow:
                                    await self.emit("combat_action", {"actor_id": entity["id"],
                                        "action": "bow_draw", "weapon_id": weapon_id,
                                        "target_id": target["id"], "duration": 0.45})
                                await self.emit("combat_action", {"actor_id": entity["id"],
                                    "action": action, "weapon_id": weapon_id,
                                    "target_id": target["id"], "origin": list(entity["position"]),
                                    "target_position": list(target["position"]), "duration": 0.55})
                                target["health"] = max(0.0, target["health"] - damage)
                                target["alive"] = target["health"] > 0
                                target["last_hit_time"] = now
                                await self.emit("entity_damaged", {"entity_id": target["id"],
                                    "amount": damage, "health": target["health"], "alive": target["alive"]})
                                for synced_player in self.sync_player_from_entity(target):
                                    await self.emit("player_health_changed", {"player": synced_player})
                                await self.emit("npc_attack", {"attacker_id": entity["id"],
                                    "target_id": target["id"], "item_id": weapon_id,
                                    "damage": damage, "attack_type": "companion"})
                    else:
                        follow_distance = distance(entity["position"], protected_player["position"])
                        if 3.0 < follow_distance < 18.0:
                            self._move_toward(entity, protected_player["position"], speed / TICK_RATE)
            elif entity["ai_mode"] == "wander":
                target = entity.get("wander_target")
                if not target or distance(entity["position"], target) < 0.8:
                    home = entity.get("home_position", entity["position"])
                    target = [home[0] + random.uniform(-8, 8), home[1],
                              home[2] + random.uniform(-8, 8)]
                    entity["wander_target"] = target
                self._move_toward(entity, target, speed / TICK_RATE)
            if any(abs(entity["position"][axis] - previous_position[axis]) > 1e-6 for axis in range(3)):
                self.dirty = True
            await self.broadcast({"type": "event", "event": "entity_state", "data": {
                "entity_id": entity["id"], "position": entity["position"], "rotation": entity["rotation"]}})
        for entity_id in self.resolve_entity_collisions():
            entity = self.world["entities"].get(str(entity_id))
            if entity:
                await self.broadcast({"type": "event", "event": "entity_state", "data": {
                    "entity_id": entity["id"], "position": entity["position"],
                    "rotation": entity["rotation"]}})

    def _equipped_weapon(self, entity: dict[str, Any]):
        """Return the equipped weapon, or auto-equip the strongest owned weapon."""
        items = self.world["definitions"]["items"]
        inventory = entity.get("inventory", [])
        equipped = entity.get("equipped_weapon")
        if equipped in inventory and equipped in items and items[equipped].get("type") == "weapon":
            return equipped, items[equipped]
        candidates = [(item_id, items[item_id]) for item_id in inventory
                      if item_id in items and items[item_id].get("type") == "weapon"]
        if not candidates:
            entity.pop("equipped_weapon", None)
            return None
        weapon_id, weapon_def = max(candidates, key=lambda pair: float(pair[1].get("damage", 0)))
        entity["equipped_weapon"] = weapon_id
        return weapon_id, weapon_def

    def _move_toward(self, entity: dict[str, Any], target: list[float], step: float) -> None:
        dx, dz = target[0] - entity["position"][0], target[2] - entity["position"][2]
        length = math.hypot(dx, dz)
        if length > 0.05:
            entity["position"][0] += dx / length * min(step, length)
            entity["position"][2] += dz / length * min(step, length)
            entity["rotation"][1] = math.atan2(dx, dz)
            self.snap_entity_to_ground(entity)
            self.dirty = True

    async def connection(self, ws: WebSocketServerProtocol) -> None:
        try:
            async for raw in ws:
                try:
                    async with self.lock:
                        await self.handle(ws, raw)
                except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                    await self.send(ws, {"type": "error", "code": "BAD_REQUEST", "message": str(exc)})
        except websockets.ConnectionClosed:
            pass
        finally:
            client = self.clients.pop(ws, None)
            if client:
                if client.get("role") == "player":
                    self.world["players"].pop(client["id"], None)
                for entity in self.world["entities"].values():
                    if entity.get("possessed_by") == client["id"]:
                        entity["possessed_by"] = None
                await self.emit("client_left", {"client_id": client["id"], "name": client["name"]})

    async def run(self) -> None:
        if not DM_TOKEN:
            raise RuntimeError("Set DND_DM_TOKEN to a private random secret before starting the server.")
        async with websockets.serve(self.connection, HOST, PORT, max_size=MAX_MESSAGE_BYTES, ping_interval=20, ping_timeout=20):
            print(f"Dungeon Master server listening on ws://{HOST}:{PORT}")
            print("Dungeon Master authentication is enabled. Keep DND_DM_TOKEN private.")
            async def ticker():
                while True:
                    await asyncio.sleep(1 / TICK_RATE)
                    async with self.lock:
                        await self.ai_tick()
                        await self.save_if_dirty()
            task = asyncio.create_task(ticker())
            try:
                await asyncio.Future()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                async with self.lock:
                    await self.save_if_dirty(force=True)


if __name__ == "__main__":
    try:
        asyncio.run(Session().run())
    except KeyboardInterrupt:
        print("Server stopped.")
