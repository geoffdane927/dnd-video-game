from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from network_client import NetworkClient


class ContentEditor:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Dungeon Master — Content Workshop")
        self.root.geometry("900x650")
        self.net = NetworkClient.from_environment()
        self.definitions = {"creatures": {}, "items": {}, "spells": {}}
        self.status = tk.StringVar(value="Connecting..." if self.net else
                                   "Set DND_SERVER_URL and DND_DM_TOKEN before launching.")
        self._build()
        if self.net:
            self.net.start()
            self.root.after(100, self._poll)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _build(self):
        header = ttk.Frame(self.root, padding=12)
        header.pack(fill="x")
        ttk.Label(header, text="CONTENT WORKSHOP", font=("Segoe UI", 18, "bold")).pack(side="left")
        ttk.Button(header, text="Refresh from server", command=self.refresh).pack(side="right")
        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=6)

        self.fields = {}
        self._form("Creature", "creatures", [
            ("ID", "definition_id", "crystal_drake", "entry"),
            ("Display name", "name", "Crystal Drake", "entry"),
            ("Max health", "max_health", "180", "entry"),
            ("Movement speed", "speed", "4.2", "entry"),
            ("Team", "team", "hostile", "team"),
            ("Attack damage", "damage", "22", "entry"),
            ("Aggro distance", "aggro", "30", "entry"),
            ("3D model asset ID", "visual.model_id", "goblin", "entry"),
            ("Animation set ID", "visual.animation_set", "humanoid", "entry"),
            ("Model color", "visual.color", "#78a85b", "entry"),
            ("Model scale", "visual.scale", "1.0", "entry"),
        ])
        self._form("Item / weapon", "items", [
            ("ID", "definition_id", "moonblade", "entry"),
            ("Display name", "name", "Moonblade", "entry"),
            ("Type", "type", "weapon", "item_type"),
            ("Damage", "damage", "27", "entry"),
            ("Healing", "heal", "0", "entry"),
            ("Weapon class", "weapon_class", "melee", "weapon_class"),
            ("Range", "range", "3.0", "entry"),
            ("Cooldown (seconds)", "cooldown", "0.55", "entry"),
            ("Projectile speed (bow)", "projectile_speed", "22", "entry"),
            ("3D model asset ID", "visual.model_id", "moonblade", "entry"),
            ("Inventory icon ID", "visual.icon_id", "moonblade_icon", "entry"),
            ("Model color", "visual.color", "#c9d5f0", "entry"),
            ("Model scale", "visual.scale", "1.0", "entry"),
        ])
        self._form("Spell", "spells", [
            ("ID", "definition_id", "chain_lightning", "entry"),
            ("Display name", "name", "Chain Lightning", "entry"),
            ("Type", "type", "projectile", "spell_type"),
            ("Damage", "damage", "34", "entry"),
            ("Healing", "heal", "0", "entry"),
            ("Range / radius", "range", "28", "entry"),
            ("Cooldown (seconds)", "cooldown", "5", "entry"),
            ("Visual effect ID", "visual.effect_id", "chain_lightning", "entry"),
            ("Particle style ID", "visual.particle_style", "lightning", "entry"),
            ("Effect color", "visual.color", "#6bdcff", "entry"),
        ])

        footer = ttk.Frame(self.root, padding=12)
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=self.status).pack(side="left", fill="x", expand=True)
        ttk.Button(footer, text="Save campaign", command=self.save_campaign).pack(side="right")

        self.list_frame = ttk.LabelFrame(self.root, text="Server definitions", padding=8)
        self.list_frame.pack(fill="x", padx=12, pady=(0, 12))
        self.definition_list = tk.Text(self.list_frame, height=6, wrap="word", state="disabled")
        self.definition_list.pack(fill="x")

    def _form(self, title, category, specifications):
        frame = ttk.Frame(self.tabs, padding=18)
        self.tabs.add(frame, text=title)
        values = {}
        for row, (label, key, default, kind) in enumerate(specifications):
            ttk.Label(frame, text=label, width=24).grid(row=row, column=0, sticky="w", pady=5)
            if kind == "team":
                widget = ttk.Combobox(frame, values=("friendly", "hostile", "neutral"), state="readonly", width=36)
            elif kind == "item_type":
                widget = ttk.Combobox(frame, values=("weapon", "armor", "consumable", "misc"), state="readonly", width=36)
            elif kind == "weapon_class":
                widget = ttk.Combobox(frame, values=("melee", "bow"), state="readonly", width=36)
            elif kind == "spell_type":
                widget = ttk.Combobox(frame, values=("projectile", "area", "healing", "utility"), state="readonly", width=36)
            else:
                widget = ttk.Entry(frame, width=40)
            widget.grid(row=row, column=1, sticky="w", pady=5)
            widget.insert(0, default) if isinstance(widget, ttk.Entry) else widget.set(default)
            values[key] = widget
        ttk.Button(frame, text=f"Publish {title.lower()} definition",
                   command=lambda: self.publish(category, values)).grid(
                       row=len(specifications), column=1, sticky="w", pady=16)
        self.fields[category] = values

    def publish(self, category, widgets):
        if not self.net or not self.net.connected.is_set():
            self.status.set("Not connected. Check server URL and DM token.")
            return
        try:
            definition_id = widgets["definition_id"].get().strip().lower()
            if not definition_id:
                raise ValueError("ID is required")
            definition = {}
            visual = {}
            for key, widget in widgets.items():
                if key == "definition_id":
                    continue
                value = widget.get().strip()
                if key.startswith("visual."):
                    visual_key = key.split(".", 1)[1]
                    visual[visual_key] = float(value) if visual_key == "scale" else value
                elif key in ("max_health",):
                    definition[key] = int(value)
                elif key in ("speed", "damage", "aggro", "heal", "range", "cooldown", "projectile_speed"):
                    definition[key] = float(value)
                else:
                    definition[key] = value
            if visual:
                definition["visual"] = visual
            message_type = {"creatures": "define_creature", "items": "define_item",
                            "spells": "define_spell"}[category]
            self.net.send({"type": message_type, "definition_id": definition_id,
                           "definition": definition})
            self.status.set(f"Publishing {category[:-1]} '{definition_id}'...")
        except (ValueError, KeyError) as exc:
            self.status.set(f"Invalid definition: {exc}")

    def refresh(self):
        if self.net and self.net.connected.is_set():
            self.net.send({"type": "request_snapshot"})
            self.status.set("Requesting server definitions...")

    def save_campaign(self):
        if self.net and self.net.connected.is_set():
            self.net.send({"type": "save_world"})
            self.status.set("Save requested.")
        else:
            self.status.set("Not connected.")

    def _show_definitions(self):
        lines = []
        for category, values in self.definitions.items():
            lines.append(category.title() + ":")
            for key, definition in sorted(values.items()):
                lines.append(f"  {key}: {definition.get('name', key)}")
        self.definition_list.configure(state="normal")
        self.definition_list.delete("1.0", "end")
        self.definition_list.insert("1.0", "\n".join(lines))
        self.definition_list.configure(state="disabled")

    def _poll(self):
        if self.net:
            for message in self.net.poll():
                kind = message.get("type")
                if kind in ("welcome", "snapshot"):
                    self.definitions = message.get("world", {}).get(
                        "definitions", self.definitions)
                    self._show_definitions()
                    self.status.set("Connected — definitions synchronized.")
                elif kind == "event" and message.get("event") == "definition_updated":
                    data = message.get("data", {})
                    category = {"creature": "creatures", "item": "items",
                                "spell": "spells"}.get(data.get("category"))
                    if category:
                        self.definitions.setdefault(category, {})[data["id"]] = data["definition"]
                        self._show_definitions()
                        self.status.set(f"Published {data['id']}.")
                elif kind == "ack":
                    self.status.set("Campaign saved.")
                elif kind in ("error", "connection_status"):
                    self.status.set(message.get("message", "Network error"))
            if self.root.winfo_exists():
                self.root.after(100, self._poll)

    def close(self):
        if self.net:
            self.net.close()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    ContentEditor(root)
    root.mainloop()
