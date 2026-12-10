from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pygame
import websockets
from pygame.locals import DOUBLEBUF, OPENGL, QUIT, KEYDOWN, MOUSEMOTION, MOUSEBUTTONDOWN
from OpenGL.GL import *
from OpenGL.GLU import gluLookAt, gluPerspective, gluNewQuadric, gluDeleteQuadric, gluSphere, gluCylinder


PROTOCOL = "dnd-vr/1"
DEFAULT_SERVER = "ws://127.0.0.1:8765"


@dataclass
class WorldState:
    """Client-side replica. The server remains authoritative for gameplay state."""
    revision: int = 0
    client_id: str | None = None
    player: dict[str, Any] = field(default_factory=dict)
    players: dict[str, dict[str, Any]] = field(default_factory=dict)
    entities: dict[str, dict[str, Any]] = field(default_factory=dict)
    definitions: dict[str, dict[str, Any]] = field(default_factory=lambda: {
        "creatures": {}, "items": {}, "spells": {}
    })
    chunks: dict[str, dict[str, Any]] = field(default_factory=dict)
    available_chunks: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    connected: bool = False
    knocked_out: bool = False

    def load_snapshot(self, world: dict[str, Any], client_id: str | None = None) -> None:
        if not isinstance(world, dict):
            raise ValueError("Server snapshot must contain a world object")
        self.revision = int(world.get("revision", self.revision))
        if client_id:
            self.client_id = client_id
        self.entities = {str(k): dict(v) for k, v in world.get("entities", {}).items()}
        self.players = {str(k): dict(v) for k, v in world.get("players", {}).items()}
        definitions = world.get("definitions", {})
        self.definitions = {
            category: dict(definitions.get(category, {}))
            for category in ("creatures", "items", "spells")
        }
        terrain = world.get("terrain", {})
        self.chunks = {str(k): dict(v) for k, v in terrain.get("chunks", {}).items()}
        self.available_chunks = list(terrain.get("available_chunks", self.chunks.keys()))
        if self.client_id and self.client_id in self.players:
            self.player = self.players[self.client_id]
        else:
            self.player = {"id": self.client_id, "position": [0.0, 0.0, 0.0],
                           "rotation": [0.0, 0.0, 0.0], "health": 100,
                           "max_health": 100, "entity_id": None}
        self.knocked_out = float(self.player.get("health", 100)) <= 0

    def apply_event(self, event: str, data: dict[str, Any], revision: int | None = None) -> bool:
        """Apply an ordered server event; return False when a snapshot is required."""
        if revision is not None:
            if revision <= self.revision:
                return True  # Ignore duplicate or stale authoritative events.
            if revision > self.revision + 1:
                return False
            self.revision = revision
        if event == "entity_spawned":
            entity = data.get("entity", {})
            if "id" in entity:
                self.entities[str(entity["id"])] = dict(entity)
        elif event == "entity_despawned":
            self.entities.pop(str(data.get("entity_id")), None)
        elif event in ("entity_state", "entity_moved"):
            entity = self.entities.get(str(data.get("entity_id")))
            if entity:
                if "position" in data:
                    entity["position"] = list(data["position"])
                if "rotation" in data:
                    entity["rotation"] = list(data["rotation"])
        elif event == "entity_updated":
            entity = data.get("entity", {})
            if "id" in entity:
                self.entities[str(entity["id"])] = dict(entity)
        elif event in ("entity_damaged", "entity_healed"):
            entity = self.entities.get(str(data.get("entity_id")))
            if entity:
                if "health" in data:
                    entity["health"] = data["health"]
                if "alive" in data:
                    entity["alive"] = data["alive"]
        elif event == "inventory_changed":
            entity = self.entities.get(str(data.get("entity_id")))
            if entity:
                entity["inventory"] = list(data.get("inventory", []))
        elif event == "equipment_changed":
            entity = self.entities.get(str(data.get("entity_id")))
            if entity:
                entity["equipped_weapon"] = data.get("equipped_weapon")
        elif event in ("player_state", "player_updated"):
            player = data.get("player", data)
            player_id = str(player.get("id", data.get("client_id", "")))
            if player_id:
                self.players[player_id] = dict(player)
                if player_id == self.client_id:
                    self.player = self.players[player_id]
        elif event == "player_joined":
            player_id = str(data.get("client_id", ""))
            if player_id and player_id != self.client_id:
                self.players.setdefault(player_id, {
                    "id": player_id, "name": data.get("name", "Player"),
                    "position": [0.0, 0.0, 0.0], "rotation": [0.0, 0.0, 0.0],
                    "health": 100, "max_health": 100, "entity_id": None,
                })
        elif event == "client_left":
            self.players.pop(str(data.get("client_id", "")), None)
        elif event in ("player_health_changed", "player_respawned"):
            player = data.get("player", {})
            player_id = str(player.get("id", ""))
            if player_id:
                self.players[player_id] = dict(player)
                if player_id == self.client_id:
                    self.player = self.players[player_id]
                    self.knocked_out = float(player.get("health", 0)) <= 0
        elif event == "player_damaged":
            if str(data.get("client_id")) == str(self.client_id):
                self.player["health"] = data.get("health", self.player.get("health", 0))
                self.knocked_out = bool(data.get("knocked_out", False))
        elif event == "player_state_corrected":
            if str(data.get("player_id")) == str(self.client_id):
                self.player["position"] = list(data.get("position", self.player.get("position", [0, 0, 0])))
                self.player["rotation"] = list(data.get("rotation", self.player.get("rotation", [0, 0, 0])))
        elif event in ("terrain_chunk_created",):
            key = str(data.get("key", ""))
            if key:
                self.chunks[key] = dict(data.get("chunk", {}))
                if key not in self.available_chunks:
                    self.available_chunks.append(key)
        elif event == "terrain_chunk_changed":
            key = str(data.get("key", ""))
            chunk = self.chunks.get(key)
            if chunk:
                heights = chunk.get("heights", [])
                x, z = int(data.get("x", 0)), int(data.get("z", 0))
                for row_index, row in enumerate(data.get("heights", [])):
                    if z + row_index < len(heights):
                        heights[z + row_index][x:x + len(row)] = row
        elif event == "terrain_changed":
            chunk = self.chunks.get("0,0")
            if chunk:
                heights = chunk.get("heights", [])
                x, z = int(data.get("x", 0)), int(data.get("z", 0))
                for row_index, row in enumerate(data.get("heights", [])):
                    if z + row_index < len(heights):
                        heights[z + row_index][x:x + len(row)] = row
        elif event == "definition_updated":
            category = str(data.get("category", ""))
            mapping = {"creature": "creatures", "item": "items", "spell": "spells"}
            target = mapping.get(category)
            if target and data.get("id"):
                self.definitions[target][str(data["id"])] = dict(data.get("definition", {}))
        elif event == "chat":
            self.messages.append(f'{data.get("name", "Player")}: {data.get("text", "")}')
            self.messages = self.messages[-6:]
        elif event in ("npc_attack", "spell_cast", "combat_action"):
            label = event.replace("_", " ")
            self.messages.append(label)
            self.messages = self.messages[-6:]
        return True

    def terrain_height(self, x: float, z: float) -> float:
        """Bilinear height sample matching the server's 65x65 chunk coordinates."""
        spacing = 2.0
        width = 128.0
        cx = math.floor((x + 64.0) / width)
        cz = math.floor((z + 64.0) / width)
        key = f"{cx},{cz}"
        chunk = self.chunks.get(key)
        if not chunk:
            return 0.0
        heights = np.asarray(chunk.get("heights", []), dtype=np.float32)
        if heights.shape != (65, 65):
            return 0.0
        ox, oz = -64.0 + cx * width, -64.0 + cz * width
        gx = min(64.0, max(0.0, (x - ox) / spacing))
        gz = min(64.0, max(0.0, (z - oz) / spacing))
        x0, z0 = min(int(gx), 63), min(int(gz), 63)
        tx, tz = gx - x0, gz - z0
        return float((1-tx)*(1-tz)*heights[z0, x0] + tx*(1-tz)*heights[z0, x0+1]
                     + (1-tx)*tz*heights[z0+1, x0] + tx*tz*heights[z0+1, x0+1])


