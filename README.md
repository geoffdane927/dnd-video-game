# Dungeon Master Studio

A Python-based Dungeon Master editor and authoritative multiplayer server for a fantasy sandbox. **No game engine is used.** The desktop editor uses Pygame for window/input and PyOpenGL for direct OpenGL rendering. The session server uses Python asyncio and WebSockets. VR clients can be written in any engine or language.

## What is included

- Free-flying 3D Dungeon Master camera.
- Procedural heightmap terrain with raise, lower, smooth, and flatten brushes.
- Persistent 65x65 terrain chunks with server-side creation, patching, and client streaming requests.
- Goblin, guard, and training-dummy editor placeholders.
- JSON world save/load.
- Authoritative WebSocket multiplayer server with player sessions, snapshots, ordered world revisions, chat, player pose replication, and DM authentication.
- Server commands for spawning/despawning creatures, AI mode changes, direct possession/release, entity movement/damage, terrain patches, inventory grants, and spell casting.
- Runtime creature, item, and spell definitions.
- Basic server-side terrain grounding and entity-to-entity separation for NPCs.
- Server-side NPC wander/follow behavior plus tactical hostile combat: threat-based targeting, reactive blocking, dodging, retreat, range-aware weapon switching, and archer strafing.
- Command-line Dungeon Master client for testing without a VR headset.
- Full engine-independent VR networking contract in [vr_protocol.md](vr_protocol.md).

## Requirements

- Python 3.10–3.12 recommended.
- Desktop OpenGL 2.1+ driver for the editor.
- A local network connection for multiplayer.

## Install

Windows:

