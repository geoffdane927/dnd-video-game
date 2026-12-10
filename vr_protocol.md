# VR Client Networking Contract

Protocol name: **dnd-vr/1**  
Transport: WebSocket, UTF-8 JSON messages, one JSON object per WebSocket frame.  
Default local address: \`ws://127.0.0.1:8765\`.  
The Python server is authoritative: clients send intent/commands; the server validates and broadcasts the resulting state. Do not let the VR client independently decide health, damage, inventory, NPC AI, or world ownership.

## Connect and authenticate

Connect to the server URL, then send:

\`\`\`json
{"type":"hello","role":"player","name":"Avery"}
\`\`\`

The Dungeon Master application/server uses:

\`\`\`json
{"type":"hello","role":"dm","name":"Dungeon Master","token":"YOUR_DM_TOKEN"}
\`\`\`

The server responds with \`welcome\`, including a unique \`client_id\`, negotiated protocol version, tick rate, and initial world snapshot. Reject unsupported protocol versions. DM tokens are secrets and must never be embedded in a distributed VR build. A real deployment should use TLS (\`wss://\`) and a stronger account/session authentication service.

## Message envelope

Every message is a JSON object with a required string \`type\`. Server events use:

\`\`\`json
{"type":"event","event":"entity_moved","revision":42,"data":{"entity_id":7,"position":[1,0,2],"rotation":[0,0,0]}}
\`\`\`

\`revision\` increases for authoritative world changes. Apply events in order. If a revision gap is detected, send \`{"type":"request_snapshot"}\` and replace local replicated state from the returned \`snapshot\`. A server \`error\` has \`code\` and \`message\`. A command can include \`request_id\`; acknowledgements echo it when applicable.

## Player messages

| Type | Fields | Meaning |
|---|---|---|
| \`hello\` | \`role="player", name\` | Join as a player |
| \`player_state\` | \`position:[x,y,z], rotation:[pitch,yaw,roll]\` | Send local avatar pose; send at 10–20 Hz, not every render frame |
| \`player_respawn\` | none | Request respawn after server health reaches zero |
| \`chat\` | \`text\` | Send chat; server broadcasts a chat event |
| \`ping\` | \`time\` | Liveness/latency probe |
| \`request_snapshot\` | none | Request complete authoritative state |
| \`request_chunks\` | \`chunks:[[chunk_x,chunk_z],...]\` | Request up to 64 terrain chunks; receive a \`terrain_chunks\` response |
| \`player_attack\` | \`target_id, item_id\` | Attack an in-range entity with an owned weapon |
| \`use_item\` | \`item_id\` | Consume an owned healing item |
| \`cast_spell\` | \`caster_id, spell_id, target_id?\` | Cast a spell as the assigned character; server validates range and cooldown |

When the DM assigns a character entity to a player using `set_player_entity`, that player’s `player_state` transform also updates the assigned entity and broadcasts its `entity_state`. Players can only move their assigned entity. They can send `player_attack` with a target and owned weapon ID, `use_item` for a healing consumable, or `cast_spell` using their assigned entity as caster. The server checks inventory ownership, range, cooldowns, and damage/healing; area spells affect entities within their configured radius. Player records include server-owned `health` and `max_health`. Hostile NPCs can attack nearby players; the server broadcasts `player_damaged` with remaining health and a `knocked_out` flag. A knocked-out player may send `player_respawn` to restore health at the default spawn point. Player pose is currently a replicated transform only. The server limits horizontal root movement to 8 m/s and vertical movement to 6 m/s using a replenishing movement budget with at most one second of movement buffered; rapid pose spam cannot repeatedly reuse a per-packet teleport allowance. Incoming Euler rotations are checked for finite values and wrapped to the equivalent angle range [-pi, pi] (radians), preventing unbounded rotation values without restricting normal turning. The avatar root is defined as the feet/origin, not the headset/camera position. When a terrain height sample exists, the server rejects root poses more than 0.15 m below the terrain surface; it does not automatically snap player poses upward, so clients should keep the root at or above the ground while allowing jumping/falling above it. Rejected poses do not update the player or assigned entity. Knocked-out players cannot move until respawn. Respawn places the root at [0, terrain_height(0,0), 0] when the center terrain sample exists, otherwise [0,0,0]. These limits are basic anti-teleport and floor safeguards, not a full locomotion or collision solver. The VR client should keep headset/controller tracking local and send the avatar root transform plus any future skeletal pose extension separately. Do not send raw camera images or high-rate tracking data through this gameplay channel.

## Dungeon Master commands

All commands below require a DM connection:

| Type | Fields | Result |
|---|---|---|
| \`spawn\` | \`creature_id, position\` | Creates entity; broadcasts \`entity_spawned\` |
| \`despawn\` | \`entity_id\` | Removes entity |
| \`possess\` | \`entity_id\` | Gives DM direct control of an entity |
| \`release\` | none | Releases currently possessed entity |
| \`set_ai\` | \`entity_id, mode, target_id?\` | Sets AI: idle, wander, friendly, hostile, follow, hold |
| \`move_entity\` | \`entity_id, position, rotation?\` | Teleports/sets transform |
| \`damage\` | \`entity_id, amount\` | Applies authoritative damage |
| \`terrain_patch\` | \`x,z,heights[][]\` | Replaces a rectangular region in the legacy center chunk (max 128x128) |
| \`terrain_chunk_create\` | \`chunk_x,chunk_z,heights?\` | Creates a 65x65 vertex terrain chunk |
| \`terrain_chunk_patch\` | \`chunk_x,chunk_z,x,z,heights[][]\` | Updates a rectangular terrain chunk region |
| \`define_creature\` | \`definition_id, definition\` | Adds/updates creature template |
| \`define_item\` | \`definition_id, definition\` | Adds/updates item template |
| \`define_spell\` | \`definition_id, definition\` | Adds/updates spell template |
| \`give_item\` | \`entity_id, item_id\` | Adds an item to entity inventory |
| \`equip_item\` | \`entity_id, item_id\` | Equips an owned weapon on an entity (for example, an NPC) |
| \`cast_spell\` | \`caster_id, spell_id, target_id?\` | Casts a server-validated spell |
| \`save_world\` | optional \`request_id\` | Saves authoritative world to disk |
| \`set_player_entity\` | \`player_id, entity_id|null\` | Assigns a player to a living entity (one player per character) |

Example spawn:

\`\`\`json
{"type":"spawn","creature_id":"goblin","position":[4,0,8]}
\`\`\`

Example custom creature:

\`\`\`json
{"type":"define_creature","definition_id":"crystal_drake","definition":{"name":"Crystal Drake","max_health":180,"speed":4.2,"team":"hostile","damage":22,"aggro":30,"visual":{"model_id":"crystal_drake","animation_set":"dragon","color":"#66ccff","scale":1.8}}}
\`\`\`

Example custom weapon:

\`\`\`json
{"type":"define_item","definition_id":"storm_bow","definition":{"name":"Storm Bow","type":"weapon","weapon_class":"bow","damage":16,"range":32,"cooldown":1.2,"projectile_speed":35,"visual":{"model_id":"storm_bow"}}}
\`\`\`

Example custom spell:

\`\`\`json
{"type":"define_spell","definition_id":"chain_lightning","definition":{"name":"Chain Lightning","type":"projectile","damage":34,"range":28,"cooldown":5}}
\`\`\`

## Events the client must handle

- \`player_joined\`, \`client_left\`, \`player_updated\`, \`player_state\`
- \`chat\`
- \`entity_spawned\`, \`entity_despawned\`, \`entity_moved\`, \`entity_state\`, \`entity_updated\`
- \`entity_damaged\`, \`entity_healed\`, \`player_damaged\`, \`player_health_changed\`, \`player_respawned\`, \`player_attack\`
- \`possession_changed\`
- \`inventory_changed\`, \`equipment_changed\`
- \`npc_attack\`
- \`spell_cast\`
- \`terrain_changed\`, \`terrain_chunk_created\`, \`terrain_chunk_changed\`
- \`definition_updated\`

Treat all event payloads as data, not executable code. Render an entity using its \`definition_id\` and your own local asset mapping. If an unknown definition arrives, render a fallback placeholder. Entity IDs are stable within a saved campaign; player/client IDs are session IDs.

Combat and health event details:
- \`equipment_changed\`: carries \`entity_id\`, \`equipped_weapon\`, and an optional \`reason\` (for example, an AI range-based weapon switch). Update the character's equipped visual accordingly.
- \`player_health_changed\`: carries the updated \`player\` record, including \`health\`, \`max_health\`, and assigned \`entity_id\`. Use it to refresh health UI when an assigned character is healed or damaged.
- \`npc_attack\`: identifies the NPC attacker and target, with \`item_id\`, \`damage\`, and \`attack_type\`. Targets may be a player (\`target_player_id\`) or another entity (\`target_id\` for companion attacks). Use this for combat feedback; \`player_damaged\` and \`entity_damaged\` carry resulting health changes.

Custom weapon definitions support `weapon_class` (`melee` or `bow`), `damage`, `range`, `cooldown`, and `projectile_speed` (used by bows). Custom creature, item, and spell definitions may include a `visual` object. Supported hints include `model_id`, `animation_set`, `icon_id`, `effect_id`, `particle_style`, `color`, and `scale`, depending on definition category. These are identifiers and presentation hints only; the VR client must resolve them to its own local asset files and render pipelines.

## World snapshot

The snapshot contains:
- \`world_id\`, \`revision\`
- \`terrain.size\`, \`terrain.spacing\`, \`terrain.heights\` (legacy center chunk; row-major array)
- \`terrain.chunks\` contains the center chunk \`0,0\` in the initial snapshot
- \`terrain.available_chunks\` lists all existing chunk coordinate keys; request nearby chunks with \`request_chunks\` and merge the returned \`terrain_chunks\` map
- \`entities\` keyed by stringified entity ID
- \`players\` keyed by session client ID
- \`definitions.creatures/items/spells\`
- \`next_entity_id\`

World coordinates use metres as a convention. +Y is up; +X and +Z are horizontal. Entity rotation is Euler radians \`[pitch,yaw,roll]\`. The editor's current terrain is a heightmap, so caves/overhangs are not represented yet. Chunk size is 64 cells / 65 vertices with 2 world units between vertices. Chunk `0,0` spans world X/Z from -64 to +64; each increment in chunk X or Z moves the chunk origin by 128 units. When the DM creates a chunk without supplying heights, the server copies shared border vertices from existing neighbors to prevent seams. If clients provide a custom heightmap, they are responsible for matching its shared edges.

## Server-side movement and collision

NPC movement is simulated by the server at 10 Hz. Server-controlled creatures are snapped to the sampled heightmap surface after movement, and nearby NPC entities receive simple horizontal separation to prevent them occupying the same point. Terrain edits also re-ground affected entities and broadcast updated transforms. This is a basic gameplay safeguard, not a full rigid-body solver. The VR client remains responsible for local headset/controller tracking and should not run a competing NPC simulation. Player root movement is speed-validated and checked against living NPCs and other players using an approximate 0.35 m radius / 1.8 m height capsule. The server sweeps horizontal movement and attempts axis-aligned sliding when blocked; a player's own assigned character is excluded from collision. If the submitted pose is adjusted, the server sends that player a `player_state_corrected` event containing the accepted position and rotation for local reconciliation. This remains a lightweight collision layer, not full rigid-body physics, step handling, climbing, or an authoritative jump solver.

## Recommended VR client loop

1. Open WebSocket and send \`hello\`.
2. Wait for \`welcome\`; build local scene from snapshot. Use \`terrain.available_chunks\` to know which chunks exist, then request only chunks near the player with \`request_chunks\`. Do not expect every terrain chunk in the initial snapshot.
3. Read server events continuously on a background/network task and enqueue them for the game thread.
4. Apply queued events to local entities/terrain on the game thread.
5. Send player root pose at 10–20 Hz.
6. Interpolate remote player/entity transforms between received states; never block rendering on network I/O.
7. On disconnect, show a reconnecting state and retry with exponential backoff. After reconnect, send \`hello\` again and rebuild from the new snapshot.
8. On revision gaps, request a fresh snapshot.

## Important implementation notes

- This first protocol release is suitable for a LAN prototype, not a public internet launch.
- Use \`wss://\` with TLS, proper per-user authentication, rate limits, input validation, and server hosting/firewall configuration before internet exposure.
- The current server implements server-side wander, friendly companion protection, hostile pursuit/melee, and follow movement at 10 Hz. Friendly NPCs follow the nearest living player when the party is safe; if a hostile entity is within 10 m of that player, the companion engages the nearest party threat using its equipped/auto-selected weapon (or its creature's unarmed damage), then returns to following once the local threat is gone. Hostile NPCs track player threat with gradual decay (so stale encounters do not hold target priority forever), prioritize recent attackers, dodge shortly after taking damage, block in response to incoming attacks, retreat when critically wounded, and switch between owned melee and bow weapons based on engagement distance. Archers strafe while maintaining range and retreat when rushed. Melee attacks emit `combat_action` events (`slash`); blocks reduce incoming player weapon damage to 20%. Bow attacks emit `bow_draw`, `bow_release`, and `projectile_fired`; the server currently resolves hits immediately while clients animate arrow flight. These are tactical state-based behaviors, not yet full behavior trees or squad tactics.
- Terrain now supports persistent 65x65 heightmap chunks, DM creation/patch messages, and client chunk requests. The current VR contract sends JSON height arrays; add LODs, material layers, and compressed binary payloads as performance work when the VR client is ready.
- The server enforces horizontal/vertical movement budgets, rejects player roots below the terrain floor, and performs swept capsule collision against other players and living NPCs; blocked poses are corrected with `player_state_corrected`. Static-world collider queries, full rigid-body physics, jumping/falling simulation, and climbing are not implemented. Player attacks receive basic server-side ownership, alive-target, range, and cooldown checks, but there is no client-independent weapon hitbox or line-of-sight simulation yet.
- Skeletal animation, voice chat, matchmaking, persistent player accounts, and public-server authentication are extension points, not implemented features in this network milestone.
