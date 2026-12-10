from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pygame
from pygame.locals import DOUBLEBUF, OPENGL, QUIT, KEYDOWN, MOUSEBUTTONDOWN, MOUSEBUTTONUP, MOUSEMOTION
from OpenGL.GL import *
from OpenGL.GLU import gluPerspective, gluLookAt, gluSphere, gluNewQuadric, gluDeleteQuadric, gluCylinder
from network_client import NetworkClient


APP_TITLE = "Dungeon Master Studio"
WIDTH, HEIGHT = 1440, 900
PANEL_WIDTH = 260
GRID_SIZE = 65
GRID_SPACING = 2.0
WORLD_DIR = Path("worlds")
SAVE_FILE = WORLD_DIR / "campaign_world.json"


class Entity:
    def __init__(self, entity_id: int, kind: str, position: tuple[float, float, float]):
        self.id = entity_id
        self.kind = kind
        self.position = list(position)
        self.health = 100
        self.ai = "defensive"
        self.direct_control = False
        self.visual = {}


class World:
    def __init__(self):
        self.heights = np.zeros((GRID_SIZE, GRID_SIZE), dtype=np.float32)
        self.entities: list[Entity] = []
        self.next_id = 1

    def spawn(self, kind: str, position: tuple[float, float, float]):
        entity = Entity(self.next_id, kind, position)
        self.next_id += 1
        self.entities.append(entity)
        return entity

    def save(self, path: Path):
        heights = np.asarray(self.heights, dtype=np.float32)
        if heights.shape != (GRID_SIZE, GRID_SIZE) or not np.isfinite(heights).all():
            raise ValueError("Cannot save invalid terrain data")
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": 1,
            "terrain": {
                "size": GRID_SIZE,
                "spacing": GRID_SPACING,
                "heights": heights.tolist(),
            },
            "entities": [
                {
                    "id": e.id, "kind": e.kind, "position": e.position,
                    "health": e.health, "ai": e.ai,
                    "direct_control": e.direct_control, "visual": e.visual,
                }
                for e in self.entities
            ],
            "next_entity_id": self.next_id,
        }
        temporary_path = path.with_name(path.name + ".tmp")
        temporary_path.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
        temporary_path.replace(path)

    def load(self, path: Path):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("format_version") != 1:
            raise ValueError("Unsupported or invalid world file")
        terrain = payload.get("terrain")
        if not isinstance(terrain, dict):
            raise ValueError("World file is missing terrain data")
        try:
            heights = np.asarray(terrain["heights"], dtype=np.float32)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("World terrain data is invalid") from exc
        if (heights.shape != (GRID_SIZE, GRID_SIZE) or not np.isfinite(heights).all()
                or np.max(np.abs(heights)) > 100_000):
            raise ValueError("World terrain dimensions or values are invalid")

        loaded_entities = []
        raw_entities = payload.get("entities", [])
        if not isinstance(raw_entities, list):
            raise ValueError("World entities must be an array")
        seen_ids = set()
        for item in raw_entities:
            if not isinstance(item, dict):
                raise ValueError("World contains an invalid entity")
            try:
                entity_id = int(item["id"])
                position = np.asarray(item["position"], dtype=np.float64)
                health = int(item.get("health", 100))
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError("World contains an invalid entity") from exc
            if (entity_id <= 0 or entity_id in seen_ids or position.shape != (3,)
                    or not np.isfinite(position).all() or np.max(np.abs(position)) > 1_000_000
                    or health < 0):
                raise ValueError("World contains an invalid entity")
            seen_ids.add(entity_id)
            e = Entity(entity_id, str(item.get("kind", "entity"))[:64],
                       tuple(float(value) for value in position))
            e.health = health
            e.ai = str(item.get("ai", "defensive"))[:32]
            e.direct_control = bool(item.get("direct_control", False))
            visual = item.get("visual", {})
            e.visual = dict(visual) if isinstance(visual, dict) else {}
            loaded_entities.append(e)
        try:
            next_id = int(payload.get("next_entity_id", max(seen_ids, default=0) + 1))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("World next entity ID is invalid") from exc
        if next_id <= 0:
            raise ValueError("World next entity ID is invalid")

        # Commit only after the entire file has passed validation.
        self.heights = heights
        self.entities = loaded_entities
        self.next_id = max(next_id, max(seen_ids, default=0) + 1)


class Camera:
    def __init__(self):
        self.position = np.array([0.0, 19.0, 28.0], dtype=np.float32)
        self.yaw = 0.0
        self.pitch = -0.48
        self.speed = 18.0
        self.sensitivity = 0.003

    def forward(self):
        cp = math.cos(self.pitch)
        return np.array([-math.sin(self.yaw) * cp, math.sin(self.pitch), -math.cos(self.yaw) * cp], dtype=np.float32)

    def right(self):
        return np.array([math.cos(self.yaw), 0.0, -math.sin(self.yaw)], dtype=np.float32)

    def update(self, keys, dt):
        direction = np.zeros(3, dtype=np.float32)
        f = self.forward()
        flat_f = np.array([f[0], 0.0, f[2]], dtype=np.float32)
        if np.linalg.norm(flat_f) > 0:
            flat_f /= np.linalg.norm(flat_f)
        r = self.right()
        if keys[pygame.K_w]: direction += flat_f
        if keys[pygame.K_s]: direction -= flat_f
        if keys[pygame.K_d]: direction += r
        if keys[pygame.K_a]: direction -= r
        if keys[pygame.K_e]: direction[1] += 1
        if keys[pygame.K_q]: direction[1] -= 1
        n = np.linalg.norm(direction)
        if n > 0:
            self.position += direction / n * self.speed * dt

    def apply(self):
        target = self.position + self.forward()
        gluLookAt(
            float(self.position[0]), float(self.position[1]), float(self.position[2]),
            float(target[0]), float(target[1]), float(target[2]),
            0.0, 1.0, 0.0,
        )


