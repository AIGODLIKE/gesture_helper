"""Gesture keymap pass-through orchestration.

HARD RULE (do not re-introduce RMB exceptions in ops/gesture.py):
    - Gesture shown (timeout or draw) → no pass
    - Dragged beyond threshold → no pass
    Pass only for a near-click that never showed the gesture UI.
"""

from __future__ import annotations

import bpy

from ...utils.debug_util import debug_print
from ...utils.input_event import POINTER_MOVE_EVENT_TYPES
from ..addon_keymap import get_kmi_operator_properties
from . import cursor
from .invoke import (
    check_kmi_pass_through,
    defer_kmi_pass_through,
    defer_operator_call,
    defer_operator_chain,
    invoke_operator_now,
)
from .keymap_filter import collect_pass_kmis, from_region_get_keymaps
from .ui_filter import (
    PASS_THROUGH_UI_IDNAMES,
    expected_view3d_menu,
    is_rmb_context_prelude_idname,
    is_ui_pass_idname,
    should_defer_gesture_operator,
    should_pass_rmb_ui,
)


class GesturePassThroughKeymap:
    """Mixin: gate + match + priority pass for near-click shortcuts."""

    # Kept for callers that still reference the class attribute.
    pass_through_ui_idname = PASS_THROUGH_UI_IDNAMES

    def get_keymaps(self, context, event=None):
        """Always use region-relevant keymaps (no pass_through_keymap_type)."""
        return from_region_get_keymaps(context)

    def can_pass_through_keymap(self, event=None) -> bool:
        """Whether keymap pass-through is allowed for this gesture session.

        HARD RULE — do not weaken for RMB / Shift+RMB / APP / timeout edge cases:

        - After the gesture UI is shown (timeout or draw) → **no pass**
        - After the mouse is dragged beyond the threshold → **no pass**
        """
        session = getattr(self, 'session', None)
        if session is None:
            return False
        if session.phase.shows_radial_ui:
            debug_print("can_pass_through_keymap: blocked (gesture drawn/timeout)", key='key')
            return False
        snap = getattr(session, 'snapshot', None)
        if snap is not None and snap.threshold_zone.is_beyond:
            debug_print("can_pass_through_keymap: blocked (beyond threshold)", key='key')
            return False
        return True

    def _pass_matched_kmis(self, context, area, event, match_kmis) -> bool:
        """
        Priority:
        1. Shift+RMB cursor (sync)
        2. Plain RMB/APP → item-aware preludes + UI menus (one deferred chain)
        3. Other matched operators (defer if needed, else sync)
        """
        if not match_kmis:
            return False

        for kmi in match_kmis:
            if cursor.try_pass_set_cursor3d_location(self, context, event, kmi, area):
                return True

        allow_ui = should_pass_rmb_ui(event)
        ui_kmis = [
            kmi for kmi in match_kmis
            if is_ui_pass_idname(kmi.idname)
        ] if allow_ui else []

        if ui_kmis:
            return self._pass_ui_chain(context, area, match_kmis)

        non_ui_kmis = [
            kmi for kmi in match_kmis
            if not is_ui_pass_idname(kmi.idname)
            and not cursor.is_cursor_transform_kmi(kmi)
        ]
        for kmi in non_ui_kmis:
            if not kmi.active:
                continue
            if should_defer_gesture_operator(kmi.idname):
                if defer_kmi_pass_through(context, area, kmi, PASS_THROUGH_UI_IDNAMES):
                    return True
            elif invoke_operator_now(context, area, kmi.idname, get_kmi_operator_properties(kmi)):
                return True
        return False

    @staticmethod
    def _pass_ui_chain(context, area, match_kmis) -> bool:
        """Replay a plain RMB/APP click the way Blender's keymap handler would.

        Item-aware preludes (``outliner.operation``, ``file.select``) keep
        their keymap position ahead of the generic ``wm.call_*`` menus; the
        deferred chain stops at the first operator that does not return
        PASS_THROUGH, so hovering an Outliner collection opens
        ``OUTLINER_MT_collection`` while empty space still falls back to
        ``OUTLINER_MT_context_menu``.
        """
        chain = []
        for kmi in match_kmis:
            idname = kmi.idname
            if is_ui_pass_idname(idname) or (
                    kmi.active
                    and is_rmb_context_prelude_idname(idname)
                    and check_kmi_pass_through(kmi, context=context, area=area)
            ):
                chain.append((idname, get_kmi_operator_properties(kmi)))
        # Trailing preludes have no menu after them; drop them so a click on
        # empty space cannot end on a bare prelude.
        while chain and not is_ui_pass_idname(chain[-1][0]):
            chain.pop()
        return defer_operator_chain(context, area, chain)

    def try_pass_through_keymap(self, context: bpy.types.Context, event: bpy.types.Event) -> str | None:
        """Try to pass through key events. Returns ``'handled'`` or ``None``."""
        if not self.can_pass_through_keymap(event):
            return None

        gesture_area = getattr(self, 'area', None) or context.area
        keys = self.get_keymaps(context, event)
        kc = context.window_manager.keyconfigs
        debug_print("try_pass_through_keymap keys", keys, key='key')
        match_kmis = collect_pass_kmis(context, event, keys, kc.active.keymaps, kc.user.keymaps)
        debug_print(
            "try_pass_through_keymap matched",
            [(kmi.idname, get_kmi_operator_properties(kmi)) for kmi in match_kmis],
            key='key',
        )

        if match_kmis and self._pass_matched_kmis(context, gesture_area, event, match_kmis):
            return 'handled'

        # v2.3.3 RMB safety net: if keymap match missed the (often inactive)
        # context menu, still open the mode-appropriate View3D menu.
        expected_menu = expected_view3d_menu(context)
        if (
                event.type in {'RIGHTMOUSE', 'APP'}
                and should_pass_rmb_ui(event)
                and expected_menu
        ):
            if defer_operator_call(
                    context, gesture_area, 'wm.call_menu', {'name': expected_menu}):
                return 'handled'
        return None

    @staticmethod
    def try_pass_annotations_eraser(context: bpy.types.Context, event: bpy.types.Event) -> set | None:
        if context.space_data and context.space_data.type in ("VIEW_3D", "NODE_EDITOR"):
            if context.active_annotation_layer:
                event_pair = (event.type, event.type_prev)
                if event_pair in [
                    ('D', 'RIGHTMOUSE'),
                    ('RIGHTMOUSE', 'D'),
                    ('D', 'D')
                ] or (
                        event.type in POINTER_MOVE_EVENT_TYPES
                        and event.type_prev == 'D'
                ):
                    return {'FINISHED', 'PASS_THROUGH'}
        return None

    @staticmethod
    def try_pass_paint_texture_stencil(context: bpy.types.Context, event: bpy.types.Event) -> set | None:
        if event.type != "RIGHTMOUSE" or context.mode != "PAINT_TEXTURE":
            return None
        if not context.space_data or context.space_data.type != "VIEW_3D":
            return None

        from bl_ui.properties_paint_common import UnifiedPaintPanel

        # Blender 5.3 renamed paint_settings() to paint_settings_from_active_tool().
        get_settings = (
            getattr(UnifiedPaintPanel, "paint_settings_from_active_tool", None)
            or getattr(UnifiedPaintPanel, "paint_settings", None)
        )
        settings = get_settings(context) if get_settings else context.tool_settings.image_paint
        brush = getattr(settings, "brush", None)
        ts = getattr(brush, "texture_slot", None)
        if ts and getattr(ts, "map_mode", None) == "STENCIL":
            return {'FINISHED', 'PASS_THROUGH'}
        return None
