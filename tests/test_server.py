from __future__ import annotations

import asyncio
import json
import math
import tempfile
import unittest
from pathlib import Path

import websockets
from unittest.mock import patch

import server


class FakeSocket:
    def __init__(self):
        self.messages = []
        self.closed = False

    async def send(self, payload):
        self.messages.append(json.loads(payload))

    async def close(self, **kwargs):
        self.closed = True


class ServerProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.world_path = Path(self.tempdir.name) / "world.json"
        self.path_patch = patch.object(server, "WORLD_PATH", self.world_path)
        self.path_patch.start()
        self.token_patch = patch.object(server, "DM_TOKEN", "test-only-secret")
        self.token_patch.start()
        self.session = server.Session()
        self.dm = FakeSocket()
        self.player = FakeSocket()
        await self.session.handle(self.dm, json.dumps({
            "type": "hello", "role": "dm", "name": "Test DM", "token": "test-only-secret"
        }))
        await self.session.handle(self.player, json.dumps({
            "type": "hello", "role": "player", "name": "Test Player"
        }))

    async def asyncTearDown(self):
        self.token_patch.stop()
        self.path_patch.stop()
        self.tempdir.cleanup()

    async def test_real_websocket_handshake_and_ping(self):
        async with websockets.serve(self.session.connection, "127.0.0.1", 0,
                                    max_size=server.MAX_MESSAGE_BYTES) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(json.dumps({
                    "type": "hello", "role": "player", "name": "Network Player"
                }))
                welcome = json.loads(await ws.recv())
                self.assertEqual(welcome["type"], "welcome")
                self.assertEqual(welcome["role"], "player")
                await ws.send(json.dumps({"type": "ping", "time": 12345}))
                pong = None
                for _ in range(3):
                    message = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
                    if message.get("type") == "pong":
                        pong = message
                        break
                self.assertIsNotNone(pong)
                self.assertEqual(pong["time"], 12345)
                self.assertIsInstance(pong["server_time"], (int, float))

    async def test_real_websocket_replicates_player_and_dm_world_changes(self):
        async with websockets.serve(self.session.connection, "127.0.0.1", 0,
                                    max_size=server.MAX_MESSAGE_BYTES) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as dm_ws:
                await dm_ws.send(json.dumps({
                    "type": "hello", "role": "dm", "name": "Network DM",
                    "token": "test-only-secret"
                }))
                self.assertEqual(json.loads(await dm_ws.recv())["type"], "welcome")
                async with websockets.connect(f"ws://127.0.0.1:{port}") as player_ws:
                    await player_ws.send(json.dumps({
                        "type": "hello", "role": "player", "name": "Network Player"
                    }))
                    self.assertEqual(json.loads(await player_ws.recv())["type"], "welcome")
                    await player_ws.send(json.dumps({
                        "type": "player_state", "position": [1.0, 0.0, 1.0],
                        "rotation": [0.0, 0.5, 0.0]
                    }))
                    player_state = None
                    for _ in range(4):
                        message = json.loads(await asyncio.wait_for(dm_ws.recv(), timeout=2))
                        if message.get("event") == "player_state":
                            player_state = message["data"]
                            break
                    self.assertIsNotNone(player_state)
                    self.assertEqual(player_state["position"], [1.0, 0.0, 1.0])

                    await dm_ws.send(json.dumps({
                        "type": "spawn", "creature_id": "goblin", "position": [5.0, 0.0, 5.0]
                    }))
                    spawned = None
                    for _ in range(4):
                        message = json.loads(await asyncio.wait_for(player_ws.recv(), timeout=2))
                        if message.get("event") == "entity_spawned":
                            spawned = message["data"]["entity"]
                            break
                    self.assertIsNotNone(spawned)
                    self.assertEqual(spawned["definition_id"], "goblin")

    async def test_real_websocket_rejects_invalid_dm_token(self):
        async with websockets.serve(self.session.connection, "127.0.0.1", 0,
                                    max_size=server.MAX_MESSAGE_BYTES) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(json.dumps({
                    "type": "hello", "role": "dm", "name": "Unauthorized",
                    "token": "wrong-token"
                }))
                response = json.loads(await ws.recv())
                self.assertEqual(response["type"], "error")
                self.assertEqual(response["code"], "AUTH_FAILED")
                with self.assertRaises(websockets.ConnectionClosed):
                    await ws.recv()

    async def test_hello_assigns_roles_and_snapshot(self):
        welcome = self.player.messages[0]
        self.assertEqual(welcome["type"], "welcome")
        self.assertEqual(welcome["protocol"], "dnd-vr/1")
        self.assertEqual(welcome["role"], "player")
        self.assertIn("terrain", welcome["world"])

    async def test_spawn_and_ai_mode(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [1, 0, 2]
        }))
        entity = self.session.world["entities"]["1"]
        self.assertEqual(entity["definition_id"], "goblin")
        await self.session.handle(self.dm, json.dumps({
            "type": "set_ai", "entity_id": 1, "mode": "wander"
        }))
        self.assertEqual(entity["ai_mode"], "wander")

    async def test_player_cannot_issue_dm_command(self):
        with self.assertRaisesRegex(ValueError, "requires Dungeon Master permission"):
            await self.session.handle(self.player, json.dumps({
                "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
            }))
        self.assertEqual(len(self.session.world["entities"]), 0)

    async def test_terrain_patch_and_snapshot(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_patch", "x": 2, "z": 3, "heights": [[1.5, 2.5], [3.5, 4.5]]
        }))
        heights = self.session.world["terrain"]["heights"]
        self.assertEqual(heights[3][2:4], [1.5, 2.5])
        self.assertEqual(heights[4][2:4], [3.5, 4.5])

    async def test_dirty_campaign_autosaves_without_manual_save_command(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "wolf", "position": [4, 0, 5]
        }))
        self.assertTrue(self.session.dirty)
        self.assertFalse(self.world_path.exists())
        self.session.last_saved_at = server.time.monotonic() - 6.0
        self.assertTrue(await self.session.save_if_dirty())
        self.assertTrue(self.world_path.exists())
        self.assertFalse(self.session.dirty)
        reloaded = server.Session()
        self.assertIn("1", reloaded.world["entities"])
        self.assertEqual(reloaded.world["entities"]["1"]["definition_id"], "wolf")

    async def test_corrupt_terrain_values_fall_back_to_safe_default(self):
        heights = [[0.0] * 65 for _ in range(65)]
        heights[0][0] = float("nan")
        self.world_path.write_text(json.dumps({
            "terrain": {"size": 65, "spacing": 0, "heights": heights,
                        "chunks": {"1,0": {"chunk_x": 1, "chunk_z": 0,
                                           "heights": [[float("inf")] * 65 for _ in range(65)]}}},
            "entities": [
                {"id": 1, "definition_id": "goblin", "position": [float("nan"), 0, 0],
                 "health": 10, "max_health": 10},
                {"id": 2, "position": [0, 0, 0], "health": 10, "max_health": 10},
            ], "definitions": {},
        }), encoding="utf-8")
        reloaded = server.Session()
        self.assertEqual(reloaded.world["terrain"]["spacing"], 2.0)
        self.assertEqual(reloaded.world["terrain"]["heights"][0][0], 0.0)
        self.assertEqual(set(reloaded.world["terrain"]["chunks"]), {"0,0"})
        self.assertEqual(reloaded.world["entities"], {})

    async def test_load_clears_stale_session_state_and_sanitizes_saved_entities(self):
        self.world_path.write_text(json.dumps({
            "entities": [{
                "id": 4, "definition_id": "goblin", "position": [1, 0, 2],
                "rotation": [0, 0, 0], "home_position": [1, 0, 2],
                "health": 10, "max_health": 24, "inventory": ["iron_sword", ["bad"]],
                "ai_mode": "execute_unknown", "team": "untrusted-team",
                "possessed_by": "old-session-id"
            }],
            "next_entity_id": "invalid", "revision": "invalid",
            "definitions": {}
        }), encoding="utf-8")

        restored = server.Session()
        entity = restored.world["entities"]["4"]
        self.assertEqual(entity["inventory"], ["iron_sword"])
        self.assertEqual(entity["ai_mode"], "idle")
        self.assertEqual(entity["team"], "neutral")
        self.assertIsNone(entity["possessed_by"])
        self.assertEqual(restored.world["next_entity_id"], 5)
        self.assertEqual(restored.world["revision"], 0)

    async def test_autosave_failure_keeps_campaign_dirty_for_retry(self):
        blocked_parent = Path(self.tempdir.name) / "not-a-directory"
        blocked_parent.write_text("file blocks directory creation", encoding="utf-8")
        self.session.dirty = True
        with patch.object(server, "WORLD_PATH", blocked_parent / "world.json"):
            saved = await self.session.save_if_dirty(force=True)
        self.assertFalse(saved)
        self.assertTrue(self.session.dirty)

    async def test_explicit_save_failure_returns_a_server_error(self):
        blocked_parent = Path(self.tempdir.name) / "not-a-directory"
        blocked_parent.write_text("file blocks directory creation", encoding="utf-8")
        with patch.object(server, "WORLD_PATH", blocked_parent / "world.json"):
            await self.session.handle(self.dm, json.dumps({"type": "save_world"}))
        self.assertEqual(self.dm.messages[-1]["type"], "error")
        self.assertEqual(self.dm.messages[-1]["code"], "SAVE_FAILED")

    async def test_save_and_reload(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "wolf", "position": [4, 0, 5]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "define_creature", "definition_id": "crystal_drake",
            "definition": {"name": "Crystal Drake", "max_health": 180, "team": "hostile",
                           "visual": {"model_id": "crystal_drake_model", "animation_set": "dragon", "color": "#66ccff", "scale": 1.8}}
        }))
        self.session.save()
        reloaded = server.Session()
        self.assertIn("1", reloaded.world["entities"])
        self.assertEqual(reloaded.world["entities"]["1"]["definition_id"], "wolf")
        self.assertIn("crystal_drake", reloaded.world["definitions"]["creatures"])
        self.assertEqual(reloaded.world["definitions"]["creatures"]["crystal_drake"]["visual"]["model_id"], "crystal_drake_model")
        self.assertEqual(reloaded.world["definitions"]["creatures"]["crystal_drake"]["visual"]["scale"], 1.8)

    async def test_assigned_player_entity_follows_player_pose(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        self.session.clients[self.player]["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [4, 0, 5], "rotation": [0, 1.5, 0]
        }))
        entity = self.session.world["entities"]["1"]
        self.assertEqual(entity["position"], [4.0, 0.0, 5.0])
        self.assertEqual(entity["rotation"], [0.0, 1.5, 0.0])

    async def test_despawn_clears_player_assignment_and_possession(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "possess", "entity_id": 1
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "despawn", "entity_id": 1
        }))
        self.assertIsNone(self.session.world["players"][player_id]["entity_id"])
        self.assertIsNone(self.session.clients[self.dm]["entity_id"])
        self.assertNotIn("1", self.session.world["entities"])
        updates = [m for m in self.dm.messages if m.get("type") == "event"
                   and m.get("event") == "player_updated"]
        self.assertTrue(updates)
        self.assertIsNone(updates[-1]["data"]["player"]["entity_id"])

    async def test_player_attack_uses_server_inventory_and_range(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [1, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        await self.session.handle(self.player, json.dumps({
            "type": "player_attack", "target_id": 2, "item_id": "iron_sword"
        }))
        self.assertEqual(self.session.world["entities"]["2"]["health"], 12)

    async def test_player_cannot_attack_without_assigned_character(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        with self.assertRaisesRegex(ValueError, "assign a character"):
            await self.session.handle(self.player, json.dumps({
                "type": "player_attack", "target_id": 1, "item_id": "iron_sword"
            }))

    async def test_healing_spell_works_without_damage_field(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        entity = self.session.world["entities"]["1"]
        entity["health"] = 30
        await self.session.handle(self.dm, json.dumps({
            "type": "cast_spell", "caster_id": 1, "spell_id": "heal", "target_id": 1
        }))
        self.assertEqual(entity["health"], 52)
        self.assertTrue(any(m.get("type") == "event" and m.get("event") == "entity_healed"
                            and m["data"].get("amount") == 22 for m in self.dm.messages))

    async def test_player_can_cast_area_spell_as_assigned_character(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [2, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        await self.session.handle(self.player, json.dumps({
            "type": "cast_spell", "caster_id": 1, "spell_id": "frost_nova"
        }))
        self.assertEqual(self.session.world["entities"]["2"]["health"], 14)

    async def test_player_cannot_walk_through_npc_and_slides_along_it(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [1.0, 0.0, 0.0]
        }))
        player_id = self.session.clients[self.player]["id"]
        client = self.session.clients[self.player]
        client["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [1.0, 0.0, 1.0], "rotation": [0, 0, 0]
        }))
        position = self.session.world["players"][player_id]["position"]
        self.assertAlmostEqual(position[0], 0.0)
        self.assertAlmostEqual(position[2], 1.0)
        self.assertGreaterEqual(math.hypot(position[0] - 1.0, position[2]), 0.8)

    async def test_server_sends_position_correction_after_collision(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [1, 0, 0]
        }))
        self.session.clients[self.player]["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [1, 0, 1], "rotation": [0, 0, 0]
        }))
        corrections = [m for m in self.player.messages if m.get("type") == "event"
                       and m.get("event") == "player_state_corrected"]
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]["data"]["position"], [0.0, 0.0, 1.0])

    async def test_players_collide_with_each_other(self):
        second_player = FakeSocket()
        await self.session.handle(second_player, json.dumps({
            "type": "hello", "role": "player", "name": "Second Player"
        }))
        first_id = self.session.clients[self.player]["id"]
        second_id = self.session.clients[second_player]["id"]
        self.session.clients[self.player]["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [2, 0, 0], "rotation": [0, 0, 0]
        }))
        self.session.clients[second_player]["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(second_player, json.dumps({
            "type": "player_state", "position": [2, 0, 0], "rotation": [0, 0, 0]
        }))
        first = self.session.world["players"][first_id]["position"]
        second = self.session.world["players"][second_id]["position"]
        self.assertGreaterEqual(math.hypot(first[0] - second[0], first[2] - second[2]), 0.7)

    async def test_assigned_character_does_not_collide_with_its_player(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        self.session.clients[self.player]["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [2, 0, 0], "rotation": [0, 0, 0]
        }))
        self.assertEqual(self.session.world["players"][player_id]["position"], [2.0, 0.0, 0.0])
        self.assertEqual(self.session.world["entities"]["1"]["position"], [2.0, 0.0, 0.0])

    async def test_player_cannot_teleport_with_pose_update(self):
        player_id = self.session.clients[self.player]["id"]
        self.session.clients[self.player]["last_pose_time"] = server.time.monotonic()
        with self.assertRaisesRegex(ValueError, "speed limit"):
            await self.session.handle(self.player, json.dumps({
                "type": "player_state", "position": [100, 0, 0], "rotation": [0, 0, 0]
            }))
        self.assertEqual(self.session.world["players"][player_id]["position"], [0.0, 0.0, 0.0])

    async def test_movement_budget_cannot_be_reused_by_packet_spam(self):
        player_id = self.session.clients[self.player]["id"]
        client = self.session.clients[self.player]
        client["last_pose_time"] = server.time.monotonic() - 1.0
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [8, 0, 0], "rotation": [0, 0, 0]
        }))
        with self.assertRaisesRegex(ValueError, "speed limit"):
            await self.session.handle(self.player, json.dumps({
                "type": "player_state", "position": [8.1, 0, 0], "rotation": [0, 0, 0]
            }))
        self.assertEqual(self.session.world["players"][player_id]["position"], [8.0, 0.0, 0.0])

    async def test_player_cannot_move_below_terrain_surface(self):
        player_id = self.session.clients[self.player]["id"]
        self.session.world["terrain"]["heights"][32][32] = 3.0
        with self.assertRaisesRegex(ValueError, "below the terrain surface"):
            await self.session.handle(self.player, json.dumps({
                "type": "player_state", "position": [0, 2.5, 0], "rotation": [0, 0, 0]
            }))
        self.assertEqual(self.session.world["players"][player_id]["position"], [0.0, 0.0, 0.0])

    async def test_player_rotation_is_wrapped_to_radians_range(self):
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.player, json.dumps({
            "type": "player_state", "position": [0, 0, 0],
            "rotation": [0, 7 * 3.141592653589793, -5 * 3.141592653589793]
        }))
        rotation = self.session.world["players"][player_id]["rotation"]
        self.assertAlmostEqual(rotation[0], 0.0)
        self.assertAlmostEqual(rotation[1], -3.141592653589793)
        self.assertAlmostEqual(rotation[2], -3.141592653589793)
        self.assertTrue(all(-3.141592653589793 <= angle <= 3.141592653589793 for angle in rotation))

    async def test_non_finite_player_rotation_is_rejected(self):
        with self.assertRaises(ValueError):
            await self.session.handle(self.player, json.dumps({
                "type": "player_state", "position": [0, 0, 0],
                "rotation": [0, float("nan"), 0]
            }))

    async def test_knocked_out_player_cannot_move(self):
        player_id = self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["health"] = 0
        with self.assertRaisesRegex(ValueError, "Knocked-out players cannot move"):
            await self.session.handle(self.player, json.dumps({
                "type": "player_state", "position": [1, 0, 0], "rotation": [0, 0, 0]
            }))

    async def test_player_cannot_respawn_while_alive(self):
        with self.assertRaisesRegex(ValueError, "only respawn after being knocked out"):
            await self.session.handle(self.player, json.dumps({"type": "player_respawn"}))

    async def test_dm_damage_updates_assigned_player_health(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "damage", "entity_id": 1, "amount": 17
        }))
        player = self.session.world["players"][player_id]
        self.assertEqual(player["health"], 48)
        self.assertEqual(player["max_health"], 65)
        self.assertTrue(any(m.get("type") == "event" and m.get("event") == "player_health_changed"
                            and m["data"]["player"]["health"] == 48 for m in self.dm.messages))

    async def test_assigned_character_health_tracks_npc_damage_and_respawn(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        self.assertEqual(self.session.world["players"][player_id]["max_health"], 65)
        await self.session.ai_tick()
        player = self.session.world["players"][player_id]
        avatar = self.session.world["entities"]["1"]
        self.assertEqual(player["health"], avatar["health"])
        self.assertLess(avatar["health"], avatar["max_health"])
        self.assertTrue(any(m.get("type") == "event" and m.get("event") == "entity_damaged"
                            and m["data"].get("entity_id") == 1 for m in self.dm.messages))

    async def test_player_respawn_restores_health_and_character(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [3, 0, 4]
        }))
        player_id = self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": player_id, "entity_id": 1
        }))
        self.session.world["players"][player_id]["health"] = 0
        self.session.world["entities"]["1"]["health"] = 0
        self.session.world["entities"]["1"]["alive"] = False
        await self.session.handle(self.player, json.dumps({"type": "player_respawn"}))
        self.assertEqual(self.session.world["players"][player_id]["health"], 65)
        self.assertEqual(self.session.world["players"][player_id]["max_health"], 65)
        self.assertEqual(self.session.world["entities"]["1"]["health"], 65)
        self.assertTrue(self.session.world["entities"]["1"]["alive"])

    async def test_respawn_uses_current_terrain_height(self):
        player_id = self.session.clients[self.player]["id"]
        self.session.world["terrain"]["heights"][32][32] = 2.25
        self.session.world["players"][player_id]["health"] = 0
        await self.session.handle(self.player, json.dumps({"type": "player_respawn"}))
        self.assertEqual(self.session.world["players"][player_id]["position"], [0.0, 2.25, 0.0])

    async def test_character_cannot_be_assigned_to_two_players(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 0]
        }))
        first_id = self.session.clients[self.player]["id"]
        second = FakeSocket()
        await self.session.handle(second, json.dumps({
            "type": "hello", "role": "player", "name": "Second Player"
        }))
        second_id = second.messages[0]["client_id"]
        await self.session.handle(self.dm, json.dumps({
            "type": "set_player_entity", "player_id": first_id, "entity_id": 1
        }))
        with self.assertRaisesRegex(ValueError, "already assigned"):
            await self.session.handle(self.dm, json.dumps({
                "type": "set_player_entity", "player_id": second_id, "entity_id": 1
            }))

    async def test_melee_enemy_emits_slash_and_block_actions(self):
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        await self.session.handle(self.dm, json.dumps({"type":"give_item","entity_id":1,"item_id":"iron_sword"}))
        await self.session.handle(self.dm, json.dumps({"type":"equip_item","entity_id":1,"item_id":"iron_sword"}))
        player_id=self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"]=[1.5,0,0]
        self.session.world["entities"]["1"]["incoming_attack_until"]=server.time.monotonic()+2
        self.session.last_attack[ f"npc:1:{player_id}:iron_sword" ] = server.time.monotonic()-5
        await self.session.ai_tick()
        actions=[m["data"]["action"] for m in self.dm.messages if m.get("type")=="event" and m.get("event")=="combat_action"]
        self.assertIn("slash",actions)
        self.assertIn("block_start",actions)

    async def test_enemy_bow_draws_and_fires_projectile(self):
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        await self.session.handle(self.dm, json.dumps({"type":"give_item","entity_id":1,"item_id":"shortbow"}))
        await self.session.handle(self.dm, json.dumps({"type":"equip_item","entity_id":1,"item_id":"shortbow"}))
        player_id=self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"]=[8,0,0]
        await self.session.ai_tick()
        actions=[m["data"]["action"] for m in self.dm.messages if m.get("type")=="event" and m.get("event")=="combat_action"]
        shots=[m for m in self.dm.messages if m.get("type")=="event" and m.get("event")=="projectile_fired"]
        self.assertIn("bow_draw",actions)
        self.assertIn("bow_release",actions)
        self.assertTrue(shots)
        self.assertEqual(self.session.world["players"][player_id]["health"],91)

    async def test_block_reduces_damage_received_by_enemy(self):
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"guard","position":[-1,0,0]}))
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        player_id=self.session.clients[self.player]["id"]
        await self.session.handle(self.dm, json.dumps({"type":"give_item","entity_id":2,"item_id":"iron_sword"}))
        await self.session.handle(self.dm, json.dumps({"type":"equip_item","entity_id":2,"item_id":"iron_sword"}))
        await self.session.handle(self.dm, json.dumps({"type":"give_item","entity_id":1,"item_id":"iron_sword"}))
        await self.session.handle(self.dm, json.dumps({"type":"set_player_entity","player_id":player_id,"entity_id":1}))
        target=self.session.entity(2)
        target["blocking_until"]=server.time.monotonic()+2
        await self.session.handle(self.player,json.dumps({"type":"player_attack","target_id":2,"item_id":"iron_sword"}))
        self.assertEqual(target["health"],21.6)

    async def test_enemy_dodges_after_being_hit(self):
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        await self.session.handle(self.dm, json.dumps({"type":"give_item","entity_id":1,"item_id":"iron_sword"}))
        await self.session.handle(self.dm, json.dumps({"type":"equip_item","entity_id":1,"item_id":"iron_sword"}))
        player_id=self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"]=[1.5,0,0]
        self.session.world["entities"]["1"]["last_hit_time"]=server.time.monotonic()
        self.session.world["entities"]["1"]["health"]=15
        before=list(self.session.world["entities"]["1"]["position"])
        await self.session.ai_tick()
        entity=self.session.world["entities"]["1"]
        self.assertNotEqual(entity["position"],before)
        self.assertTrue(any(m.get("type")=="event" and m.get("event")=="combat_action"
                            and m["data"].get("action")=="dodge" for m in self.dm.messages))

    async def test_enemy_switches_to_melee_when_player_closes_in(self):
        await self.session.handle(self.dm, json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        for item_id in ("shortbow","iron_sword"):
            await self.session.handle(self.dm,json.dumps({"type":"give_item","entity_id":1,"item_id":item_id}))
        await self.session.handle(self.dm,json.dumps({"type":"equip_item","entity_id":1,"item_id":"shortbow"}))
        player_id=self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"]=[2.0,0,0]
        await self.session.ai_tick()
        self.assertEqual(self.session.world["entities"]["1"]["equipped_weapon"],"iron_sword")
        self.assertTrue(any(m.get("type")=="event" and m.get("event")=="equipment_changed"
                            and m["data"].get("reason")=="ai_range_switch" for m in self.dm.messages))

    async def test_low_health_melee_enemy_retreats(self):
        await self.session.handle(self.dm,json.dumps({"type":"spawn","creature_id":"goblin","position":[0,0,0]}))
        await self.session.handle(self.dm,json.dumps({"type":"give_item","entity_id":1,"item_id":"iron_sword"}))
        player_id=self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"]=[2.0,0,0]
        enemy=self.session.world["entities"]["1"]
        enemy["health"]=5
        await self.session.ai_tick()
        self.assertGreater(server.distance(enemy["position"],[2.0,0,0]),2.0)
        self.assertTrue(any(m.get("type")=="event" and m.get("event")=="combat_action"
                            and m["data"].get("action")=="retreat" for m in self.dm.messages))

    async def test_npc_movement_marks_campaign_dirty_for_autosave(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "set_ai", "entity_id": 1, "mode": "wander"
        }))
        enemy = self.session.world["entities"]["1"]
        enemy["wander_target"] = [10.0, 0.0, 0.0]
        self.session.dirty = False
        before = list(enemy["position"])
        await self.session.ai_tick()
        self.assertNotEqual(enemy["position"], before)
        self.assertTrue(self.session.dirty)

    async def test_archer_strafing_marks_campaign_dirty_for_autosave(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "shortbow"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "equip_item", "entity_id": 1, "item_id": "shortbow"
        }))
        player_id = self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"] = [8.0, 0.0, 0.0]
        self.session.last_attack[f"npc:1:{player_id}:shortbow"] = server.time.monotonic()
        enemy = self.session.world["entities"]["1"]
        before = list(enemy["position"])
        self.session.dirty = False
        await self.session.ai_tick()
        self.assertNotEqual(enemy["position"], before)
        self.assertTrue(self.session.dirty)

    async def test_npc_threat_decays_over_time(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        player_id = self.session.clients[self.player]["id"]
        enemy = self.session.world["entities"]["1"]
        enemy["threat"] = {player_id: 100.0}
        self.session.world["players"][player_id]["position"] = [50, 0, 0]
        await self.session.ai_tick()
        self.assertLess(enemy["threat"][player_id], 100.0)
        self.assertGreater(enemy["threat"][player_id], 0.0)

    async def test_friendly_companion_protects_player_from_hostile(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "guard", "position": [0, 0, 1]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [2, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "set_ai", "entity_id": 1, "mode": "friendly"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "equip_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        player_id = self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"] = [0, 0, 0]
        enemy = self.session.world["entities"]["2"]
        enemy["position"] = [1.5, 0, 0]
        before = enemy["health"]
        self.session.last_attack["friendly:1:2:iron_sword"] = server.time.monotonic() - 5
        await self.session.ai_tick()
        self.assertLess(enemy["health"], before)
        self.assertTrue(any(m.get("type") == "event" and m.get("event") == "npc_attack"
                            and m["data"].get("attack_type") == "companion" for m in self.dm.messages))

    async def test_enemy_equips_and_uses_inventory_weapon(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "equip_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "set_ai", "entity_id": 1, "mode": "hostile"
        }))
        player_id = self.session.clients[self.player]["id"]
        self.session.world["players"][player_id]["position"] = [1.5, 0, 0]
        await self.session.ai_tick()
        self.assertEqual(self.session.world["entities"]["1"]["equipped_weapon"], "iron_sword")
        self.assertEqual(self.session.world["players"][player_id]["health"], 88)
        self.assertTrue(any(m.get("event") == "npc_attack" for m in self.dm.messages if m.get("type") == "event"))

    async def test_enemy_auto_equips_best_owned_weapon(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "wooden_staff"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "iron_sword"
        }))
        weapon_id, weapon = self.session._equipped_weapon(self.session.world["entities"]["1"])
        self.assertEqual(weapon_id, "iron_sword")
        self.assertEqual(weapon["damage"], 12)

    async def test_custom_bow_definition_preserves_ranged_weapon_settings(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "define_item", "definition_id": "storm_bow",
            "definition": {"name": "Storm Bow", "type": "weapon", "weapon_class": "bow",
                           "damage": 16, "range": 32, "cooldown": 1.2,
                           "projectile_speed": 35, "visual": {"model_id": "storm_bow"}}
        }))
        item = self.session.world["definitions"]["items"]["storm_bow"]
        self.assertEqual(item["weapon_class"], "bow")
        self.assertEqual(item["cooldown"], 1.2)
        self.assertEqual(item["projectile_speed"], 35.0)
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "storm_bow"
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "equip_item", "entity_id": 1, "item_id": "storm_bow"
        }))
        self.assertEqual(self.session._equipped_weapon(self.session.entity(1))[0], "storm_bow")

    async def test_custom_weapon_rejects_unknown_weapon_class(self):
        with self.assertRaisesRegex(ValueError, "weapon_class must be melee or bow"):
            await self.session.handle(self.dm, json.dumps({
                "type": "define_item", "definition_id": "odd_weapon",
                "definition": {"name": "Odd Weapon", "type": "weapon", "weapon_class": "laser"}
            }))

    async def test_cannot_equip_unowned_or_non_weapon_item(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        with self.assertRaisesRegex(ValueError, "does not own"):
            await self.session.handle(self.dm, json.dumps({
                "type": "equip_item", "entity_id": 1, "item_id": "iron_sword"
            }))
        await self.session.handle(self.dm, json.dumps({
            "type": "give_item", "entity_id": 1, "item_id": "health_potion"
        }))
        with self.assertRaisesRegex(ValueError, "Only owned weapons"):
            await self.session.handle(self.dm, json.dumps({
                "type": "equip_item", "entity_id": 1, "item_id": "health_potion"
            }))

    async def test_hostile_ai_attacks_player_in_range(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "set_ai", "entity_id": 1, "mode": "hostile"
        }))
        await self.session.ai_tick()
        player_id = self.session.clients[self.player]["id"]
        self.assertLess(self.session.world["players"][player_id]["health"], 100)

    async def test_new_chunk_inherits_neighbor_edge_height(self):
        self.session.world["terrain"]["heights"][32][64] = 2.75
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_chunk_create", "chunk_x": 1, "chunk_z": 0
        }))
        edge = self.session.world["terrain"]["chunks"]["1,0"]["heights"][32][0]
        self.assertEqual(edge, 2.75)

    async def test_world_snapshot_only_includes_center_chunk_and_chunk_index(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_chunk_create", "chunk_x": 2, "chunk_z": 1
        }))
        snapshot = self.session.snapshot_world()
        self.assertEqual(set(snapshot["terrain"]["chunks"]), {"0,0"})
        self.assertIn("2,1", snapshot["terrain"]["available_chunks"])

    async def test_chunked_terrain_create_patch_and_stream_request(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_chunk_create", "chunk_x": 1, "chunk_z": -1
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_chunk_patch", "chunk_x": 1, "chunk_z": -1,
            "x": 2, "z": 3, "heights": [[4.5, 5.5], [6.5, 7.5]]
        }))
        await self.session.handle(self.player, json.dumps({
            "type": "request_chunks", "chunks": [[1, -1]]
        }))
        response = self.player.messages[-1]
        self.assertEqual(response["type"], "terrain_chunks")
        self.assertEqual(response["chunks"]["1,-1"]["heights"][3][2:4], [4.5, 5.5])
        self.session.save()
        reloaded = server.Session()
        self.assertIn("1,-1", reloaded.world["terrain"]["chunks"])
        self.assertEqual(reloaded.world["terrain"]["chunks"]["1,-1"]["heights"][4][3], 7.5)

    async def test_entity_collision_separates_overlapping_creatures(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "wolf", "position": [0, 0, 0]
        }))
        changed = self.session.resolve_entity_collisions()
        first = self.session.world["entities"]["1"]["position"]
        second = self.session.world["entities"]["2"]["position"]
        self.assertIn(1, changed)
        self.assertGreaterEqual(server.distance(first, second), 0.89)

    async def test_terrain_sculpt_repositions_entities_to_ground(self):
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        await self.session.handle(self.dm, json.dumps({
            "type": "terrain_patch", "x": 32, "z": 32, "heights": [[2.25]]
        }))
        self.assertAlmostEqual(self.session.world["entities"]["1"]["position"][1], 2.25)

    async def test_ai_movement_snaps_to_terrain_height(self):
        self.session.world["terrain"]["heights"][32][32] = 3.0
        await self.session.handle(self.dm, json.dumps({
            "type": "spawn", "creature_id": "goblin", "position": [0, 0, 0]
        }))
        self.assertAlmostEqual(self.session.world["entities"]["1"]["position"][1], 3.0)

    async def test_duplicate_hello_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "already authenticated"):
            await self.session.handle(self.player, json.dumps({
                "type": "hello", "role": "player", "name": "Duplicate"
            }))

    async def test_invalid_vector_is_rejected(self):
        with self.assertRaises(ValueError):
            server.vec3([0, float("nan"), 0])


if __name__ == "__main__":
    unittest.main()