\`\`\`powershell
git clone https://github.com/geoffdane927/dnd-video-game.git
cd dnd-video-game
py -m venv .venv
.venv\Scripts\activate
py -m pip install --upgrade pip
py -m pip install -r requirements.txt
\`\`\`

Linux:

\`\`\`bash
git clone https://github.com/geoffdane927/dnd-video-game.git
cd dnd-video-game
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
\`\`\`

## Quick start on Windows

After installing dependencies and activating `.venv`, run:

```powershell
.\start_windows.ps1
```

This starts the server in a separate PowerShell process, generates a temporary DM token, and launches the live-connected graphical editor. Keep the server window open while using the editor or VR clients. The server binds to the LAN interface on port 8765; only allow it through Windows Firewall on a private network.

## Run the Dungeon Master editor

\`\`\`bash
python main.py
\`\`\`

For a live networked editor (PowerShell), use the same token as the server:

\`\`\`powershell
$env:DND_SERVER_URL = "ws://127.0.0.1:8765"
$env:DND_DM_TOKEN = "the-same-secret-used-by-server"
python main.py
\`\`\`

The editor can run offline or connect directly to the authoritative server. To enable live editing, set `DND_SERVER_URL` and `DND_DM_TOKEN` in the same terminal before launching it. The editor then loads the server's current world, publishes terrain sculpting and entity commands, and receives changes made by other connected clients. F5 saves the authoritative server campaign when online, or the local campaign when offline; F9 requests a fresh server snapshot when online. Press N to create a neighboring terrain chunk; loaded chunks can be sculpted and are synchronized to the server.

## Visual custom-content workshop

With the server running, open another PowerShell terminal using the same environment variables:

```powershell
$env:DND_SERVER_URL = "ws://127.0.0.1:8765"
$env:DND_DM_TOKEN = "the-same-secret-used-by-server"
python content_editor.py
```

The Tkinter workshop lets the DM create and publish creature, item/weapon, and spell definitions, including local model/effect asset IDs, animation set, color, and scale hints. Definitions are saved with the server campaign and become available to the VR client through the next world snapshot or `definition_updated` event. The VR client still supplies the actual 3D models, animations, sounds, and visual spell effects by mapping those IDs to local assets.

## Run the multiplayer server

Open another terminal in the project folder, activate the same virtual environment, then set a private DM token and start the server.

Windows PowerShell:

\`\`\`powershell
$env:DND_DM_TOKEN = "replace-this-with-a-long-random-secret"
$env:DND_HOST = "0.0.0.0"
$env:DND_PORT = "8765"
python server.py
\`\`\`

Linux:

\`\`\`bash
export DND_DM_TOKEN="replace-this-with-a-long-random-secret"
export DND_HOST="0.0.0.0"
export DND_PORT="8765"
python server.py
\`\`\`

The server listens on port 8765 by default. For a same-PC test use \`ws://127.0.0.1:8765\`. For a VR headset on the same Wi-Fi/LAN, use the PC's LAN IPv4 address, e.g. \`ws://192.168.1.20:8765\` (replace with the actual PC address). Allow inbound TCP 8765 in the PC firewall for a private network. Do not expose this prototype server directly to the public internet.

Campaign changes are automatically written to `worlds/server_world.json` about every five seconds while the world is changing, and the server makes a final save during a normal shutdown. Use the editor's **F5** or the DM console's `save` command when you want to force an immediate save.

## Test the server without VR

In a third terminal:

Windows PowerShell:
\`\`\`powershell
$env:DND_DM_TOKEN = "the-same-secret-used-by-server"
python dm_client.py
\`\`\`

Linux:
\`\`\`bash
export DND_DM_TOKEN="the-same-secret-used-by-server"
python dm_client.py
\`\`\`

Try these commands in the DM console:

```text
spawn goblin 4 0 8
spawn wolf 10 0 12
ai 1 hostile
ai 2 wander
possess 1
move 1 2 0 2
release
damage 2 10
give 1 iron_sword
save
snapshot
```

The initial creature templates are `goblin`, `guard`, `wolf`, `skeleton`, and `dummy`. Available starter items are `iron_sword`, `wooden_staff`, `shortbow`, and `health_potion`; starter spells are `fire_bolt`, `heal`, and `frost_nova`.

Additional DM console examples:

```text
ai 1 follow 2
assign PLAYER_CLIENT_ID 1
define-creature crystal_drake "Crystal Drake" 180 4.2 hostile 22 30
define-item moonblade "Moon Blade" weapon 27 0 3
define-spell chain_lightning "Chain Lightning" area 34 0 6 5
chunk-create 1 0
chunk-height 1 0 32 32 4.5
```

Player client IDs are printed in the console when players join. Assigning an entity gives that VR player control of its character; the server then replicates the character transform and validates their attacks, items, and spells. Assigned character health is mirrored to the player health state, including NPC damage, DM damage, healing items, spells, and respawn.

## Editor controls

- **W/A/S/D** — move the editor camera
- **Q / E** — fly down / up
- **Hold right mouse button** — look around
- **Mouse wheel** — adjust camera movement speed
- **Left-click terrain** — apply selected sculpt brush
- **1 / 2 / 3 / 4** — Raise / Lower / Smooth / Flatten
- **[ / ]** — decrease / increase brush radius
- **- / +** — decrease / increase brush strength
- **F5** — save editor world
- **F9** — load local editor world offline; refresh server snapshot when connected
- **Ctrl+Z / Ctrl+Y** — undo / redo terrain sculpt strokes
- **Tab** — select next entity
- **Delete** — despawn selected entity (networked mode)
- **F** — possess selected entity (networked mode)
- **R** — release possession
- **G** — cycle selected entity AI mode
- **P / Shift+P** — assign selected character to a connected player / unassign
- **N** — create an adjacent terrain chunk when connected
- **C** — open the visual custom-content workshop
- **Arrow keys / Page Up / Page Down** — move selected entity
- **Esc** — release mouse capture / quit

## Networking for the VR developer

Read [vr_protocol.md](vr_protocol.md). It defines the connection handshake, DM/player roles, message schemas, authoritative server behavior, snapshot/revision recovery, world coordinate conventions, event names, and the recommended client networking loop.

The short version:
1. Connect a WebSocket to the host PC.
2. Send \`{"type":"hello","role":"player","name":"Player"}\`.
3. Wait for \`welcome\`; build the scene from the supplied world snapshot.
4. Apply incoming \`event\` messages on the game thread.
5. Send player root position/rotation in \`player_state\` messages at 10–20 Hz.
6. Re-request a snapshot after reconnect or a revision gap.

The VR client should map server \`definition_id\` values to its own models, materials, animation controllers, and sounds. It should not depend on Python classes or server-side assets.

## Data and architecture

\`\`\`text
Dungeon Master desktop editor (Python / Pygame / PyOpenGL)
                 |
          Authoritative session server (Python / asyncio / WebSocket)
                 |
       +---------+----------+
       |                    |
   VR player 1          VR player 2 ...
 (any engine)           (any engine)
\`\`\`

The authoritative server campaign is saved to \`worlds/server_world.json\` by default (or the path in \`DND_WORLD\`). Offline editor campaigns are saved separately to \`worlds/campaign_world.json\` and are restored automatically when the editor starts. The graphical editor and server run as separate processes, but the editor can connect to the server using `DND_SERVER_URL` and `DND_DM_TOKEN` to load the authoritative snapshot, publish terrain/entity edits, and receive changes from connected clients. Offline mode continues to use a local editor world.

## Player client (desktop and OpenXR)

A first-person player client is included in `vr_client.py`. It connects as a normal player (no Dungeon Master token), receives the authoritative world snapshot, replicates entities/players/terrain changes, requests nearby terrain chunks, detects revision gaps and requests a fresh snapshot, and sends player poses at 15 Hz. It includes local first-person movement/jumping for preview, basic entity rendering, server-authoritative attacks, spell requests, healing items, knockout/respawn, and automatic reconnect.

Start it in a second terminal while the server is running:

```powershell
python vr_client.py --server ws://127.0.0.1:8765 --name "Player 1"
```

Controls in this preview:
- **WASD:** move; **mouse:** look; **Shift:** sprint; **Space:** jump.
- **Left mouse:** attack the nearest in-range hostile with the assigned character's weapon.
- **1:** Fire Bolt; **2:** Heal; **Q:** use a healing item; **R:** respawn after knockout; **Esc:** quit.

The DM must assign a character to the connected player before combat actions will work. The default preview is a first-person desktop integration client. An optional OpenXR tracking backend is now included: install `requirements-vr.txt`, install/start a working OpenXR runtime (such as SteamVR or Meta's runtime), then launch with `--openxr`:

```powershell
py -m pip install -r requirements-vr.txt
python vr_client.py --server ws://127.0.0.1:8765 --name "Player 1" --openxr
```

OpenXR currently supplies headset pose, left/right grip-pose tracking, and controller inputs for supported profiles. Room-scale head movement and left-thumbstick locomotion move the player; right trigger attacks, left trigger uses a healing item, right-thumbstick click casts Fire Bolt, and left-thumbstick click casts Heal (bindings vary by controller profile). The desktop window remains the rendered mirror. This is **not yet full immersive VR**: OpenXR stereo swapchain rendering and headset display output are still unfinished. The client state, transport, and scene replication are separated from tracking so the OpenXR renderer can be added without changing the server protocol. A working OpenXR runtime is required; installing the Python package alone does not provide a headset runtime.

## Current limitations — read before treating it as a finished game

This is a **networked prototype foundation**, not a finished commercial-scale RPG. The renderer currently uses procedural low-poly humanoid proxies and loaded 65x65 heightmap chunks; production character models, skeletal animation, full rigid-body physics, static-world collision, jumping and climbing (server-side player capsule collision against other players and living NPCs is implemented), caves/overhangs, terrain LOD, voice chat, matchmaking, and sophisticated behavior trees are not implemented. The Tkinter content workshop can author creature, item, and spell definitions. Custom weapons support melee or bow behavior, damage, reach, cooldown, and projectile speed; actual 3D models, animations, sounds, and spell effects must be supplied and mapped by the VR client. NPC AI includes threat-aware hostile combat (blocking, dodging, retreating, weapon switching, and archer strafing) plus friendly companions that engage nearby hostiles threatening the party before resuming follow behavior. These are tactical state-based behaviors, not full squad tactics or behavior trees. The server validates player movement speed and terrain-floor position and performs swept capsule collision against other players and living NPCs, but it does not yet provide static-world collision, jumping/falling simulation, TLS, account registration, persistent player accounts, or public-server hardening. The included Python player client implements the documented protocol and now has a native stereo OpenXR renderer, but it has not yet been exercised on a physical headset/runtime. Its character visuals are still block-style proxies, and controller bindings may need adjustment for a particular headset. GitHub Actions verifies Python compilation, client-state tests, and OpenXR binding imports; it does not replace a real Windows desktop or headset integration test.

No Unity, Unreal, Godot, or other game engine is embedded or required.
