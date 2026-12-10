from __future__ import annotations

import asyncio
import ctypes
import math
import os
import time
from typing import Any

import numpy as np

from vr_client import DEFAULT_SERVER, PROTOCOL, PlayerConnection, WorldState


class OpenXRImmersiveClient:
    """Native stereo OpenXR player client. Rendering is submitted to both headset eyes."""

    def __init__(self, server: str, name: str):
        self.server, self.name = server, name
        self.connection = PlayerConnection(server, name)
        self.world = WorldState()
        self.position = [0.0, 0.0, 0.0]
        self.yaw = 0.0
        self.head_origin = None
        self.head_origin_yaw = 0.0
        self.base_position = None
        self.base_yaw = 0.0
        self.last_pose_send = 0.0
        self.requested_chunks: set[str] = set()
        self.buttons: dict[str, bool] = {}
        self.hand_poses = [None, None]
        self.terrain_vertices = np.empty((0, 6), dtype=np.float32)
        self.terrain_dirty = True
        self.entity_vertices = np.empty((0, 6), dtype=np.float32)
        self.program = 0
        self.vao = 0
        self.terrain_vbo = 0
        self.entity_vbo = 0
        self.mvp_location = -1
        self.status = "Connecting to campaign server"

    @staticmethod
    def _head_angles(orientation) -> tuple[float, float]:
        x, y, z, w = (float(orientation.x), float(orientation.y),
                      float(orientation.z), float(orientation.w))
        yaw = -math.atan2(2.0 * (w * y + x * z), 1.0 - 2.0 * (y * y + z * z))
        pitch_term = max(-1.0, min(1.0, 2.0 * (w * x - y * z)))
        return yaw, math.asin(pitch_term)

    def _world_orientation(self, orientation, xr):
        # Convert the headset's local tracking heading into the assigned character's
        # world heading while preserving the live pitch, roll, and yaw deltas.
        offset = self.head_origin_yaw - self.base_yaw
        half = offset * 0.5
        c, sn = math.cos(half), math.sin(half)
        x, y, z, w = (float(orientation.x), float(orientation.y),
                      float(orientation.z), float(orientation.w))
        result = xr.Quaternionf()
        result.x = c*x + sn*z
        result.y = c*y + sn*w
        result.z = c*z - sn*x
        result.w = c*w - sn*y
        return result

    def _tracking_delta(self, local_dx: float, local_forward: float) -> tuple[float, float]:
        c, sn = math.cos(self.base_yaw), math.sin(self.base_yaw)
        return local_dx*c + local_forward*sn, -local_dx*sn + local_forward*c

    def _sync_root(self, position, recenter=False):
        old = list(self.position)
        self.position = list(position)
        if recenter:
            self.head_origin = None
            self.base_position = None
        elif self.base_position is not None:
            self.base_position[0] += self.position[0] - old[0]
            self.base_position[2] += self.position[2] - old[2]

    def _request_nearby_chunks(self):
        available = set(self.world.available_chunks)
        cx = math.floor((self.position[0] + 64.0) / 128.0)
        cz = math.floor((self.position[2] + 64.0) / 128.0)
        needed = []
        for dx in range(-1, 2):
            for dz in range(-1, 2):
                key = f"{cx + dx},{cz + dz}"
                if key in available and key not in self.world.chunks and key not in self.requested_chunks:
                    needed.append([cx + dx, cz + dz])
                    self.requested_chunks.add(key)
        if needed:
            self.connection.send({"type": "request_chunks", "chunks": needed})

    def _handle_network(self):
        for message in self.connection.poll():
            kind = message.get("type")
            if kind == "welcome":
                if message.get("protocol") != PROTOCOL:
                    self.status = f"Unsupported protocol: {message.get('protocol')}"
                    continue
                self.world.client_id = message.get("client_id")
                self.world.load_snapshot(message.get("world", {}), self.world.client_id)
                self._sync_root(self.world.player.get("position", [0, 0, 0]), recenter=True)
                self.yaw = float(self.world.player.get("rotation", [0, 0, 0])[1])
                self.world.connected = True
                self.status = "Connected"
                self.requested_chunks.clear()
                self._rebuild_terrain()
                self._request_nearby_chunks()
                print(f"Joined campaign as {self.name} ({self.world.client_id})", flush=True)
            elif kind == "snapshot":
                self.world.load_snapshot(message.get("world", {}), self.world.client_id)
                self._sync_root(self.world.player.get("position", self.position), recenter=True)
                self._rebuild_terrain()
            elif kind == "event":
                event, data = message.get("event", ""), message.get("data", {})
                if not self.world.apply_event(event, data, message.get("revision")):
                    self.connection.send({"type": "request_snapshot"})
                    self.status = "Requesting a fresh world snapshot"
                    continue
                if event in ("terrain_chunk_created", "terrain_chunk_changed", "terrain_changed"):
                    self._rebuild_terrain()
                if event == "terrain_chunk_changed" and data.get("key") not in self.world.chunks:
                    self.connection.send({"type": "request_chunks",
                                          "chunks": [[data.get("chunk_x", 0), data.get("chunk_z", 0)]]})
                if event in ("player_state_corrected", "player_respawned"):
                    self._sync_root(self.world.player.get("position", self.position),
                                    recenter=(event == "player_respawned"))
                if event in ("entity_damaged", "player_damaged", "spell_cast", "npc_attack"):
                    self.status = event.replace("_", " ")
            elif kind == "terrain_chunks":
                chunks = message.get("chunks", {})
                self.world.chunks.update(chunks)
                self.requested_chunks.difference_update(chunks.keys())
                self._rebuild_terrain()
            elif kind == "connection_status":
                self.world.connected = bool(message.get("connected"))
                self.status = message.get("message", "Disconnected")
                print(self.status, flush=True)
            elif kind == "error":
                self.status = message.get("message", "Server error")
                print(self.status, flush=True)

    def _rebuild_terrain(self):
        vertices = []
        for key, chunk in self.world.chunks.items():
            heights = np.asarray(chunk.get("heights", []), dtype=np.float32)
            if heights.shape != (65, 65):
                continue
            try:
                cx, cz = map(int, key.split(","))
            except (ValueError, TypeError):
                continue
            ox, oz = -64.0 + cx * 128.0, -64.0 + cz * 128.0
            color = (0.31, 0.43, 0.25)
            for z in range(64):
                for x in range(64):
                    p00 = (ox + x*2, float(heights[z, x]), oz + z*2)
                    p10 = (ox + (x+1)*2, float(heights[z, x+1]), oz + z*2)
                    p01 = (ox + x*2, float(heights[z+1, x]), oz + (z+1)*2)
                    p11 = (ox + (x+1)*2, float(heights[z+1, x+1]), oz + (z+1)*2)
                    for point in (p00, p01, p10, p10, p01, p11):
                        vertices.append((point[0], point[1], -point[2], *color))
        self.terrain_vertices = np.asarray(vertices, dtype=np.float32).reshape((-1, 6))
        self.terrain_dirty = True

    @staticmethod
    def _append_box(output, center, size, color, yaw=0.0):
        x, y, z = center
        sx, sy, sz = (v * 0.5 for v in size)
        corners = [
            (-sx,-sy,-sz), (sx,-sy,-sz), (sx,sy,-sz), (-sx,sy,-sz),
            (-sx,-sy,sz), (sx,-sy,sz), (sx,sy,sz), (-sx,sy,sz),
        ]
        c, sn = math.cos(yaw), math.sin(yaw)
        transformed = []
        for lx, ly, lz in corners:
            wx = x + lx*c + lz*sn
            wz = z - lx*sn + lz*c
            transformed.append((wx, y+ly, -wz))
        faces = (
            (0,2,1),(0,3,2),(4,5,6),(4,6,7),
            (0,1,5),(0,5,4),(3,7,6),(3,6,2),
            (0,4,7),(0,7,3),(1,2,6),(1,6,5),
        )
        for face in faces:
            for index in face:
                output.append((*transformed[index], *color))

    def _rebuild_entities(self):
        vertices = []
        for entity in self.world.entities.values():
            if not entity.get("alive", True):
                continue
            definition = self.world.definitions["creatures"].get(entity.get("definition_id"), {})
            visual = definition.get("visual", {})
            team = entity.get("team", definition.get("team", "neutral"))
            color_hex = visual.get("color", "")
            if isinstance(color_hex, str) and len(color_hex) == 7 and color_hex.startswith("#"):
                try:
                    color = tuple(int(color_hex[i:i+2], 16) / 255.0 for i in (1,3,5))
                except ValueError:
                    color = (0.7, 0.7, 0.65)
            else:
                color = {"hostile": (0.78, 0.18, 0.14),
                         "friendly": (0.2, 0.42, 0.82)}.get(team, (0.68, 0.68, 0.68))
            scale = max(0.1, min(5.0, float(visual.get("scale", 1.0))))
            px, py, pz = entity.get("position", [0,0,0])
            yaw = float(entity.get("rotation", [0,0,0])[1])
            self._append_box(vertices, (px, py + 0.82*scale, pz),
                             (0.52*scale, 0.92*scale, 0.34*scale), color, yaw)
            self._append_box(vertices, (px, py + 1.48*scale, pz),
                             (0.38*scale, 0.38*scale, 0.38*scale), color, yaw)
            for side in (-1, 1):
                self._append_box(vertices, (px + side*0.37*scale, py + 0.82*scale, pz),
                                 (0.18*scale, 0.78*scale, 0.18*scale), color, yaw)
                self._append_box(vertices, (px + side*0.15*scale, py + 0.25*scale, pz),
                                 (0.22*scale, 0.5*scale, 0.25*scale), color, yaw)
        for player_id, player in self.world.players.items():
            if player_id == self.world.client_id:
                continue
            px, py, pz = player.get("position", [0,0,0])
            color = (0.18, 0.62, 0.95)
            self._append_box(vertices, (px, py + 0.82, pz), (0.52, 0.92, 0.34), color)
            self._append_box(vertices, (px, py + 1.48, pz), (0.38, 0.38, 0.38), color)
        for hand in self.hand_poses:
            if hand and self.head_origin is not None and self.base_position is not None:
                hp = hand["position"]
                local_dx = hp[0] - self.head_origin[0]
                local_forward = -(hp[2] - self.head_origin[2])
                world_dx, world_dz = self._tracking_delta(local_dx, local_forward)
                hx = self.base_position[0] + world_dx
                hy = self.position[1] + hp[1]
                hz = -(self.base_position[2] + world_dz)
                self._append_box(vertices, (hx, hy, hz), (0.11, 0.11, 0.11), (0.95, 0.78, 0.32))
        self.entity_vertices = np.asarray(vertices, dtype=np.float32).reshape((-1, 6))

    def _compile_shader(self, shader_type, source):
        from OpenGL import GL
        shader = GL.glCreateShader(shader_type)
        GL.glShaderSource(shader, source)
        GL.glCompileShader(shader)
        if not GL.glGetShaderiv(shader, GL.GL_COMPILE_STATUS):
            raise RuntimeError(GL.glGetShaderInfoLog(shader).decode("utf-8", "replace"))
        return shader

    def _create_gl_resources(self):
        from OpenGL import GL
        vertex_source = """#version 330 core
layout(location=0) in vec3 in_position;
layout(location=1) in vec3 in_color;
uniform mat4 u_mvp;
out vec3 color;
void main() { gl_Position = u_mvp * vec4(in_position, 1.0); color = in_color; }
"""
        fragment_source = """#version 330 core
in vec3 color;
out vec4 out_color;
void main() { out_color = vec4(color, 1.0); }
"""
        vs = self._compile_shader(GL.GL_VERTEX_SHADER, vertex_source)
        fs = self._compile_shader(GL.GL_FRAGMENT_SHADER, fragment_source)
        self.program = GL.glCreateProgram()
        GL.glAttachShader(self.program, vs)
        GL.glAttachShader(self.program, fs)
        GL.glLinkProgram(self.program)
        GL.glDeleteShader(vs)
        GL.glDeleteShader(fs)
        if not GL.glGetProgramiv(self.program, GL.GL_LINK_STATUS):
            raise RuntimeError(GL.glGetProgramInfoLog(self.program).decode("utf-8", "replace"))
        self.mvp_location = GL.glGetUniformLocation(self.program, "u_mvp")
        self.vao = GL.glGenVertexArrays(1)
        self.terrain_vbo = GL.glGenBuffers(1)
        self.entity_vbo = GL.glGenBuffers(1)
        GL.glBindVertexArray(self.vao)
        GL.glEnableVertexAttribArray(0)
        GL.glEnableVertexAttribArray(1)
        GL.glBindVertexArray(0)

    @staticmethod
    def _upload_buffer(GL, buffer, vertices, usage):
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, buffer)
        if len(vertices):
            GL.glBufferData(GL.GL_ARRAY_BUFFER, vertices.nbytes, vertices, usage)
        else:
            GL.glBufferData(GL.GL_ARRAY_BUFFER, 0, None, usage)

    def _draw_buffer(self, GL, buffer, vertices):
        if len(vertices) == 0:
            return
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, buffer)
        GL.glVertexAttribPointer(0, 3, GL.GL_FLOAT, False, 24, ctypes.c_void_p(0))
        GL.glVertexAttribPointer(1, 3, GL.GL_FLOAT, False, 24, ctypes.c_void_p(12))
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, len(vertices))

    def _render_view(self, view, xr):
        from OpenGL import GL
        from xr.utils import GraphicsAPI, Matrix4x4f
        if self.head_origin is None:
            self.head_origin = [float(view.pose.position.x), float(view.pose.position.y), float(view.pose.position.z)]
            self.head_origin_yaw, _ = self._head_angles(view.pose.orientation)
            self.base_position = list(self.position)
            self.base_yaw = self.yaw
        GL.glClearColor(0.38, 0.58, 0.78, 1.0)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT | GL.GL_DEPTH_BUFFER_BIT)
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDisable(GL.GL_CULL_FACE)
        GL.glUseProgram(self.program)
        GL.glBindVertexArray(self.vao)
        projection = Matrix4x4f.create_projection_fov(
            GraphicsAPI.OPENGL, view.fov, 0.05, 350.0
        )
        local_dx = float(view.pose.position.x) - self.head_origin[0]
        local_forward = -(float(view.pose.position.z) - self.head_origin[2])
        world_dx, world_dz = self._tracking_delta(local_dx, local_forward)
        camera_position = xr.Vector3f(
            self.position[0] + world_dx,
            self.position[1] + float(view.pose.position.y),
            -(self.position[2] + world_dz),
        )
        scale = xr.Vector3f(1.0, 1.0, 1.0)
        world_orientation = self._world_orientation(view.pose.orientation, xr)
        camera_transform = Matrix4x4f.create_translation_rotation_scale(
            camera_position, world_orientation, scale
        )
        view_matrix = Matrix4x4f.invert_rigid_body(camera_transform)
        mvp = projection @ view_matrix
        GL.glUniformMatrix4fv(self.mvp_location, 1, False, mvp.as_numpy())
        self._draw_buffer(GL, self.terrain_vbo, self.terrain_vertices)
        self._draw_buffer(GL, self.entity_vbo, self.entity_vertices)
        GL.glBindVertexArray(0)
        GL.glUseProgram(0)

    def _create_actions(self, context, xr):
        hands = (xr.Path * 2)(
            xr.string_to_path(context.instance, "/user/hand/left"),
            xr.string_to_path(context.instance, "/user/hand/right"),
        )
        pose_action = xr.create_action(
            action_set=context.default_action_set,
            create_info=xr.ActionCreateInfo(
                action_type=xr.ActionType.POSE_INPUT, action_name="hand_pose",
                localized_action_name="Hand Pose", count_subaction_paths=2,
                subaction_paths=hands,
            ),
        )
        move_action = xr.create_action(
            action_set=context.default_action_set,
            create_info=xr.ActionCreateInfo(
                action_type=xr.ActionType.VECTOR2F_INPUT, action_name="move",
                localized_action_name="Move", count_subaction_paths=2,
                subaction_paths=hands,
            ),
        )
        actions = {}
        for name, label in (("attack","Attack"),("use_item","Use Item"),
                            ("fire_spell","Fire Spell"),("heal_spell","Heal Spell"),
                            ("respawn","Respawn")):
            actions[name] = xr.create_action(
                action_set=context.default_action_set,
                create_info=xr.ActionCreateInfo(
                    action_type=xr.ActionType.BOOLEAN_INPUT, action_name=name,
                    localized_action_name=label, count_subaction_paths=2,
                    subaction_paths=hands,
                ),
            )
        profiles = {
            "/interaction_profiles/khr/simple_controller": [
                (pose_action,"/user/hand/left/input/grip/pose"),
                (pose_action,"/user/hand/right/input/grip/pose"),
                (actions["attack"],"/user/hand/right/input/select/click"),
                (actions["use_item"],"/user/hand/left/input/select/click"),
                (actions["respawn"],"/user/hand/right/input/menu/click"),
            ],
            "/interaction_profiles/oculus/touch_controller": [
                (pose_action,"/user/hand/left/input/grip/pose"),
                (pose_action,"/user/hand/right/input/grip/pose"),
                (move_action,"/user/hand/left/input/thumbstick"),
                (actions["attack"],"/user/hand/right/input/trigger/click"),
                (actions["use_item"],"/user/hand/left/input/trigger/click"),
                (actions["fire_spell"],"/user/hand/right/input/thumbstick/click"),
                (actions["heal_spell"],"/user/hand/left/input/thumbstick/click"),
                (actions["respawn"],"/user/hand/right/input/a/click"),
            ],
            "/interaction_profiles/valve/index_controller": [
                (pose_action,"/user/hand/left/input/grip/pose"),
                (pose_action,"/user/hand/right/input/grip/pose"),
                (move_action,"/user/hand/left/input/thumbstick"),
                (actions["attack"],"/user/hand/right/input/trigger/click"),
                (actions["use_item"],"/user/hand/left/input/trigger/click"),
                (actions["fire_spell"],"/user/hand/right/input/thumbstick/click"),
                (actions["heal_spell"],"/user/hand/left/input/thumbstick/click"),
                (actions["respawn"],"/user/hand/right/input/grip/click"),
            ],
            "/interaction_profiles/htc/vive_controller": [
                (pose_action,"/user/hand/left/input/grip/pose"),
                (pose_action,"/user/hand/right/input/grip/pose"),
                (move_action,"/user/hand/left/input/trackpad"),
                (actions["attack"],"/user/hand/right/input/trigger/click"),
                (actions["use_item"],"/user/hand/left/input/trigger/click"),
                (actions["respawn"],"/user/hand/right/input/menu/click"),
            ],
        }
        for profile, entries in profiles.items():
            try:
                bindings = (xr.ActionSuggestedBinding * len(entries))(*[
                    xr.ActionSuggestedBinding(
                        action=action, binding=xr.string_to_path(context.instance, path)
                    ) for action, path in entries
                ])
                xr.suggest_interaction_profile_bindings(
                    instance=context.instance,
                    suggested_bindings=xr.InteractionProfileSuggestedBinding(
                        interaction_profile=xr.string_to_path(context.instance, profile),
                        count_suggested_bindings=len(entries), suggested_bindings=bindings,
                    ),
                )
            except Exception:
                continue
        spaces = [
            xr.create_action_space(
                session=context.session,
                create_info=xr.ActionSpaceCreateInfo(action=pose_action, subaction_path=hand),
            ) for hand in hands
        ]
        return hands, spaces, move_action, actions

    def _read_actions(self, context, xr, frame_state, hands, spaces, move_action, actions):
        if context.session_state != xr.SessionState.FOCUSED:
            return None, [None, None], [0.0, 0.0], {}
        active = xr.ActiveActionSet(action_set=context.default_action_set, subaction_path=xr.NULL_PATH)
        xr.sync_actions(
            session=context.session,
            sync_info=xr.ActionsSyncInfo(
                count_active_action_sets=1, active_action_sets=ctypes.pointer(active),
            ),
        )
        view_state, views = xr.locate_views(
            session=context.session,
            view_locate_info=xr.ViewLocateInfo(
                view_configuration_type=context.view_configuration_type,
                display_time=frame_state.predicted_display_time, space=context.space,
            ),
        )
        flags = xr.ViewStateFlags(view_state.view_state_flags)
        head = None
        if (flags & xr.ViewStateFlags.POSITION_VALID_BIT
                and flags & xr.ViewStateFlags.ORIENTATION_VALID_BIT):
            left, right = views[xr.utils.Eye.LEFT].pose, views[xr.utils.Eye.RIGHT].pose
            head = {
                "position": [(float(left.position.x)+float(right.position.x))*0.5,
                             (float(left.position.y)+float(right.position.y))*0.5,
                             (float(left.position.z)+float(right.position.z))*0.5],
                "orientation": left.orientation,
            }
        hand_poses = []
        for space in spaces:
            located = xr.locate_space(space=space, base_space=context.space,
                                      time=frame_state.predicted_display_time)
            if located.location_flags & xr.SPACE_LOCATION_POSITION_VALID_BIT:
                p = located.pose.position
                hand_poses.append({"position": [float(p.x), float(p.y), float(p.z)]})
            else:
                hand_poses.append(None)
        move = xr.get_action_state_vector2f(
            session=context.session,
            get_info=xr.ActionStateGetInfo(action=move_action, subaction_path=hands[0]),
        )
        movement = ([float(move.current_state.x), float(move.current_state.y)]
                    if move.is_active else [0.0, 0.0])
        buttons = {}
        for name, action in actions.items():
            hand_index = 1 if name in ("attack", "fire_spell", "respawn") else 0
            state = xr.get_action_state_boolean(
                session=context.session,
                get_info=xr.ActionStateGetInfo(action=action, subaction_path=hands[hand_index]),
            )
            buttons[name] = bool(state.is_active and state.current_state)
        return head, hand_poses, movement, buttons

    def _update_root(self, head, movement, dt):
        if not head:
            return
        hp = head["position"]
        head_yaw, _ = self._head_angles(head["orientation"])
        if self.head_origin is None:
            self.head_origin = list(hp)
            self.head_origin_yaw = head_yaw
            self.base_position = list(self.position)
            self.base_yaw = self.yaw
        yaw_delta = math.atan2(math.sin(head_yaw - self.head_origin_yaw),
                              math.cos(head_yaw - self.head_origin_yaw))
        self.yaw = self.base_yaw + yaw_delta
        forward, strafe = float(movement[1]), float(movement[0])
        length = math.hypot(forward, strafe)
        if length > 1.0:
            forward, strafe = forward/length, strafe/length
        if length > 0.12:
            speed = 4.5
            self.base_position[0] += (math.sin(self.yaw)*forward + math.cos(self.yaw)*strafe) * speed * dt
            self.base_position[2] += (math.cos(self.yaw)*forward - math.sin(self.yaw)*strafe) * speed * dt
        local_dx = hp[0] - self.head_origin[0]
        local_forward = -(hp[2] - self.head_origin[2])
        world_dx, world_dz = self._tracking_delta(local_dx, local_forward)
        self.position[0] = self.base_position[0] + world_dx
        self.position[2] = self.base_position[2] + world_dz
        self.position[1] = self.world.terrain_height(self.position[0], self.position[2])
        if (not self.world.knocked_out and self.world.connected
                and time.monotonic() - self.last_pose_send >= 1.0/15.0):
            self.connection.send({"type": "player_state", "position": self.position,
                                  "rotation": [0.0, self.yaw, 0.0]})
            self.last_pose_send = time.monotonic()
        self._request_nearby_chunks()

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
        targets = []
        for candidate in self.world.entities.values():
            if (not candidate.get("alive", True) or candidate.get("team") != "hostile"
                    or str(candidate.get("id")) == str(entity_id)):
                continue
            p = candidate.get("position", [0,0,0])
            dx, dz = p[0]-self.position[0], p[2]-self.position[2]
            distance = math.dist(self.position, p)
            horizontal = math.hypot(dx, dz)
            facing = (dx*forward[0] + dz*forward[1]) / horizontal if horizontal > 1e-5 else 1.0
            if distance <= reach and facing > 0.35:
                targets.append((facing, distance, candidate))
        if not targets:
            self.status = "No hostile target in front and within weapon range."
            return
        target = max(targets, key=lambda item: (item[0], -item[1]))[2]
        self.connection.send({"type": "player_attack", "target_id": target["id"], "item_id": weapon})

    def _use_item(self):
        entity_id = self.world.player.get("entity_id")
        entity = self.world.entities.get(str(entity_id), {}) if entity_id is not None else {}
        item = next((value for value in entity.get("inventory", [])
                     if self.world.definitions["items"].get(value, {}).get("heal", 0) > 0), None)
        if item:
            self.connection.send({"type": "use_item", "item_id": item})

    def _cast_spell(self, spell_id):
        entity_id = self.world.player.get("entity_id")
        if entity_id is None:
            return
        message = {"type": "cast_spell", "caster_id": entity_id, "spell_id": spell_id}
        if spell_id == "heal":
            message["target_id"] = entity_id
        else:
            spell = self.world.definitions["spells"].get(spell_id, {})
            candidates = [e for e in self.world.entities.values()
                          if e.get("alive", True) and e.get("team") == "hostile"
                          and math.dist(self.position, e.get("position", [0,0,0])) <= float(spell.get("range", 24))]
            if candidates:
                target = min(candidates, key=lambda e: math.dist(self.position, e["position"]))
                message["target_id"] = target["id"]
        self.connection.send(message)

    def _handle_buttons(self, buttons):
        actions = {
            "attack": self._attack,
            "use_item": self._use_item,
            "fire_spell": lambda: self._cast_spell("fire_bolt"),
            "heal_spell": lambda: self._cast_spell("heal"),
            "respawn": lambda: self.connection.send({"type": "player_respawn"}) if self.world.knocked_out else None,
        }
        for name, callback in actions.items():
            pressed = bool(buttons.get(name, False))
            if pressed and not self.buttons.get(name, False):
                callback()
            self.buttons[name] = pressed

    def run(self):
        import xr
        from OpenGL import GL
        from xr.utils.gl import ContextObject
        from xr.utils.gl.glfw_util import GLFWOffscreenContextProvider

        self.connection.start()
        try:
            with ContextObject(
                context_provider=GLFWOffscreenContextProvider(),
                instance_create_info=xr.InstanceCreateInfo(
                    application_info=xr.ApplicationInfo(
                        application_name="Dungeon Adventure", application_version=1,
                        engine_name="Dungeon Adventure Player Client", engine_version=1,
                        api_version=xr.PYOPENXR_CURRENT_API_VERSION,
                    ),
                    enabled_extension_names=[xr.KHR_OPENGL_ENABLE_EXTENSION_NAME],
                ),
            ) as context:
                spaces = []
                try:
                    self._create_gl_resources()
                    hands, spaces, move_action, actions = self._create_actions(context, xr)
                    previous_frame = time.monotonic()
                    for frame_state in context.frame_loop():
                        now = time.monotonic()
                        dt = min(0.05, max(0.0, now - previous_frame))
                        previous_frame = now
                        self._handle_network()
                        head, self.hand_poses, movement, buttons = self._read_actions(
                            context, xr, frame_state, hands, spaces, move_action, actions
                        )
                        self._update_root(head, movement, dt)
                        self._handle_buttons(buttons)
                        self._rebuild_entities()
                        GL.glBindVertexArray(self.vao)
                        if self.terrain_dirty:
                            self._upload_buffer(GL, self.terrain_vbo, self.terrain_vertices, GL.GL_STATIC_DRAW)
                            self.terrain_dirty = False
                        self._upload_buffer(GL, self.entity_vbo, self.entity_vertices, GL.GL_DYNAMIC_DRAW)
                        GL.glBindVertexArray(0)
                        for view in context.view_loop(frame_state):
                            self._render_view(view, xr)
                finally:
                    for space in spaces:
                        xr.destroy_space(space)
                    if self.terrain_vbo or self.entity_vbo:
                        GL.glDeleteBuffers([buffer for buffer in (self.terrain_vbo, self.entity_vbo) if buffer])
                    if self.vao:
                        GL.glDeleteVertexArrays([self.vao])
                    if self.program:
                        GL.glDeleteProgram(self.program)
        finally:
            self.connection.close()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Native stereo OpenXR player client")
    parser.add_argument("--server", default=os.getenv("DND_SERVER_URL", DEFAULT_SERVER))
    parser.add_argument("--name", default=os.getenv("DND_PLAYER_NAME", "Adventurer"))
    args = parser.parse_args()
    OpenXRImmersiveClient(args.server, args.name).run()


if __name__ == "__main__":
    main()
