from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from main import World


class EditorWorldPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "campaign_world.json"

    def tearDown(self):
        self.tempdir.cleanup()

    def test_atomic_save_and_reload_preserves_editor_state(self):
        world = World()
        world.heights[12, 19] = 2.5
        entity = world.spawn("goblin", (3.0, 1.0, -4.0))
        entity.health = 17
        entity.ai = "wander"
        entity.visual = {"color": "#78a85b", "scale": 0.9}

        world.save(self.path)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

        loaded = World()
        loaded.load(self.path)
        self.assertAlmostEqual(float(loaded.heights[12, 19]), 2.5)
        self.assertEqual(len(loaded.entities), 1)
        self.assertEqual(loaded.entities[0].id, entity.id)
        self.assertEqual(loaded.entities[0].position, [3.0, 1.0, -4.0])
        self.assertEqual(loaded.entities[0].health, 17)
        self.assertEqual(loaded.entities[0].ai, "wander")
        self.assertEqual(loaded.entities[0].visual, {"color": "#78a85b", "scale": 0.9})
        self.assertEqual(loaded.next_id, 2)

    def test_invalid_load_does_not_partially_replace_current_world(self):
        world = World()
        world.heights[0, 0] = 7.0
        existing = world.spawn("guard", (1.0, 0.0, 2.0))
        invalid_heights = np.zeros((65, 65), dtype=float)
        invalid_heights[0, 0] = float("nan")
        self.path.write_text(json.dumps({
            "format_version": 1,
            "terrain": {"heights": invalid_heights.tolist()},
            "entities": [],
            "next_entity_id": 1,
        }), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "terrain dimensions or values"):
            world.load(self.path)
        self.assertEqual(float(world.heights[0, 0]), 7.0)
        self.assertEqual([entity.id for entity in world.entities], [existing.id])

    def test_invalid_save_does_not_overwrite_previous_file(self):
        world = World()
        world.heights[0, 0] = float("inf")
        self.path.write_text("keep this save", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "invalid terrain"):
            world.save(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "keep this save")


if __name__ == "__main__":
    unittest.main()