class Studio:
    def __init__(self):
        pygame.init()
        pygame.display.set_caption(APP_TITLE)
        self.screen = pygame.display.set_mode((WIDTH, HEIGHT), DOUBLEBUF | OPENGL)
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont("segoeui", 18)
        self.small_font = pygame.font.SysFont("segoeui", 14)
        self.world = World()
        try:
            if SAVE_FILE.exists():
                self.world.load(SAVE_FILE)
                self.status = f"Loaded local campaign: {SAVE_FILE}"
            else:
                self.status = "New local campaign — sculpt the landscape or spawn an entity."
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self.status = f"Local save could not be loaded: {exc}"
        self.selected_entity_id = None
        self.terrain_chunks = {}
        self.available_chunks = {"0,0"}
        self.requested_chunks = set()
        self.last_chunk_center = None
        self.server_players = {}
        self.player_assign_index = 0
        self.net = NetworkClient.from_environment()
        self.network_label = "Offline editor"
        if self.net:
            self.net.start()
            self.network_label = "Connecting to campaign server..."
        self.undo_stack = []
        self.redo_stack = []
        self.camera = Camera()
        self.tool = "raise"
        self.brush_radius = 5.0
        self.brush_strength = 1.5
        self.mouse_look = False
        self.running = True
        self.ui_surface = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        self.ui_texture = 0
        self.ui_texture_ready = False
        self.entity_quadric = None
        self.terrain_display_list = 0
        self._setup_gl()
        self.ui_texture = glGenTextures(1)
        self.entity_quadric = gluNewQuadric()
        self._rebuild_terrain()

    def _setup_gl(self):
        glViewport(0, 0, WIDTH, HEIGHT)
        glMatrixMode(GL_PROJECTION)
        glLoadIdentity()
        gluPerspective(68.0, WIDTH / HEIGHT, 0.1, 1800.0)
        glMatrixMode(GL_MODELVIEW)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_CULL_FACE)
        glCullFace(GL_BACK)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        glEnable(GL_FOG)
        glFogi(GL_FOG_MODE, GL_EXP2)
        glFogfv(GL_FOG_COLOR, [0.055, 0.075, 0.085, 1.0])
        glFogf(GL_FOG_DENSITY, 0.0035)
        glHint(GL_PERSPECTIVE_CORRECTION_HINT, GL_NICEST)
        glEnable(GL_LIGHTING)
        glEnable(GL_COLOR_MATERIAL)
        glColorMaterial(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE)
        glEnable(GL_LIGHT0)
        glLightfv(GL_LIGHT0, GL_POSITION, [0.35, 1.0, 0.25, 0.0])
        glLightfv(GL_LIGHT0, GL_DIFFUSE, [0.95, 0.92, 0.82, 1.0])
        glLightfv(GL_LIGHT0, GL_AMBIENT, [0.34, 0.38, 0.42, 1.0])
        glClearColor(0.055, 0.075, 0.085, 1.0)

    def _terrain_vertex(self, x: int, z: int):
        half = (GRID_SIZE - 1) * GRID_SPACING * 0.5
        return (x * GRID_SPACING - half, float(self.world.heights[z, x]), z * GRID_SPACING - half)

    def _rebuild_terrain(self):
        """Compile static heightfield geometry once; rebuild only when terrain changes."""
        if self.terrain_display_list:
            glDeleteLists(self.terrain_display_list, 1)
        display_list = glGenLists(1)
        if not display_list:
            self.terrain_display_list = 0
            return

        self.terrain_display_list = display_list
        glNewList(display_list, GL_COMPILE)
        half = (GRID_SIZE - 1) * GRID_SPACING * 0.5

        def emit_heightfield(heights, origin_x, origin_z, color):
            glColor3f(*color)
            glBegin(GL_TRIANGLES)
            for z in range(GRID_SIZE - 1):
                for x in range(GRID_SIZE - 1):
                    p00 = (origin_x + x * GRID_SPACING, float(heights[z, x]),
                           origin_z + z * GRID_SPACING)
                    p10 = (origin_x + (x + 1) * GRID_SPACING, float(heights[z, x + 1]),
                           origin_z + z * GRID_SPACING)
                    p01 = (origin_x + x * GRID_SPACING, float(heights[z + 1, x]),
                           origin_z + (z + 1) * GRID_SPACING)
                    p11 = (origin_x + (x + 1) * GRID_SPACING, float(heights[z + 1, x + 1]),
                           origin_z + (z + 1) * GRID_SPACING)
                    for tri in ((p00, p01, p10), (p10, p01, p11)):
                        a, b, c = [np.asarray(vertex, dtype=np.float32) for vertex in tri]
                        normal = np.cross(b - a, c - a)
                        length = np.linalg.norm(normal)
                        if length > 0:
                            normal /= length
                        if normal[1] < 0:
                            normal = -normal
                        glNormal3f(float(normal[0]), float(normal[1]), float(normal[2]))
                        for vertex in tri:
                            glVertex3f(*vertex)
            glEnd()

        emit_heightfield(self.world.heights, -half, -half, (0.36, 0.43, 0.29))

        glDisable(GL_LIGHTING)
        glColor4f(0.12, 0.18, 0.13, 0.22)
        glBegin(GL_LINES)
        for i in range(GRID_SIZE):
            x = i * GRID_SPACING - half
            glVertex3f(x, 0.025, -half)
            glVertex3f(x, 0.025, half)
            z = i * GRID_SPACING - half
            glVertex3f(-half, 0.025, z)
            glVertex3f(half, 0.025, z)
        glEnd()

        for key, chunk in self.terrain_chunks.items():
            heights = np.asarray(chunk.get("heights", []), dtype=np.float32)
            if heights.shape != (GRID_SIZE, GRID_SIZE):
                continue
            try:
                cx, cz = map(int, key.split(","))
            except (TypeError, ValueError):
                continue
            origin_x = -half + cx * (GRID_SIZE - 1) * GRID_SPACING
            origin_z = -half + cz * (GRID_SIZE - 1) * GRID_SPACING
            emit_heightfield(heights, origin_x, origin_z, (0.34, 0.41, 0.28))
        glEnable(GL_LIGHTING)
        glEndList()

    def _draw_terrain(self):
        if self.terrain_display_list:
            glCallList(self.terrain_display_list)

    def _draw_entities(self):
        quad = self.entity_quadric
        if quad is None:
            return
        selected_id = self.selected_entity_id
        for entity in self.world.entities:
            glPushMatrix()
            glTranslatef(*entity.position)
            visual = getattr(entity, "visual", {})
            scale = max(0.05, min(20.0, float(visual.get("scale", 1.0))))
            glScalef(scale, scale, scale)
            is_dummy = "dummy" in entity.kind.lower()
            is_goblin = "goblin" in entity.kind.lower()
            is_guard = "guard" in entity.kind.lower()
            if is_dummy:
                body = (0.58, 0.34, 0.16)
            elif is_goblin:
                body = (0.20, 0.58, 0.23)
            elif is_guard:
                body = (0.30, 0.43, 0.68)
            else:
                body = (0.52, 0.48, 0.62)
            color_code = str(visual.get("color", ""))
            if len(color_code) == 7 and color_code.startswith("#"):
                try:
                    body = tuple(int(color_code[i:i + 2], 16) / 255.0 for i in (1, 3, 5))
                except ValueError:
                    pass

            if is_dummy:
                glColor3f(*body)
                glPushMatrix()
                glTranslatef(0, 0.9, 0)
                glScalef(0.16, 0.95, 0.16)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
                glPushMatrix()
                glTranslatef(0, 1.15, 0)
                glScalef(0.85, 0.12, 0.14)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
                glColor3f(0.28, 0.20, 0.14)
                glPushMatrix()
                glTranslatef(0, 0.12, 0)
                glScalef(0.24, 0.12, 0.24)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
            else:
                # Procedural low-poly humanoid proxy: torso, head, arms and legs.
                glColor3f(*body)
                glPushMatrix()
                glTranslatef(0, 0.88, 0)
                glScalef(0.38 if not is_goblin else 0.31, 0.52, 0.24)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
                glPushMatrix()
                glTranslatef(0, 1.58 if not is_goblin else 1.43, 0)
                glScalef(0.27 if not is_goblin else 0.25, 0.31, 0.25)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
                # Arms and legs use tapered OpenGL cylinders.
                glColor3f(*(tuple(min(1.0, c * 0.78) for c in body)))
                for x in (-0.48, 0.48):
                    glPushMatrix()
                    glTranslatef(x, 0.48, 0)
                    glRotatef(-90, 1, 0, 0)
                    gluCylinder(quad, 0.105, 0.085, 0.62, 8, 1)
                    glPopMatrix()
                for x in (-0.19, 0.19):
                    glPushMatrix()
                    glTranslatef(x, 0.05, 0)
                    glRotatef(-90, 1, 0, 0)
                    gluCylinder(quad, 0.13, 0.10, 0.55, 8, 1)
                    glPopMatrix()
                glColor3f(0.12, 0.10, 0.08)
                glPushMatrix()
                glTranslatef(0, 0.02, 0.08)
                glScalef(0.32, 0.10, 0.42)
                gluSphere(quad, 1.0, 8, 6)
                glPopMatrix()
                if is_guard:
                    glColor3f(0.68, 0.70, 0.74)
                    glPushMatrix()
                    glTranslatef(0, 1.83, 0)
                    glScalef(0.30, 0.10, 0.29)
                    gluSphere(quad, 1.0, 10, 6)
                    glPopMatrix()

            if entity.id == selected_id:
                glDisable(GL_LIGHTING)
                glColor3f(1.0, 0.82, 0.18)
                glPushMatrix()
                glTranslatef(0, 0.95, 0)
                glScalef(0.72, 1.0, 0.72)
                gluSphere(quad, 1.0, 12, 8)
                glPopMatrix()
                glEnable(GL_LIGHTING)
            glPopMatrix()

    def _draw_ui(self):
        s = self.ui_surface
        s.fill((0, 0, 0, 0))
        pygame.draw.rect(s, (19, 25, 32, 238), (14, 14, 440, 54), border_radius=8)
        self._text(s, "DUNGEON MASTER STUDIO", 30, 27, self.font, (238, 242, 248))
        self._text(s, self.network_label, 270, 32, self.small_font, (137, 205, 168) if self.net else (137, 165, 188))

        pygame.draw.rect(s, (20, 27, 35, 238), (14, 82, PANEL_WIDTH, 690), border_radius=8)
        self._text(s, "WORLD TOOLS", 30, 98, self.font, (225, 232, 240))
        labels = [("1", "Raise terrain", "raise"), ("2", "Lower terrain", "lower"),
                  ("3", "Smooth terrain", "smooth"), ("4", "Flatten terrain", "flatten")]
        for i, (key, label, mode) in enumerate(labels):
            rect = pygame.Rect(28, 138 + i * 46, 228, 38)
            active = self.tool == mode
            pygame.draw.rect(s, (66, 100, 78) if active else (42, 52, 63), rect, border_radius=5)
            self._text(s, f"{key}   {label}", rect.x + 12, rect.y + 8, self.small_font, (245, 247, 250))
        self._text(s, f"Brush radius: {self.brush_radius:.1f}  ([ / ])", 30, 342, self.small_font, (205, 215, 225))
        self._text(s, f"Brush strength: {self.brush_strength:.1f}  (- / +)", 30, 370, self.small_font, (205, 215, 225))
        self._text(s, "ENTITIES", 30, 420, self.font, (225, 232, 240))
        for i, label in enumerate(("Spawn Goblin", "Spawn Guard", "Spawn Training Dummy")):
            rect = pygame.Rect(28, 458 + i * 43, 228, 35)
            pygame.draw.rect(s, (48, 59, 72), rect, border_radius=5)
            self._text(s, label, rect.x + 12, rect.y + 7, self.small_font, (245, 247, 250))
        self._text(s, f"Entities: {len(self.world.entities)}", 30, 602, self.small_font, (165, 187, 202))
        self._text(s, f"Selected: {self.selected_entity_id if self.selected_entity_id is not None else 'None'}  (Tab)", 30, 628, self.small_font, (205, 215, 225))
        self._text(s, "Delete despawn  F possess  R release  G cycle AI  P assign", 30, 650, self.small_font, (165, 187, 202))
        self._text(s, "Arrows move selected  PgUp/PgDn height", 30, 672, self.small_font, (165, 187, 202))
        self._text(s, f"Players: {len(self.server_players)} (P assign)  N chunk  C content workshop", 30, 694, self.small_font, (165, 187, 202))

        pygame.draw.rect(s, (18, 24, 31, 225), (14, HEIGHT - 52, WIDTH - 28, 38), border_radius=6)
        self._text(s, self.status, 28, HEIGHT - 43, self.small_font, (224, 231, 238))
        self._text(s, "WASD move  Q/E altitude  RMB look  Wheel speed  Ctrl+Z undo  Ctrl+Y redo  F5 save  F9 load",
                   480, 29, self.small_font, (225, 231, 240))

        # Upload the 2D editor UI as an OpenGL texture over the 3D viewport.
        data = pygame.image.tostring(s, "RGBA", True)
        glDisable(GL_DEPTH_TEST)
        glDisable(GL_LIGHTING)
        glMatrixMode(GL_PROJECTION); glPushMatrix(); glLoadIdentity()
        glOrtho(0, WIDTH, HEIGHT, 0, -1, 1)
        glMatrixMode(GL_MODELVIEW); glPushMatrix(); glLoadIdentity()
        glBindTexture(GL_TEXTURE_2D, self.ui_texture)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
        glEnable(GL_TEXTURE_2D)
        if self.ui_texture_ready:
            glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, WIDTH, HEIGHT, GL_RGBA, GL_UNSIGNED_BYTE, data)
        else:
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, WIDTH, HEIGHT, 0, GL_RGBA, GL_UNSIGNED_BYTE, data)
            self.ui_texture_ready = True
        glColor4f(1, 1, 1, 1)
        glBegin(GL_QUADS)
        glTexCoord2f(0, 1); glVertex2f(0, 0)
        glTexCoord2f(1, 1); glVertex2f(WIDTH, 0)
        glTexCoord2f(1, 0); glVertex2f(WIDTH, HEIGHT)
        glTexCoord2f(0, 0); glVertex2f(0, HEIGHT)
        glEnd()
        glDisable(GL_TEXTURE_2D)
        glPopMatrix()
        glMatrixMode(GL_PROJECTION); glPopMatrix()
        glMatrixMode(GL_MODELVIEW)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_LIGHTING)

    @staticmethod
    def _text(surface, text, x, y, font, color):
        surface.blit(font.render(text, True, color), (x, y))

    def _ray_ground(self, mx: int, my: int):
        # March the view ray against the actual heightmap, rather than a flat y=0 plane.
        nx = (2.0 * mx / WIDTH - 1.0) * math.tan(math.radians(68.0) / 2.0) * WIDTH / HEIGHT
        ny = (1.0 - 2.0 * my / HEIGHT) * math.tan(math.radians(68.0) / 2.0)
        forward = self.camera.forward()
        right = self.camera.right()
        up = np.cross(right, forward)
        direction = forward + nx * right + ny * up
        direction /= max(float(np.linalg.norm(direction)), 1e-8)
        half = (GRID_SIZE - 1) * GRID_SPACING * 0.5

        chunk_width = (GRID_SIZE - 1) * GRID_SPACING
        chunk_arrays = {"0,0": self.world.heights}
        for key, chunk in self.terrain_chunks.items():
            candidate = np.asarray(chunk.get("heights", []), dtype=np.float32)
            if candidate.shape == (GRID_SIZE, GRID_SIZE):
                chunk_arrays[key] = candidate

        def terrain_height(wx: float, wz: float):
            chunk_x = math.floor((wx + half) / chunk_width)
            chunk_z = math.floor((wz + half) / chunk_width)
            heights = chunk_arrays.get(f"{chunk_x},{chunk_z}")
            if heights is None:
                return None
            origin_x = -half + chunk_x * chunk_width
            origin_z = -half + chunk_z * chunk_width
            gx = (wx - origin_x) / GRID_SPACING
            gz = (wz - origin_z) / GRID_SPACING
            if gx < 0 or gz < 0 or gx > GRID_SIZE - 1 or gz > GRID_SIZE - 1:
                return None
            x0, z0 = min(int(gx), GRID_SIZE - 2), min(int(gz), GRID_SIZE - 2)
            tx, tz = gx - x0, gz - z0
            h00, h10 = float(heights[z0, x0]), float(heights[z0, x0 + 1])
            h01, h11 = float(heights[z0 + 1, x0]), float(heights[z0 + 1, x0 + 1])
            return ((1 - tx) * (1 - tz) * h00 + tx * (1 - tz) * h10
                    + (1 - tx) * tz * h01 + tx * tz * h11)

        # A one-metre step is fine for this low-resolution sculpting grid. Once a
        # crossing is found, binary-search it to return a stable brush location.
        previous_t = 0.0
        previous_delta = None
        max_distance = 1800.0
        steps = int(max_distance / 1.0)
        for step_index in range(1, steps + 1):
            t = float(step_index)
            point = self.camera.position + direction * t
            height = terrain_height(float(point[0]), float(point[2]))
            if height is None:
                previous_delta = None
                continue
            delta = float(point[1]) - height
            if previous_delta is not None and previous_delta > 0.0 and delta <= 0.0:
                low, high = previous_t, t
                for _ in range(14):
                    mid = (low + high) * 0.5
                    sample = self.camera.position + direction * mid
                    sample_height = terrain_height(float(sample[0]), float(sample[2]))
                    if sample_height is not None and float(sample[1]) > sample_height:
                        low = mid
                    else:
                        high = mid
                hit = self.camera.position + direction * high
                hit[1] = terrain_height(float(hit[0]), float(hit[2]))
                return hit
            previous_t = t
            previous_delta = delta
        return None

    def _chunk_heights(self, chunk_key):
        if chunk_key == "0,0":
            return self.world.heights
        chunk = self.terrain_chunks.get(chunk_key)
        if not chunk:
            return None
        return np.asarray(chunk["heights"], dtype=np.float32)

    def _sync_chunk_edges(self, chunk_key):
        chunk_x, chunk_z = map(int, chunk_key.split(","))
        current = self._chunk_heights(chunk_key)
        if current is None:
            return set()
        changed = set()
        neighbors = (
            (f"{chunk_x - 1},{chunk_z}", "east", "west"),
            (f"{chunk_x + 1},{chunk_z}", "west", "east"),
            (f"{chunk_x},{chunk_z - 1}", "south", "north"),
            (f"{chunk_x},{chunk_z + 1}", "north", "south"),
        )
        for neighbor_key, neighbor_edge, current_edge in neighbors:
            other = self._chunk_heights(neighbor_key)
            if other is None:
                continue
            if current_edge == "west":
                other[:, 64] = current[:, 0]
            elif current_edge == "east":
                other[:, 0] = current[:, 64]
            elif current_edge == "north":
                other[64, :] = current[0, :]
            elif current_edge == "south":
                other[0, :] = current[64, :]
            if neighbor_key == "0,0":
                self.world.heights = other
            else:
                self.terrain_chunks[neighbor_key]["heights"] = other.tolist()
            changed.add(neighbor_key)
        return changed

    def _set_chunk_heights(self, chunk_key, heights):
        if chunk_key == "0,0":
            self.world.heights = heights
        elif chunk_key in self.terrain_chunks:
            self.terrain_chunks[chunk_key]["heights"] = heights.tolist()
        changed = self._sync_chunk_edges(chunk_key)
        self._rebuild_terrain()
        self._publish_terrain(chunk_key)
        for neighbor_key in changed:
            self._publish_terrain(neighbor_key)

    def _record_undo(self, chunk_key, heights):
        self.undo_stack.append((chunk_key, heights.copy()))
        if len(self.undo_stack) > 100:
            self.undo_stack.pop(0)
        self.redo_stack.clear()

    def _undo(self):
        if not self.undo_stack:
            self.status = "Nothing to undo."
            return
        chunk_key, previous = self.undo_stack.pop()
        current = self._chunk_heights(chunk_key)
        if current is not None:
            self.redo_stack.append((chunk_key, current.copy()))
            self._set_chunk_heights(chunk_key, previous)
            self.status = "Terrain edit undone."

    def _redo(self):
        if not self.redo_stack:
            self.status = "Nothing to redo."
            return
        chunk_key, next_heights = self.redo_stack.pop()
        current = self._chunk_heights(chunk_key)
        if current is not None:
            self.undo_stack.append((chunk_key, current.copy()))
            self._set_chunk_heights(chunk_key, next_heights)
            self.status = "Terrain edit redone."

    def _sculpt(self, mx: int, my: int):
        hit = self._ray_ground(mx, my)
        if hit is None:
            return
        half = (GRID_SIZE - 1) * GRID_SPACING * 0.5
        chunk_width = (GRID_SIZE - 1) * GRID_SPACING
        chunk_x = math.floor((float(hit[0]) + half) / chunk_width)
        chunk_z = math.floor((float(hit[2]) + half) / chunk_width)
        chunk_key = f"{chunk_x},{chunk_z}"
        heights = self._chunk_heights(chunk_key)
        if heights is None:
            self.status = "That terrain chunk is not loaded."
            return
        origin_x = -half + chunk_x * chunk_width
        origin_z = -half + chunk_z * chunk_width
        cx = max(0, min(GRID_SIZE - 1, int(round((float(hit[0]) - origin_x) / GRID_SPACING))))
        cz = max(0, min(GRID_SIZE - 1, int(round((float(hit[2]) - origin_z) / GRID_SPACING))))
        radius = max(1.0, self.brush_radius / GRID_SPACING)
        self._record_undo(chunk_key, heights)
        old_center = float(heights[cz, cx])
        for z in range(max(0, cz - int(radius)), min(GRID_SIZE, cz + int(radius) + 1)):
            for x in range(max(0, cx - int(radius)), min(GRID_SIZE, cx + int(radius) + 1)):
                d = math.hypot(x - cx, z - cz)
                if d > radius:
                    continue
                falloff = 1.0 - d / radius
                if self.tool == "raise":
                    heights[z, x] += self.brush_strength * 0.13 * falloff
                elif self.tool == "lower":
                    heights[z, x] -= self.brush_strength * 0.13 * falloff
                elif self.tool == "flatten":
                    heights[z, x] += (old_center - heights[z, x]) * falloff * 0.25
                elif self.tool == "smooth":
                    patch = heights[max(0, z-1):min(GRID_SIZE, z+2),
                                    max(0, x-1):min(GRID_SIZE, x+2)]
                    heights[z, x] += (float(patch.mean()) - heights[z, x]) * falloff * 0.25
        self._set_chunk_heights(chunk_key, heights)

    def _publish_terrain(self, chunk_key="0,0"):
        if not self.net or not self.net.connected.is_set():
            return
        if chunk_key == "0,0":
            self.net.send({"type": "terrain_patch", "x": 0, "z": 0,
                           "heights": self.world.heights.astype(float).tolist()})
        else:
            chunk = self.terrain_chunks.get(chunk_key)
            if chunk:
                chunk_x, chunk_z = map(int, chunk_key.split(","))
                self.net.send({"type": "terrain_chunk_patch", "chunk_x": chunk_x,
                               "chunk_z": chunk_z, "x": 0, "z": 0,
                               "heights": chunk["heights"]})

    def _request_nearby_chunks(self):
        if not self.net or not self.net.connected.is_set():
            return
        half = (GRID_SIZE - 1) * GRID_SPACING * 0.5
        width = (GRID_SIZE - 1) * GRID_SPACING
        center = (math.floor((float(self.camera.position[0]) + half) / width),
                  math.floor((float(self.camera.position[2]) + half) / width))
        if center == self.last_chunk_center:
            return
        self.last_chunk_center = center
        wanted = []
        for dx in range(-2, 3):
            for dz in range(-2, 3):
                key = f"{center[0] + dx},{center[1] + dz}"
                if (key in self.available_chunks and key != "0,0"
                        and key not in self.terrain_chunks and key not in self.requested_chunks):
                    wanted.append([center[0] + dx, center[1] + dz])
                    self.requested_chunks.add(key)
        if wanted:
            self.net.send({"type": "request_chunks", "chunks": wanted})

    def _apply_server_entity(self, item):
        entity_id = int(item["id"])
        existing = next((e for e in self.world.entities if e.id == entity_id), None)
        definition_id = item.get("definition_id", "unknown")
        definitions = getattr(self, "server_definitions", {}).get("creatures", {})
        display_name = item.get("name") or definitions.get(definition_id, {}).get("name") or definition_id
        if existing is None:
            existing = Entity(entity_id, display_name, tuple(item.get("position", [0, 0, 0])))
            self.world.entities.append(existing)
        existing.kind = display_name
        existing.position = list(item.get("position", [0, 0, 0]))
        existing.health = item.get("health", 100)
        existing.ai = item.get("ai_mode", "idle")
        existing.direct_control = item.get("possessed_by") is not None
        existing.visual = item.get("visual", definitions.get(definition_id, {}).get("visual", {}))
        self.world.next_id = max(self.world.next_id, entity_id + 1)
        if self.selected_entity_id is None: self.selected_entity_id = entity_id

    def _apply_server_world(self, world):
        terrain = world.get("terrain", {})
        heights = np.asarray(terrain.get("heights", []), dtype=np.float32)
        if heights.shape == (GRID_SIZE, GRID_SIZE):
            self.world.heights = heights
        self.server_definitions = world.get("definitions", {})
        self.server_players = world.get("players", {})
        self.terrain_chunks = {key: chunk for key, chunk in terrain.get("chunks", {}).items() if key != "0,0"}
        self.available_chunks = set(terrain.get("available_chunks", list(terrain.get("chunks", {}).keys())))
        self.requested_chunks.clear()
        self.last_chunk_center = None
        self._request_nearby_chunks()
        self.world.entities.clear()
        for item in world.get("entities", {}).values():
            self._apply_server_entity(item)
        self.world.next_id = int(world.get("next_entity_id", self.world.next_id))
        if self.selected_entity_id not in [e.id for e in self.world.entities]: self.selected_entity_id = None
        self._rebuild_terrain()
        self.status = "Connected: authoritative campaign state received."

    def _poll_network(self):
        if not self.net:
            return
        for message in self.net.poll():
            kind = message.get("type")
            if kind in ("welcome", "snapshot"):
                self._apply_server_world(message.get("world", {}))
                self.network_label = "LIVE CAMPAIGN SERVER"
            elif kind == "connection_status":
                self.network_label = "Reconnecting..." if not self.net.connected.is_set() else "LIVE CAMPAIGN SERVER"
                self.status = "Network: " + message.get("message", "connection lost")
            elif kind == "error":
                self.status = "Server error: " + message.get("message", "unknown error")
            elif kind == "ack" and message.get("saved"):
                self.status = "Authoritative server campaign saved."
            elif kind == "terrain_chunks":
                self.terrain_chunks.update({key: value for key, value in message.get("chunks", {}).items() if key != "0,0"})
                self.requested_chunks.difference_update(message.get("chunks", {}).keys())
                self._rebuild_terrain()
                self.status = f"Loaded {len(message.get('chunks', {}))} terrain chunks."
            elif kind == "event":
                event = message.get("event")
                data = message.get("data", {})
                if event == "entity_spawned":
                    self._apply_server_entity(data["entity"])
                elif event == "entity_despawned":
                    self.world.entities = [e for e in self.world.entities if e.id != int(data["entity_id"])]
                    if self.selected_entity_id == int(data["entity_id"]): self.selected_entity_id = None
                elif event in ("entity_moved", "entity_state"):
                    entity = next((e for e in self.world.entities if e.id == int(data["entity_id"])), None)
                    if entity:
                        entity.position = list(data.get("position", entity.position))
                elif event == "entity_updated":
                    self._apply_server_entity(data["entity"])
                elif event == "terrain_changed":
                    patch = np.asarray(data["heights"], dtype=np.float32)
                    z, x = int(data["z"]), int(data["x"])
                    self.world.heights[z:z + patch.shape[0], x:x + patch.shape[1]] = patch
                    self._rebuild_terrain()
                elif event == "terrain_chunk_created":
                    self.terrain_chunks[data["key"]] = data["chunk"]
                    self.available_chunks.add(data["key"])
                    self._rebuild_terrain()
                elif event == "terrain_chunk_changed":
                    key = data["key"]
                    chunk = self.terrain_chunks.get(key)
                    if chunk:
                        patch = np.asarray(data["heights"], dtype=np.float32)
                        z, x = int(data["z"]), int(data["x"])
                        values = np.asarray(chunk["heights"], dtype=np.float32)
                        values[z:z + patch.shape[0], x:x + patch.shape[1]] = patch
                        chunk["heights"] = values.tolist()
                        self._rebuild_terrain()
                    else:
                        self.last_chunk_center = None
                elif event == "possession_changed":
                    entity = next((e for e in self.world.entities if e.id == int(data["entity_id"])), None)
                    if entity:
                        entity.direct_control = bool(data.get("possessed"))
                elif event == "player_joined":
                    if data.get("role") == "player":
                        self.server_players[data["client_id"]] = {"id": data["client_id"], "name": data.get("name", "Player")}
                    self.status = f"Player joined: {data.get('name', 'Player')}"
                elif event == "client_left":
                    self.server_players.pop(data.get("client_id"), None)
                    self.status = f"Client left: {data.get('name', 'Player')}"

    def _selected_entity(self):
        return next((e for e in self.world.entities if e.id == self.selected_entity_id), None)

    def _select_next_entity(self):
        if not self.world.entities:
            self.selected_entity_id = None
            self.status = "No entities to select."
            return
        ids = [e.id for e in self.world.entities]
        if self.selected_entity_id not in ids:
            self.selected_entity_id = ids[0]
        else:
            self.selected_entity_id = ids[(ids.index(self.selected_entity_id) + 1) % len(ids)]
        entity = self._selected_entity()
        self.status = f"Selected entity {entity.id}: {entity.kind}"

    def _move_selected(self, dx, dy, dz):
        entity = self._selected_entity()
        if not entity:
            return
        position = [entity.position[0] + dx, entity.position[1] + dy, entity.position[2] + dz]
        if self.net and self.net.connected.is_set():
            self.net.send({"type": "move_entity", "entity_id": entity.id, "position": position})
        else:
            entity.position = position

    def _spawn(self, kind: str):
        p = self.camera.position + self.camera.forward() * 14.0
        if self.net and self.net.connected.is_set():
            creature_id = {"Goblin": "goblin", "Guard": "guard", "Training Dummy": "dummy"}.get(kind, kind.lower().replace(" ", "_"))
            self.net.send({"type": "spawn", "creature_id": creature_id,
                           "position": [float(p[0]), 0.0, float(p[2])]})
            self.status = f"Spawn request sent: {kind}"
        else:
            entity = self.world.spawn(kind, (float(p[0]), 1.0, float(p[2])))
            self.selected_entity_id = entity.id
            self.status = f"Spawned local {kind} placeholder."

    def _handle_click(self, pos):
        x, y = pos
        if x < 14 + PANEL_WIDTH and x > 14 and y > 130:
            if y < 322:
                index = (y - 138) // 46
                modes = ["raise", "lower", "smooth", "flatten"]
                if 0 <= index < 4:
                    self.tool = modes[index]
                    self.status = f"Selected {self.tool} brush."
                    return
            if 458 <= y < 493: self._spawn("Goblin"); return
            if 501 <= y < 536: self._spawn("Guard"); return
            if 544 <= y < 579: self._spawn("Training Dummy"); return
            return
        if x > PANEL_WIDTH + 20:
            self._sculpt(x, y)

    def run(self):
        pygame.event.set_grab(False)
        while self.running:
            dt = min(self.clock.tick(60) / 1000.0, 0.05)
            for event in pygame.event.get():
                if event.type == QUIT: self.running = False
                elif event.type == KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        if self.mouse_look:
                            self.mouse_look = False
                            pygame.event.set_grab(False)
                            pygame.mouse.set_visible(True)
                        else:
                            self.running = False
                    elif event.key == pygame.K_1: self.tool = "raise"
                    elif event.key == pygame.K_2: self.tool = "lower"
                    elif event.key == pygame.K_3: self.tool = "smooth"
                    elif event.key == pygame.K_4: self.tool = "flatten"
                    elif event.key == pygame.K_LEFTBRACKET: self.brush_radius = max(1.0, self.brush_radius - 1.0)
                    elif event.key == pygame.K_RIGHTBRACKET: self.brush_radius = min(24.0, self.brush_radius + 1.0)
                    elif event.key in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS):
                        self.brush_strength = min(8.0, self.brush_strength + 0.1)
                    elif event.key in (pygame.K_MINUS, pygame.K_KP_MINUS):
                        self.brush_strength = max(0.1, self.brush_strength - 0.1)
                    elif event.key == pygame.K_TAB:
                        self._select_next_entity()
                    elif event.key == pygame.K_DELETE:
                        entity = self._selected_entity()
                        if entity and self.net and self.net.connected.is_set():
                            self.net.send({"type": "despawn", "entity_id": entity.id})
                        elif entity:
                            self.world.entities.remove(entity)
                        self.selected_entity_id = None
                    elif event.key == pygame.K_c:
                        if self.net:
                            editor_path = Path(__file__).with_name("content_editor.py")
                            subprocess.Popen([sys.executable, str(editor_path)], env=os.environ.copy())
                            self.status = "Opened the custom content workshop."
                        else:
                            self.status = "Set DND_SERVER_URL and DND_DM_TOKEN to use the content workshop."
                    elif event.key == pygame.K_n:
                        if self.net and self.net.connected.is_set():
                            base = math.floor((float(self.camera.position[0]) + 64.0) / 128.0), math.floor((float(self.camera.position[2]) + 64.0) / 128.0)
                            candidates = [(base[0] + 1, base[1]), (base[0], base[1] + 1),
                                          (base[0] - 1, base[1]), (base[0], base[1] - 1)]
                            target = next((c for c in candidates if f"{c[0]},{c[1]}" not in self.terrain_chunks
                                           and c != (0, 0)), None)
                            if target:
                                self.net.send({"type": "terrain_chunk_create", "chunk_x": target[0], "chunk_z": target[1]})
                                self.status = f"Creating terrain chunk {target}..."
                            else:
                                self.status = "No adjacent chunk slot available."
                    elif event.key == pygame.K_p:
                        entity = self._selected_entity()
                        player_ids = list(self.server_players)
                        if entity and player_ids and self.net and self.net.connected.is_set():
                            if event.mod & pygame.KMOD_SHIFT:
                                target_player = player_ids[(self.player_assign_index - 1) % len(player_ids)]
                                self.net.send({"type": "set_player_entity", "player_id": target_player, "entity_id": None})
                                self.status = f"Unassigned character from {self.server_players[target_player]['name']}"
                            else:
                                target_player = player_ids[self.player_assign_index % len(player_ids)]
                                self.player_assign_index = (self.player_assign_index + 1) % len(player_ids)
                                self.net.send({"type": "set_player_entity", "player_id": target_player, "entity_id": entity.id})
                                self.status = f"Assigning {entity.kind} to {self.server_players[target_player]['name']}"
                    elif event.key == pygame.K_f:
                        entity = self._selected_entity()
                        if entity and self.net and self.net.connected.is_set():
                            self.net.send({"type": "possess", "entity_id": entity.id})
                    elif event.key == pygame.K_r:
                        if self.net and self.net.connected.is_set(): self.net.send({"type": "release"})
                    elif event.key == pygame.K_g:
                        entity = self._selected_entity()
                        if entity and self.net and self.net.connected.is_set():
                            modes = ["idle", "wander", "friendly", "hostile", "follow", "hold"]
                            current = getattr(entity, "ai", "idle")
                            next_mode = modes[(modes.index(current) + 1) % len(modes)] if current in modes else "idle"
                            self.net.send({"type": "set_ai", "entity_id": entity.id, "mode": next_mode})
                            self.status = f"Setting AI: {next_mode}"
                    elif event.key == pygame.K_UP:
                        self._move_selected(0, 0, -1)
                    elif event.key == pygame.K_DOWN:
                        self._move_selected(0, 0, 1)
                    elif event.key == pygame.K_LEFT:
                        self._move_selected(-1, 0, 0)
                    elif event.key == pygame.K_RIGHT:
                        self._move_selected(1, 0, 0)
                    elif event.key == pygame.K_PAGEUP:
                        self._move_selected(0, 1, 0)
                    elif event.key == pygame.K_PAGEDOWN:
                        self._move_selected(0, -1, 0)
                    elif event.key == pygame.K_z and event.mod & pygame.KMOD_CTRL:
                        self._undo()
                    elif event.key == pygame.K_y and event.mod & pygame.KMOD_CTRL:
                        self._redo()
                    elif event.key == pygame.K_F5:
                        if self.net and self.net.connected.is_set():
                            self.net.send({"type": "save_world"})
                            self.status = "Saving authoritative server campaign..."
                        else:
                            self.world.save(SAVE_FILE)
                            self.status = f"Saved offline campaign: {SAVE_FILE}"
                    elif event.key == pygame.K_F9:
                        if self.net and self.net.connected.is_set():
                            self.net.send({"type": "request_snapshot"})
                            self.status = "Refreshing authoritative server world..."
                        else:
                            try:
                                self.world.load(SAVE_FILE); self.undo_stack.clear(); self.redo_stack.clear()
                                self.selected_entity_id = None
                                self._rebuild_terrain()
                                self.status = f"Loaded {SAVE_FILE}"
                            except Exception as exc:
                                self.status = f"Load failed: {exc}"
                elif event.type == MOUSEBUTTONDOWN:
                    if event.button == 3:
                        self.mouse_look = True
                        pygame.event.set_grab(True)
                        pygame.mouse.set_visible(False)
                    elif event.button == 1 and not self.mouse_look:
                        self._handle_click(event.pos)
                    elif event.button == 4: self.camera.speed *= 1.2
                    elif event.button == 5: self.camera.speed = max(2.0, self.camera.speed / 1.2)
                elif event.type == MOUSEBUTTONUP and event.button == 3:
                    self.mouse_look = False
                    pygame.event.set_grab(False)
                    pygame.mouse.set_visible(True)
                elif event.type == MOUSEMOTION and self.mouse_look:
                    self.camera.yaw -= event.rel[0] * self.camera.sensitivity
                    self.camera.pitch = max(-1.45, min(0.2, self.camera.pitch - event.rel[1] * self.camera.sensitivity))

            self._poll_network()
            self.camera.update(pygame.key.get_pressed(), dt)
            self._request_nearby_chunks()
            glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
            glMatrixMode(GL_MODELVIEW); glLoadIdentity()
            self.camera.apply()
            self._draw_terrain()
            self._draw_entities()
            self._draw_ui()
            pygame.display.flip()
        if self.net:
            self.net.close()
        if self.terrain_display_list:
            glDeleteLists(self.terrain_display_list, 1)
            self.terrain_display_list = 0
        if self.ui_texture:
            glDeleteTextures([self.ui_texture])
            self.ui_texture = 0
        if self.entity_quadric is not None:
            gluDeleteQuadric(self.entity_quadric)
            self.entity_quadric = None
        pygame.quit()


if __name__ == "__main__":
    try:
        Studio().run()
    except Exception as exc:
        pygame.quit()
        print(f"{APP_TITLE} failed to start: {exc}", file=sys.stderr)
        raise