class PlayerConnection:
    """WebSocket worker; rendering never waits for network I/O."""
    def __init__(self, url: str, name: str):
        self.url, self.name = url, name
        self.incoming: queue.Queue[dict[str, Any]] = queue.Queue()
        self.loop = None
        self.outgoing = None
        self.stop_event = threading.Event()
        self.connected = threading.Event()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.websocket = None

    def start(self):
        self.thread.start()

    def send(self, message: dict[str, Any]):
        if self.loop and self.outgoing and self.connected.is_set():
            self.loop.call_soon_threadsafe(self.outgoing.put_nowait, message)

    def poll(self, limit: int = 500) -> list[dict[str, Any]]:
        result = []
        for _ in range(limit):
            try:
                result.append(self.incoming.get_nowait())
            except queue.Empty:
                break
        return result

    def close(self):
        self.stop_event.set()
        if self.loop and self.websocket:
            asyncio.run_coroutine_threadsafe(self.websocket.close(), self.loop)
        if self.thread.is_alive():
            self.thread.join(timeout=2.0)

    def _discard_pending_messages(self):
        if self.outgoing is None:
            return
        while True:
            try:
                self.outgoing.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _thread_main(self):
        try:
            asyncio.run(self._run())
        except Exception as exc:
            self.incoming.put({"type": "connection_status", "connected": False,
                               "message": f"Network worker stopped: {exc}"})

    async def _run(self):
        self.loop = asyncio.get_running_loop()
        self.outgoing = asyncio.Queue()
        delay = 1.0
        while not self.stop_event.is_set():
            try:
                async with websockets.connect(self.url, open_timeout=8, close_timeout=2,
                                              ping_interval=20, ping_timeout=20,
                                              max_size=8 * 1024 * 1024) as ws:
                    self._discard_pending_messages()
                    self.websocket = ws
                    await ws.send(json.dumps({"type": "hello", "role": "player", "name": self.name}))
                    raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    welcome = json.loads(raw)
                    self.incoming.put(welcome)
                    if welcome.get("type") != "welcome":
                        raise RuntimeError(welcome.get("message", "Server rejected player connection"))
                    self.connected.set()
                    delay = 1.0

                    async def reader():
                        async for raw_message in ws:
                            try:
                                self.incoming.put(json.loads(raw_message))
                            except json.JSONDecodeError:
                                self.incoming.put({"type": "error", "message": "Invalid server JSON"})

                    async def writer():
                        while not self.stop_event.is_set():
                            message = await self.outgoing.get()
                            if message is None:
                                return
                            await ws.send(json.dumps(message, separators=(",", ":")))

                    tasks = [asyncio.create_task(reader()), asyncio.create_task(writer())]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        error = task.exception()
                        if error:
                            raise error
            except Exception as exc:
                self.incoming.put({"type": "connection_status", "connected": False, "message": str(exc)})
            finally:
                self.connected.clear()
                self.websocket = None
            if not self.stop_event.is_set():
                await asyncio.sleep(delay)
                delay = min(15.0, delay * 2.0)
        self.incoming.put({"type": "connection_status", "connected": False, "message": "Disconnected"})


