from __future__ import annotations

import threading
from typing import Any


class OpenXRTracking:
    """Optional OpenXR HMD and grip-pose reader, isolated from the game/network thread.

    The current client uses these poses for room-scale root movement and heading.
    The desktop OpenGL window remains a mirror until the OpenXR stereo swapchain
    renderer is implemented.
    """

    def __init__(self):
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest: dict[str, Any] = {}
        self.status = "Starting OpenXR..."
        self._thread = threading.Thread(target=self._run, name="OpenXRTracking", daemon=True)

    def start(self):
        self._thread.start()

    def latest(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._latest)

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)

    @staticmethod
    def _pose_dict(pose) -> dict[str, list[float]]:
        p = pose.position
        q = pose.orientation
        return {
            "position": [float(p.x), float(p.y), float(p.z)],
            "orientation": [float(q.x), float(q.y), float(q.z), float(q.w)],
        }

    def _run(self):
        try:
            import ctypes
            import xr
            from xr.utils.gl import ContextObject
            from xr.utils.gl.glfw_util import GLFWOffscreenContextProvider

            create_info = xr.InstanceCreateInfo(
                application_info=xr.ApplicationInfo(
                    application_name="Dungeon Adventure", application_version=1,
                    engine_name="Dungeon Adventure Player Client", engine_version=1,
                    api_version=xr.PYOPENXR_CURRENT_API_VERSION,
                ),
                enabled_extension_names=[xr.KHR_OPENGL_ENABLE_EXTENSION_NAME],
            )
            with ContextObject(
                context_provider=GLFWOffscreenContextProvider(),
                instance_create_info=create_info,
            ) as context:
                hands = (xr.Path * 2)(
                    xr.string_to_path(context.instance, "/user/hand/left"),
                    xr.string_to_path(context.instance, "/user/hand/right"),
                )
                pose_action = xr.create_action(
                    action_set=context.default_action_set,
                    create_info=xr.ActionCreateInfo(
                        action_type=xr.ActionType.POSE_INPUT,
                        action_name="hand_pose",
                        localized_action_name="Hand Pose",
                        count_subaction_paths=2,
                        subaction_paths=hands,
                    ),
                )
                move_action = xr.create_action(
                    action_set=context.default_action_set,
                    create_info=xr.ActionCreateInfo(
                        action_type=xr.ActionType.VECTOR2F_INPUT,
                        action_name="move",
                        localized_action_name="Move",
                        count_subaction_paths=2,
                        subaction_paths=hands,
                    ),
                )
                button_actions = {}
                for action_name, label in (
                    ("attack", "Attack"), ("use_item", "Use Item"),
                    ("fire_spell", "Fire Spell"), ("heal_spell", "Heal Spell"),
                ):
                    button_actions[action_name] = xr.create_action(
                        action_set=context.default_action_set,
                        create_info=xr.ActionCreateInfo(
                            action_type=xr.ActionType.BOOLEAN_INPUT,
                            action_name=action_name,
                            localized_action_name=label,
                            count_subaction_paths=2,
                            subaction_paths=hands,
                        ),
                    )
                spaces = [
                    xr.create_action_space(
                        session=context.session,
                        create_info=xr.ActionSpaceCreateInfo(
                            action=pose_action, subaction_path=hand,
                        ),
                    )
                    for hand in hands
                ]
                profiles = {
                    "/interaction_profiles/khr/simple_controller": [
                        (pose_action, "/user/hand/left/input/grip/pose"),
                        (pose_action, "/user/hand/right/input/grip/pose"),
                        (button_actions["attack"], "/user/hand/right/input/select/click"),
                        (button_actions["use_item"], "/user/hand/left/input/select/click"),
                    ],
                    "/interaction_profiles/oculus/touch_controller": [
                        (pose_action, "/user/hand/left/input/grip/pose"),
                        (move_action, "/user/hand/left/input/thumbstick"),
                        (pose_action, "/user/hand/right/input/grip/pose"),
                        (button_actions["attack"], "/user/hand/right/input/trigger/click"),
                        (button_actions["use_item"], "/user/hand/left/input/trigger/click"),
                        (button_actions["fire_spell"], "/user/hand/right/input/thumbstick/click"),
                        (button_actions["heal_spell"], "/user/hand/left/input/thumbstick/click"),
                    ],
                    "/interaction_profiles/valve/index_controller": [
                        (pose_action, "/user/hand/left/input/grip/pose"),
                        (move_action, "/user/hand/left/input/thumbstick"),
                        (pose_action, "/user/hand/right/input/grip/pose"),
                        (button_actions["attack"], "/user/hand/right/input/trigger/click"),
                        (button_actions["use_item"], "/user/hand/left/input/trigger/click"),
                    ],
                    "/interaction_profiles/htc/vive_controller": [
                        (pose_action, "/user/hand/left/input/grip/pose"),
                        (move_action, "/user/hand/left/input/trackpad"),
                        (pose_action, "/user/hand/right/input/grip/pose"),
                        (button_actions["attack"], "/user/hand/right/input/trigger/click"),
                        (button_actions["use_item"], "/user/hand/left/input/trigger/click"),
                    ],
                }
                for profile, entries in profiles.items():
                    try:
                        bindings = (xr.ActionSuggestedBinding * len(entries))(
                            *[
                                xr.ActionSuggestedBinding(
                                    action=action,
                                    binding=xr.string_to_path(context.instance, path),
                                )
                                for action, path in entries
                            ]
                        )
                        xr.suggest_interaction_profile_bindings(
                            instance=context.instance,
                            suggested_bindings=xr.InteractionProfileSuggestedBinding(
                                interaction_profile=xr.string_to_path(context.instance, profile),
                                count_suggested_bindings=len(entries),
                                suggested_bindings=bindings,
                            ),
                        )
                    except Exception:
                        # A runtime may not implement every optional controller profile.
                        continue

                self.status = "OpenXR session starting"
                for frame_state in context.frame_loop():
                    if self._stop.is_set():
                        break
                    sample: dict[str, Any] = {}
                    try:
                        view_state, views = xr.locate_views(
                            session=context.session,
                            view_locate_info=xr.ViewLocateInfo(
                                view_configuration_type=context.view_configuration_type,
                                display_time=frame_state.predicted_display_time,
                                space=context.space,
                            ),
                        )
                        flags = xr.ViewStateFlags(view_state.view_state_flags)
                        if flags & xr.ViewStateFlags.POSITION_VALID_BIT:
                            left = self._pose_dict(views[xr.utils.Eye.LEFT].pose)
                            right = self._pose_dict(views[xr.utils.Eye.RIGHT].pose)
                            sample["head"] = {
                                "position": [
                                    (left["position"][i] + right["position"][i]) * 0.5
                                    for i in range(3)
                                ],
                                "orientation": left["orientation"],
                            }
                    except Exception:
                        pass

                    if context.session_state == xr.SessionState.FOCUSED:
                        try:
                            active = xr.ActiveActionSet(
                                action_set=context.default_action_set,
                                subaction_path=xr.NULL_PATH,
                            )
                            xr.sync_actions(
                                session=context.session,
                                sync_info=xr.ActionsSyncInfo(
                                    count_active_action_sets=1,
                                    active_action_sets=ctypes.pointer(active),
                                ),
                            )
                            hands_data = []
                            for space in spaces:
                                located = xr.locate_space(
                                    space=space,
                                    base_space=context.space,
                                    time=frame_state.predicted_display_time,
                                )
                                if located.location_flags & xr.SPACE_LOCATION_POSITION_VALID_BIT:
                                    hands_data.append(self._pose_dict(located.pose))
                                else:
                                    hands_data.append(None)
                            sample["hands"] = hands_data
                            button_state = {}
                            for action_name, action in button_actions.items():
                                hand_index = 1 if action_name in ("attack", "fire_spell") else 0
                                state = xr.get_action_state_boolean(
                                    session=context.session,
                                    get_info=xr.ActionStateGetInfo(
                                        action=action, subaction_path=hands[hand_index],
                                    ),
                                )
                                button_state[action_name] = bool(state.is_active and state.current_state)
                            sample["buttons"] = button_state
                            move_state = xr.get_action_state_vector2f(
                                session=context.session,
                                get_info=xr.ActionStateGetInfo(
                                    action=move_action, subaction_path=hands[0],
                                ),
                            )
                            if move_state.is_active:
                                sample["move"] = [
                                    float(move_state.current_state.x),
                                    float(move_state.current_state.y),
                                ]
                        except Exception:
                            sample["hands"] = [None, None]

                    if sample:
                        with self._lock:
                            self._latest = sample
                    self.status = "OpenXR tracking active"
        except ImportError:
            self.status = "OpenXR unavailable: install requirements-vr.txt"
        except Exception as exc:
            self.status = f"OpenXR startup/runtime error: {exc}"
