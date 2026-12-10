# Dungeon Master Studio

A custom Python 3D Dungeon Master editor for a multiplayer fantasy sandbox. **This project does not use a game engine.** It uses Pygame for the window/input layer and PyOpenGL for direct OpenGL rendering.

## Current prototype

- Free-flying 3D editor camera.
- Procedural sculptable heightmap terrain.
- Raise, lower, smooth, and flatten brushes.
- Spawn simple goblin, guard, and training-dummy placeholders.
- Save/load terrain and entity data as JSON.
- No Godot, Unity, Unreal, or embedded engine.

## Requirements

- Python 3.10+
- A desktop system with OpenGL 2.1 or newer drivers.

## Install and run

```bash
python -m pip install -r requirements.txt
python main.py
```

On Windows, run these commands from the repository directory. If the OpenGL window fails to open, update the graphics driver.

## Controls

- **W/A/S/D** — move the editor camera
- **Q / E** — fly down / up
- **Hold right mouse button** — look around
- **Mouse wheel** — adjust camera movement speed
- **Left-click terrain** — apply selected sculpt brush
- **1 / 2 / 3 / 4** — Raise / Lower / Smooth / Flatten
- **[ / ]** — decrease / increase brush radius
- **- / +** — decrease / increase brush strength
- **F5** — save world
- **F9** — load world
- **Esc** — release mouse capture / quit from menu

The left-side editor panel also contains tool and entity-spawn buttons.

## Save data

World files are saved under `worlds/` in the project directory. The default world is `worlds/campaign_world.json`.

## Architecture direction

```text
Python Dungeon Master Studio
  ├── Custom OpenGL renderer
  ├── Free-fly editor camera
  ├── Terrain chunk/heightmap system (prototype: one heightmap)
  ├── Entity & AI director (spawn placeholders first)
  ├── Item / spell / creature authoring tools
  └── Campaign manager
             |
      Versioned JSON protocol
             |
  Authoritative session server
             |
  Engine-independent VR client(s)
```

The future VR client should not need to load Python classes or engine resources. It should consume stable entity IDs, transforms, stats, and gameplay events through a documented network protocol.

## Roadmap

1. **Editor foundation (this commit):** camera, terrain sculpting, entity placeholders, save/load.
2. Terrain chunk streaming, proper ray/triangle picking, undo/redo, materials and lighting.
3. Entity selection, direct possession, AI behavior trees/state machines.
4. Weapon, monster, spell, item, and ability authoring.
5. Authoritative multiplayer server and versioned client protocol.
6. VR-client integration with the separate VR developer's engine.

## Important prototype limitations

This is an early renderer/editor foundation, not a finished realistic game. The terrain is currently a single heightmap; spawned entities are simple placeholder meshes; NPC AI, possession, multiplayer, and custom asset authoring are planned but not implemented. Large-world streaming and production-quality shadows/materials will be added incrementally.
