import asyncio
import json
import math
import unittest

import websockets

from vr_client import PROTOCOL, PlayerConnection, WorldState, VRPreview
from openxr_immersive import OpenXRImmersiveClient


def flat_chunk(height=0.0):
    return {
        "chunk_x": 0, "chunk_z": 0, "size": 65, "spacing": 2.0,
        "heights": [[height for _ in range(65)] for _ in range(65)],
    }


class WorldStateTests(unittest.TestCase):
    def setUp(self):
        self.state = WorldState()
        self.state.load_snapshot({
            "revision": 10,
            "entities": {"1": {
                "id": 1, "definition_id": "goblin", "position": [2, 0, 3],
                "rotation": [0, 0, 0], "health": 24, "alive": True, "team": "hostile",
            }},
            "players": {"player-a": {
                "id": "player-a", "name": "Avery", "position": [0, 0, 0],
                "rotation": [0, 0, 0], "health": 90, "max_health": 100,
                "entity_id": None,
            }},
            "definitions": {
                "creatures": {"goblin": {"name": "Goblin"}},
                "items": {}, "spells": {},
            },
            "terrain": {
                "chunks": {"0,0": flat_chunk()},
                "available_chunks": ["0,0"],
            },
        }, "player-a")

    def test_headset_quaternion_converts_to_yaw_and_pitch(self):
        yaw, pitch = VRPreview._head_angles([0.0, 0.0, 0.0, 1.0])
        self.assertAlmostEqual(yaw, 0.0)
        self.assertAlmostEqual(pitch, 0.0)
        half = math.pi / 4.0
        yaw, pitch = VRPreview._head_angles([0.0, math.sin(half), 0.0, math.cos(half)])
        self.assertAlmostEqual(yaw, -math.pi / 2.0)
        self.assertAlmostEqual(pitch, 0.0)

    def test_server_correction_keeps_openxr_room_origin_aligned(self):
        preview = VRPreview.__new__(VRPreview)
        preview.position = [1.0, 0.0, 1.0]
        preview.openxr = object()
        preview.xr_base_position = [1.0, 0.0, 1.0]
        preview.xr_origin = [0.0, 1.6, 0.0]
        preview._sync_root_from_server([2.0, 0.0, 3.0])
        self.assertEqual(preview.xr_base_position, [2.0, 0.0, 3.0])
        preview._sync_root_from_server([0.0, 0.0, 0.0], recenter_tracking=True)
        self.assertIsNone(preview.xr_origin)
        self.assertIsNone(preview.xr_base_position)

    def test_openxr_buttons_dispatch_only_on_press_edges(self):
        class FakeTracking:
            def __init__(self):
                self.buttons = {"attack": True, "use_item": False,
                                "fire_spell": False, "heal_spell": False}
            def latest(self):
                return {"buttons": self.buttons}

        preview = VRPreview.__new__(VRPreview)
        preview.openxr = FakeTracking()
        preview.xr_button_state = {}
        calls = []
        preview._attack = lambda: calls.append("attack")
        preview._use_potion = lambda: calls.append("use_item")
        preview._cast_spell = lambda spell: calls.append(spell)
        preview._handle_openxr_buttons()
        preview._handle_openxr_buttons()
        self.assertEqual(calls, ["attack"])
        preview.openxr.buttons["attack"] = False
        preview._handle_openxr_buttons()
        preview.openxr.buttons["attack"] = True
        preview._handle_openxr_buttons()
        self.assertEqual(calls, ["attack", "attack"])

    def test_player_reconnect_discards_queued_commands_from_old_session(self):
        connection = PlayerConnection("ws://127.0.0.1:8765", "Test Player")
        connection.outgoing = asyncio.Queue()
        connection.outgoing.put_nowait({"type": "player_attack", "target_id": 99, "item_id": "iron_sword"})
        connection.outgoing.put_nowait({"type": "player_respawn"})
        connection._discard_pending_messages()
        self.assertTrue(connection.outgoing.empty())

    def test_immersive_camera_orientation_inherits_character_world_heading(self):
        class Quaternion:
            def __init__(self):
                self.x = self.y = self.z = self.w = 0.0
        class FakeXR:
            Quaternionf = Quaternion

        client = OpenXRImmersiveClient.__new__(OpenXRImmersiveClient)
        client.head_origin_yaw = 0.0
        client.base_yaw = math.pi / 2.0
        orientation = Quaternion()
        orientation.w = 1.0
        world = client._world_orientation(orientation, FakeXR)
        self.assertAlmostEqual(world.y, -math.sqrt(0.5), places=6)
        self.assertAlmostEqual(world.w, math.sqrt(0.5), places=6)

    def test_immersive_roomscale_offsets_follow_calibrated_heading(self):
        client = OpenXRImmersiveClient.__new__(OpenXRImmersiveClient)
        client.base_yaw = math.pi / 2.0
        dx, dz = client._tracking_delta(0.0, 1.0)
        self.assertAlmostEqual(dx, 1.0, places=6)
        self.assertAlmostEqual(dz, 0.0, places=6)
        dx, dz = client._tracking_delta(1.0, 0.0)
        self.assertAlmostEqual(dx, 0.0, places=6)
        self.assertAlmostEqual(dz, -1.0, places=6)

    def test_immersive_root_correction_reconciles_roomscale_base(self):
        client = OpenXRImmersiveClient.__new__(OpenXRImmersiveClient)
        client.position = [1.0, 0.0, 1.0]
        client.base_position = [1.0, 0.0, 1.0]
        client._sync_root([2.0, 0.0, 3.0])
        self.assertEqual(client.base_position, [2.0, 0.0, 3.0])
        client._sync_root([0.0, 0.0, 0.0], recenter=True)
        self.assertIsNone(client.base_position)
        self.assertIsNone(client.head_origin)

    def test_immersive_terrain_mesh_builds_triangles_and_marks_dirty(self):
        client = OpenXRImmersiveClient.__new__(OpenXRImmersiveClient)
        client.world = self.state
        client.terrain_dirty = False
        client._rebuild_terrain()
        self.assertTrue(client.terrain_dirty)
        self.assertEqual(client.terrain_vertices.shape, (64 * 64 * 6, 6))
        self.assertAlmostEqual(float(client.terrain_vertices[0][2]), 64.0)

    def test_immersive_character_box_has_triangle_vertices_and_z_conversion(self):
        vertices = []
        OpenXRImmersiveClient._append_box(
            vertices, center=(1.0, 2.0, 3.0), size=(2.0, 2.0, 2.0),
            color=(1.0, 0.0, 0.0), yaw=0.0,
        )
        self.assertEqual(len(vertices), 36)
        self.assertEqual(vertices[0][2], -2.0)
        self.assertEqual(vertices[0][3:], (1.0, 0.0, 0.0))

    def test_snapshot_builds_local_player_and_world(self):
        self.assertEqual(self.state.player["health"], 90)
        self.assertIn("1", self.state.entities)
        self.assertEqual(self.state.available_chunks, ["0,0"])

    def test_entity_spawn_move_damage_and_despawn(self):
        self.assertTrue(self.state.apply_event("entity_spawned", {
            "entity": {"id": 2, "position": [5, 0, 5], "alive": True}
        }, 11))
        self.assertTrue(self.state.apply_event("entity_state", {
            "entity_id": 2, "position": [6, 0, 5], "rotation": [0, 1, 0]
        }))
        self.assertEqual(self.state.entities["2"]["position"], [6, 0, 5])
        self.assertTrue(self.state.apply_event("entity_damaged", {
            "entity_id": 2, "health": 0, "alive": False
        }, 12))
        self.assertFalse(self.state.entities["2"]["alive"])
        self.assertTrue(self.state.apply_event("entity_despawned", {"entity_id": 2}, 13))
        self.assertNotIn("2", self.state.entities)

    def test_stale_revision_is_ignored(self):
        self.assertTrue(self.state.apply_event("entity_despawned", {"entity_id": 1}, 9))
        self.assertIn("1", self.state.entities)
        self.assertEqual(self.state.revision, 10)

    def test_revision_gap_requests_resynchronization(self):
        self.assertFalse(self.state.apply_event("entity_despawned", {"entity_id": 1}, 12))
        self.assertIn("1", self.state.entities)
        self.assertEqual(self.state.revision, 10)

    def test_player_correction_and_health_events_update_local_player(self):
        self.assertTrue(self.state.apply_event("player_state_corrected", {
            "player_id": "player-a", "position": [1, 0, 2],
            "rotation": [0, 1.5, 0],
        }))
        self.assertEqual(self.state.player["position"], [1, 0, 2])
        self.assertTrue(self.state.apply_event("player_damaged", {
            "client_id": "player-a", "health": 0, "knocked_out": True,
        }))
        self.assertTrue(self.state.knocked_out)
        self.assertTrue(self.state.apply_event("player_respawned", {
            "player": {"id": "player-a", "health": 100, "max_health": 100,
                       "position": [0, 0, 0], "rotation": [0, 0, 0]},
        }))
        self.assertFalse(self.state.knocked_out)

    def test_terrain_height_uses_bilinear_chunk_sampling(self):
        chunk = flat_chunk()
        for z in range(65):
            for x in range(65):
                chunk["heights"][z][x] = float(x + z)
        self.state.chunks["0,0"] = chunk
        self.assertAlmostEqual(self.state.terrain_height(-63, -63), 1.0)
        self.assertAlmostEqual(self.state.terrain_height(-62, -62), 2.0)

    def test_terrain_patch_updates_chunk_data(self):
        self.state.apply_event("terrain_chunk_changed", {
            "key": "0,0", "x": 2, "z": 3, "heights": [[7.0, 8.0], [9.0, 10.0]],
        })
        self.assertEqual(self.state.chunks["0,0"]["heights"][3][2:4], [7.0, 8.0])
        self.assertEqual(self.state.chunks["0,0"]["heights"][4][2:4], [9.0, 10.0])

    def test_player_presence_and_entity_inventory_events(self):
        self.state.apply_event("player_joined", {
            "client_id": "player-b", "name": "Morgan", "role": "player",
        }, 11)
        self.assertIn("player-b", self.state.players)
        self.state.apply_event("player_state", {
            "id": "player-b", "position": [3, 0, 4], "rotation": [0, 0, 0],
            "health": 100, "max_health": 100, "entity_id": None,
        })
        self.assertEqual(self.state.players["player-b"]["position"], [3, 0, 4])
        self.state.apply_event("inventory_changed", {
            "entity_id": 1, "inventory": ["iron_sword", "health_potion"],
        })
        self.state.apply_event("equipment_changed", {
            "entity_id": 1, "equipped_weapon": "iron_sword",
        })
        self.assertEqual(self.state.entities["1"]["inventory"], ["iron_sword", "health_potion"])
        self.assertEqual(self.state.entities["1"]["equipped_weapon"], "iron_sword")
        self.state.apply_event("client_left", {"client_id": "player-b"})
        self.assertNotIn("player-b", self.state.players)

    def test_definition_updates_are_routed_by_category(self):
        self.state.apply_event("definition_updated", {
            "category": "spell", "id": "arc_bolt",
            "definition": {"name": "Arc Bolt", "damage": 12},
        }, 11)
        self.assertEqual(self.state.definitions["spells"]["arc_bolt"]["damage"], 12)


class PlayerConnectionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_player_client_sends_handshake_and_receives_welcome(self):
        handshakes = []

        async def handler(websocket):
            handshakes.append(json.loads(await websocket.recv()))
            await websocket.send(json.dumps({
                "type": "welcome", "protocol": PROTOCOL, "client_id": "player-test",
                "world": {
                    "revision": 0, "entities": {},
                    "players": {"player-test": {
                        "id": "player-test", "position": [0, 0, 0],
                        "rotation": [0, 0, 0], "health": 100, "max_health": 100,
                        "entity_id": None,
                    }},
                    "definitions": {"creatures": {}, "items": {}, "spells": {}},
                    "terrain": {"chunks": {}, "available_chunks": []},
                },
            }))
            await websocket.wait_closed()

        server = await websockets.serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = PlayerConnection(f"ws://127.0.0.1:{port}", "Integration Tester")
        received = []
        try:
            client.start()
            for _ in range(100):
                received.extend(client.poll())
                if any(message.get("type") == "welcome" for message in received):
                    break
                await asyncio.sleep(0.02)
            welcome = next((m for m in received if m.get("type") == "welcome"), None)
            self.assertIsNotNone(welcome)
            for _ in range(20):
                if client.connected.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(client.connected.is_set())
            self.assertEqual(handshakes, [{
                "type": "hello", "role": "player", "name": "Integration Tester",
            }])
        finally:
            client.close()
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