class DesktopInput:
    """Keyboard/mouse preview input. OpenXR tracking can implement the same pose interface."""
    def __init__(self):
        self.yaw = 0.0
        self.pitch = 0.0
        self.mouse_locked = False
        self.jump_requested = False

    def update_mouse(self, dx: float, dy: float):
        self.yaw += dx * 0.0025
        self.pitch = max(-1.35, min(1.35, self.pitch - dy * 0.0025))


class VRPreview:
    """Playable first-person network client and desktop preview of the VR scene."""
    def __init__(self, server: str, name: str, use_openxr: bool = False):
        pygame.init()
        pygame.display.set_caption("Dungeon Adventure — Player Client (Desktop Preview)")
        pygame.display.set_mode((1280, 720), DOUBLEBUF | OPENGL)
        pygame.mouse.set_visible(False)
        pygame.event.set_grab(True)
        self.connection = PlayerConnection(server, name)
        self.world = WorldState()
        self.input = DesktopInput()
        self.openxr = None
        self.xr_origin = None
        self.xr_origin_yaw = 0.0
        self.xr_base_position = None
        self.xr_base_yaw = 0.0
        self.xr_button_state: dict[str, bool] = {}
        if use_openxr:
            from openxr_tracking import OpenXRTracking
            self.openxr = OpenXRTracking()
            self.openxr.start()
        self.running = True
        self.status = "Connecting..."
        self.position = [0.0, 0.0, 0.0]
        self.yaw = 0.0
        self.pitch = 0.0
        self.vertical_velocity = 0.0
        self.on_ground = True
        self.last_pose_send = 0.0
        self.last_frame = time.monotonic()
        self.terrain_lists: dict[str, int] = {}
        self.requested_chunks: set[str] = set()
        self.motion: dict[str, tuple[list[float], list[float], float]] = {}
        self.quadric = None
        self.connection.start()
        self._setup_gl()

    def _setup_gl(self):
        glViewport(0, 0, 1280, 720)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_CULL_FACE)
        glCullFace(GL_BACK)
        glClearColor(0.38, 0.58, 0.78, 1.0)
        glMatrixMode(GL_PROJECTION)
        glLoadIdentity()
        gluPerspective(78.0, 1280/720, 0.05, 600.0)
        glMatrixMode(GL_MODELVIEW)
        glEnable(GL_LIGHTING)
        glEnable(GL_LIGHT0)
        glLightfv(GL_LIGHT0, GL_POSITION, (0.3, 1.0, 0.2, 0.0))
        glLightfv(GL_LIGHT0, GL_DIFFUSE, (0.95, 0.93, 0.88, 1.0))
        glEnable(GL_COLOR_MATERIAL)
        glColorMaterial(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE)
        self.quadric = gluNewQuadric()

    def _rebuild_terrain(self):
        for display_list in self.terrain_lists.values():
            glDeleteLists(display_list, 1)
        self.terrain_lists.clear()
        for key, chunk in self.world.chunks.items():
            heights = np.asarray(chunk.get("heights", []), dtype=np.float32)
            if heights.shape != (65, 65):
                continue
            try:
                cx, cz = map(int, key.split(","))
            except (ValueError, TypeError):
                continue
            display_list = glGenLists(1)
            if not display_list:
                continue
            self.terrain_lists[key] = display_list
            glNewList(display_list, GL_COMPILE)
            ox, oz = -64.0 + cx * 128.0, -64.0 + cz * 128.0
            glColor3f(0.34, 0.43, 0.29)
            glBegin(GL_TRIANGLES)
            for z in range(64):
                for x in range(64):
                    p00 = (ox+x*2, float(heights[z,x]), oz+z*2)
                    p10 = (ox+(x+1)*2, float(heights[z,x+1]), oz+z*2)
                    p01 = (ox+x*2, float(heights[z+1,x]), oz+(z+1)*2)
                    p11 = (ox+(x+1)*2, float(heights[z+1,x+1]), oz+(z+1)*2)
                    for tri in ((p00,p01,p10),(p10,p01,p11)):
                        for v in tri:
                            glVertex3f(*v)
            glEnd()
            glEndList()

    def _sync_root_from_server(self, position: list[float], recenter_tracking: bool = False):
        previous = list(self.position)
        self.position = list(position)
        if recenter_tracking:
            self.xr_origin = None
            self.xr_base_position = None
        elif self.openxr and self.xr_base_position is not None:
            self.xr_base_position[0] += self.position[0] - previous[0]
            self.xr_base_position[2] += self.position[2] - previous[2]

    def _handle_network(self):
        for message in self.connection.poll():
            kind = message.get("type")
            if kind == "welcome":
                if message.get("protocol") != PROTOCOL:
                    self.status = f"Unsupported server protocol: {message.get('protocol')}"
                    self.running = False
                    continue
                self.world.client_id = message.get("client_id")
                self.requested_chunks.clear()
                self.world.load_snapshot(message.get("world", {}), self.world.client_id)
                self.motion.clear()
                self._sync_root_from_server(list(self.world.player.get("position", [0, 0, 0])), recenter_tracking=True)
                self.yaw = float(self.world.player.get("rotation", [0, 0, 0])[1])
                self.world.connected = True
                self.status = "Connected"
                self._request_nearby_chunks()
                self._rebuild_terrain()
            elif kind == "snapshot":
                self.world.load_snapshot(message.get("world", {}), self.world.client_id)
                self._sync_root_from_server(list(self.world.player.get("position", self.position)), recenter_tracking=True)
                self._rebuild_terrain()
            elif kind == "event":
                event = message.get("event", "")
                revision = message.get("revision")
                data = message.get("data", {})
                motion_key = None
                previous_position = None
                if event in ("entity_state", "entity_moved"):
                    motion_key = f"entity:{data.get('entity_id')}"
                    current = self.world.entities.get(str(data.get("entity_id")))
                    previous_position = list(current.get("position", [0, 0, 0])) if current else None
                elif event == "player_state":
                    player_id = str(data.get("id", ""))
                    motion_key = f"player:{player_id}"
                    current = self.world.players.get(player_id)
                    previous_position = list(current.get("position", [0, 0, 0])) if current else None
                if not self.world.apply_event(event, data, revision):
                    self.connection.send({"type": "request_snapshot"})
                    self.status = "Resynchronizing world..."
                    continue
                if motion_key and previous_position is not None:
                    target_state = (self.world.entities.get(motion_key.split(":", 1)[1])
                                    if motion_key.startswith("entity:") else
                                    self.world.players.get(motion_key.split(":", 1)[1]))
                    if target_state:
                        self.motion[motion_key] = (previous_position,
                            list(target_state.get("position", previous_position)), time.monotonic())
                if event in ("terrain_chunk_created", "terrain_chunk_changed", "terrain_changed"):
                    self._rebuild_terrain()
                if event == "terrain_chunk_changed" and message.get("data", {}).get("key") not in self.world.chunks:
                    data = message.get("data", {})
                    self.connection.send({"type": "request_chunks", "chunks": [[data.get("chunk_x", 0), data.get("chunk_z", 0)]]})
                if event in ("player_state_corrected", "player_respawned"):
                    self._sync_root_from_server(
                        list(self.world.player.get("position", self.position)),
                        recenter_tracking=(event == "player_respawned"),
                    )
            elif kind == "terrain_chunks":
                received = message.get("chunks", {})
                self.world.chunks.update(received)
                self.requested_chunks.difference_update(received.keys())
                self._rebuild_terrain()
            elif kind == "connection_status":
                self.world.connected = bool(message.get("connected"))
                self.status = message.get("message", "Disconnected")
            elif kind == "error":
                self.status = message.get("message", "Server error")

    def _request_nearby_chunks(self):
        available = set(self.world.available_chunks)
        cx = math.floor((self.position[0] + 64.0) / 128.0)
        cz = math.floor((self.position[2] + 64.0) / 128.0)
        needed = []
        for dx in range(-1, 2):
            for dz in range(-1, 2):
                key = f"{cx+dx},{cz+dz}"
                if key in available and key not in self.world.chunks and key not in self.requested_chunks:
                    needed.append([cx+dx, cz+dz])
                    self.requested_chunks.add(key)
        if needed:
            self.connection.send({"type": "request_chunks", "chunks": needed})

    @staticmethod
    def _head_angles(orientation: list[float]) -> tuple[float, float]:
        x, y, z, w = orientation
        yaw = -math.atan2(2.0 * (w * y + x * z), 1.0 - 2.0 * (y * y + z * z))
        pitch_term = max(-1.0, min(1.0, 2.0 * (w * x - y * z)))
        pitch = math.asin(pitch_term)
        return yaw, pitch

    def _movement(self, dt: float, keys):
        speed = 7.6 if keys[pygame.K_LSHIFT] else 4.5
        xr_sample = self.openxr.latest() if self.openxr else {}
        tracked_head = xr_sample.get("head")
        if tracked_head:
            head_position = tracked_head["position"]
            head_yaw, self.pitch = self._head_angles(tracked_head["orientation"])
            if self.xr_origin is None:
                self.xr_origin = list(head_position)
                self.xr_origin_yaw = head_yaw
                self.xr_base_position = list(self.position)
                self.xr_base_yaw = self.yaw
            yaw_delta = math.atan2(math.sin(head_yaw - self.xr_origin_yaw),
                                  math.cos(head_yaw - self.xr_origin_yaw))
            self.yaw = self.xr_base_yaw + yaw_delta
            stick = xr_sample.get("move", [0.0, 0.0])
            forward = float(stick[1]) if len(stick) == 2 else 0.0
            strafe = float(stick[0]) if len(stick) == 2 else 0.0
            if math.hypot(forward, strafe) < 0.12:
                forward = (1.0 if keys[pygame.K_w] else 0.0) - (1.0 if keys[pygame.K_s] else 0.0)
                strafe = (1.0 if keys[pygame.K_d] else 0.0) - (1.0 if keys[pygame.K_a] else 0.0)
            length = math.hypot(forward, strafe)
            if length > 1.0:
                forward, strafe = forward / length, strafe / length
            if length > 0.12:
                dx = (math.sin(self.yaw)*forward + math.cos(self.yaw)*strafe) * speed * dt
                dz = (math.cos(self.yaw)*forward - math.sin(self.yaw)*strafe) * speed * dt
                self.xr_base_position[0] += dx
                self.xr_base_position[2] += dz
            local_dx = head_position[0] - self.xr_origin[0]
            local_forward = -(head_position[2] - self.xr_origin[2])
            c, sn = math.cos(self.xr_base_yaw), math.sin(self.xr_base_yaw)
            world_dx = local_dx*c + local_forward*sn
            world_dz = -local_dx*sn + local_forward*c
            self.position[0] = self.xr_base_position[0] + world_dx
            self.position[2] = self.xr_base_position[2] + world_dz
        else:
            forward = (1.0 if keys[pygame.K_w] else 0.0) - (1.0 if keys[pygame.K_s] else 0.0)
            strafe = (1.0 if keys[pygame.K_d] else 0.0) - (1.0 if keys[pygame.K_a] else 0.0)
            length = math.hypot(forward, strafe)
            if length > 0:
                forward, strafe = forward/length, strafe/length
                dx = (math.sin(self.yaw)*forward + math.cos(self.yaw)*strafe) * speed * dt
                dz = (math.cos(self.yaw)*forward - math.sin(self.yaw)*strafe) * speed * dt
                self.position[0] += dx
                self.position[2] += dz
        ground = self.world.terrain_height(self.position[0], self.position[2])
        if keys[pygame.K_SPACE] and self.on_ground:
            self.vertical_velocity = 5.0
            self.on_ground = False
        if not self.on_ground:
            self.vertical_velocity -= 14.0 * dt
            self.position[1] += self.vertical_velocity * dt
            if self.position[1] <= ground:
                self.position[1] = ground
                self.vertical_velocity = 0.0
                self.on_ground = True
        else:
            self.position[1] = ground
        if time.monotonic() - self.last_pose_send >= 1.0/15.0 and self.world.connected:
            self.connection.send({"type": "player_state", "position": self.position,
                                  "rotation": [0.0, self.yaw, 0.0]})
            self.last_pose_send = time.monotonic()
        self._request_nearby_chunks()

    def _handle_openxr_buttons(self):
        if not self.openxr:
            return
        buttons = self.openxr.latest().get("buttons", {})
        actions = {
            "attack": self._attack,
            "use_item": self._use_potion,
            "fire_spell": lambda: self._cast_spell("fire_bolt"),
            "heal_spell": lambda: self._cast_spell("heal"),
        }
        for name, callback in actions.items():
            pressed = bool(buttons.get(name, False))
            if pressed and not self.xr_button_state.get(name, False):
                callback()
            self.xr_button_state[name] = pressed

    def _attack(self):
        entity_id = self.world.player.get("entity_id")
        if entity_id is None:
            self.status = "Ask the DM to assign your character before combat."
            return
        entity = self.world.entities.get(str(entity_id), {})
        inventory = entity.get("inventory", [])
        weapon = entity.get("equipped_weapon")
        if weapon not in inventory:
            weapon = next((item for item in inventory
                           if self.world.definitions["items"].get(item, {}).get("type") == "weapon"), None)
        if not weapon:
            self.status = "Your character has no weapon."
            return
        reach = float(self.world.definitions["items"].get(weapon, {}).get("range", 2.0))
        forward = (math.sin(self.yaw), math.cos(self.yaw))
        candidates = []
        for candidate in self.world.entities.values():
            if (not candidate.get("alive", True) or candidate.get("team") != "hostile"
                    or str(candidate.get("id")) == str(entity_id)):
                continue
            target_position = candidate.get("position", [0, 0, 0])
            dx, dz = target_position[0] - self.position[0], target_position[2] - self.position[2]
            distance = math.dist(self.position, target_position)
            horizontal = math.hypot(dx, dz)
            facing = ((dx * forward[0] + dz * forward[1]) / horizontal) if horizontal > 1e-5 else 1.0
            if distance <= reach and facing > 0.35:
                candidates.append((facing, distance, candidate))
        if not candidates:
            self.status = "No hostile target in front and within weapon range."
            return
        target = max(candidates, key=lambda entry: (entry[0], -entry[1]))[2]
        self.connection.send({"type": "player_attack", "target_id": target["id"], "item_id": weapon})
        self.status = f"Attacking {target.get('name', 'target')}..."

    def _use_potion(self):
        entity_id = self.world.player.get("entity_id")
        entity = self.world.entities.get(str(entity_id), {}) if entity_id is not None else {}
        potion = next((item for item in entity.get("inventory", [])
                       if self.world.definitions["items"].get(item, {}).get("heal", 0) > 0), None)
        if potion:
            self.connection.send({"type": "use_item", "item_id": potion})
        else:
            self.status = "No healing item in your inventory."

    def _cast_spell(self, spell_id: str):
        entity_id = self.world.player.get("entity_id")
        if entity_id is None:
            self.status = "Ask the DM to assign your character before casting spells."
            return
        candidates = [e for e in self.world.entities.values()
                      if e.get("alive", True) and e.get("team") == "hostile"
                      and math.dist(self.position, e.get("position", [0,0,0])) <=
                      float(self.world.definitions["spells"].get(spell_id, {}).get("range", 24))]
        target = min(candidates, key=lambda e: math.dist(self.position, e["position"])) if candidates else None
        message = {"type": "cast_spell", "caster_id": entity_id, "spell_id": spell_id}
        if spell_id == "heal":
            message["target_id"] = entity_id
        elif target:
            message["target_id"] = target["id"]
        self.connection.send(message)

    def _interpolated_position(self, key: str, target: list[float]) -> list[float]:
        motion = self.motion.get(key)
        if not motion:
            return list(target)
        start, end, started = motion
        blend = min(1.0, max(0.0, (time.monotonic() - started) / 0.10))
        if blend >= 1.0:
            self.motion.pop(key, None)
        return [start[i] + (end[i] - start[i]) * blend for i in range(3)]

    def _draw_entity(self, entity: dict[str, Any], color, scale: float = 1.0):
        position = entity.get("position", [0,0,0])
        glPushMatrix()
        glTranslatef(*position)
        glRotatef(-math.degrees(float(entity.get("rotation", [0,0,0])[1])), 0, 1, 0)
        scale = max(0.1, min(5.0, scale))
        glScalef(scale, scale, scale)
        glColor3f(*color)
        glPushMatrix()
        glTranslatef(0, 1.48, 0)
        gluSphere(self.quadric, 0.22, 12, 10)
        glPopMatrix()
        glPushMatrix()
        glTranslatef(0, 0.25, 0)
        glRotatef(-90, 1, 0, 0)
        gluCylinder(self.quadric, 0.28, 0.20, 1.05, 10, 1)
        glPopMatrix()
        glPopMatrix()

    def _draw_hud(self):
        health = max(0.0, min(1.0, float(self.world.player.get("health", 100)) /
                                max(1.0, float(self.world.player.get("max_health", 100)))))
        glMatrixMode(GL_PROJECTION)
        glPushMatrix()
        glLoadIdentity()
        glOrtho(0, 1280, 720, 0, -1, 1)
        glMatrixMode(GL_MODELVIEW)
        glPushMatrix()
        glLoadIdentity()
        glDisable(GL_DEPTH_TEST)
        glDisable(GL_LIGHTING)
        glLineWidth(2.0)
        glColor3f(1.0, 1.0, 1.0)
        glBegin(GL_LINES)
        glVertex2f(632, 360); glVertex2f(648, 360)
        glVertex2f(640, 352); glVertex2f(640, 368)
        glEnd()
        glColor3f(0.20, 0.08, 0.08)
        glBegin(GL_QUADS)
        glVertex2f(24, 680); glVertex2f(284, 680)
        glVertex2f(284, 698); glVertex2f(24, 698)
        glEnd()
        glColor3f(0.18, 0.78, 0.30)
        glBegin(GL_QUADS)
        glVertex2f(26, 682); glVertex2f(26 + 256 * health, 682)
        glVertex2f(26 + 256 * health, 696); glVertex2f(26, 696)
        glEnd()
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_LIGHTING)
        glPopMatrix()
        glMatrixMode(GL_PROJECTION)
        glPopMatrix()
        glMatrixMode(GL_MODELVIEW)

    def _render(self):
        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        glMatrixMode(GL_MODELVIEW)
        glLoadIdentity()
        eye = (self.position[0], self.position[1] + 1.62, self.position[2])
        direction = (math.sin(self.yaw)*math.cos(self.pitch),
                     math.sin(self.pitch),
                     math.cos(self.yaw)*math.cos(self.pitch))
        gluLookAt(*eye, eye[0]+direction[0], eye[1]+direction[1],
                  eye[2]+direction[2], 0, 1, 0)
        glDisable(GL_LIGHTING)
        for display_list in self.terrain_lists.values():
            glCallList(display_list)
        glEnable(GL_LIGHTING)
        for entity in self.world.entities.values():
            if not entity.get("alive", True):
                continue
            definition = self.world.definitions["creatures"].get(entity.get("definition_id"), {})
            visual = definition.get("visual", {})
            team = entity.get("team", definition.get("team", "neutral"))
            color_hex = visual.get("color", "")
            if isinstance(color_hex, str) and len(color_hex) == 7 and color_hex.startswith("#"):
                try:
                    color = tuple(int(color_hex[i:i+2], 16)/255 for i in (1,3,5))
                except ValueError:
                    color = (0.75, 0.72, 0.62)
            else:
                color = {"hostile": (0.72,0.18,0.15), "friendly": (0.2,0.45,0.85)}.get(team, (0.7,0.7,0.7))
            smooth = dict(entity)
            smooth["position"] = self._interpolated_position(f"entity:{entity['id']}", entity.get("position", [0,0,0]))
            self._draw_entity(smooth, color, float(visual.get("scale", 1.0)))
        for player_id, player in self.world.players.items():
            if player_id == self.world.client_id:
                continue
            smooth = dict(player)
            smooth["position"] = self._interpolated_position(f"player:{player_id}", player.get("position", [0,0,0]))
            self._draw_entity(smooth, (0.2,0.65,0.95))
        if self.openxr and self.xr_origin is not None and self.xr_base_position is not None:
            for index, hand in enumerate(self.openxr.latest().get("hands", [])):
                if not hand:
                    continue
                hp = hand["position"]
                local_dx = hp[0] - self.xr_origin[0]
                local_forward = -(hp[2] - self.xr_origin[2])
                c, sn = math.cos(self.xr_base_yaw), math.sin(self.xr_base_yaw)
                world_dx = local_dx*c + local_forward*sn
                world_dz = -local_dx*sn + local_forward*c
                world_hand = [
                    self.xr_base_position[0] + world_dx,
                    self.position[1] + hp[1],
                    self.xr_base_position[2] + world_dz,
                ]
                glPushMatrix()
                glTranslatef(*world_hand)
                glColor3f(0.25, 0.72, 0.95) if index == 0 else glColor3f(0.95, 0.68, 0.25)
                gluSphere(self.quadric, 0.075, 10, 8)
                glPopMatrix()
        self._draw_hud()
        pygame.display.flip()

    def run(self):
        clock = pygame.time.Clock()
        try:
            while self.running:
                dt = min(0.05, clock.tick(90)/1000.0)
                self._handle_network()
                self._handle_openxr_buttons()
                for event in pygame.event.get():
                    if event.type == QUIT:
                        self.running = False
                    elif event.type == MOUSEMOTION and not self.openxr:
                        dx, dy = event.rel
                        self.yaw += dx * 0.0025
                        self.pitch = max(-1.35, min(1.35, self.pitch - dy * 0.0025))
                    elif event.type == MOUSEBUTTONDOWN and event.button == 1:
                        self._attack()
                    elif event.type == KEYDOWN:
                        if event.key == pygame.K_ESCAPE:
                            self.running = False
                        elif event.key == pygame.K_r and self.world.knocked_out:
                            self.connection.send({"type": "player_respawn"})
                        elif event.key == pygame.K_q:
                            self._use_potion()
                        elif event.key == pygame.K_1:
                            self._cast_spell("fire_bolt")
                        elif event.key == pygame.K_2:
                            self._cast_spell("heal")
                        elif event.key == pygame.K_RETURN:
                            self.connection.send({"type": "chat", "text": "Hello!"})
                if self.world.connected and not self.world.knocked_out:
                    self._movement(dt, pygame.key.get_pressed())
                xr_status = f" | {self.openxr.status}" if self.openxr else ""
                pygame.display.set_caption(
                    f"Dungeon Adventure | {self.status}{xr_status} | HP {self.world.player.get('health', 100)}"
                )
                self._render()
        finally:
            self.connection.close()
            if self.openxr:
                self.openxr.close()
            for display_list in self.terrain_lists.values():
                glDeleteLists(display_list, 1)
            if self.quadric:
                gluDeleteQuadric(self.quadric)
            pygame.quit()


def main():
    parser = argparse.ArgumentParser(description="Dungeon Adventure player client (desktop preview)")
    parser.add_argument("--server", default=os.getenv("DND_SERVER_URL", DEFAULT_SERVER))
    parser.add_argument("--name", default=os.getenv("DND_PLAYER_NAME", "Adventurer"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--openxr", action="store_true",
                       help="Use OpenXR tracking with the desktop preview")
    modes.add_argument("--immersive", action="store_true",
                       help="Run the native stereo OpenXR headset client")
    args = parser.parse_args()
    if args.immersive:
        from openxr_immersive import OpenXRImmersiveClient
        OpenXRImmersiveClient(args.server, args.name).run()
    else:
        VRPreview(args.server, args.name, use_openxr=args.openxr).run()


if __name__ == "__main__":
    main()
