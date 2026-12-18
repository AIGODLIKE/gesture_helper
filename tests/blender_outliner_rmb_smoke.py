"""Blender GUI smoke: plain-RMB pass-through keeps Outliner item menus.

Regression: the gesture pass-through used to jump straight to the generic
``OUTLINER_MT_context_menu`` and skip ``outliner.operation``, so hovering a
collection lost Copy/Delete Hierarchy etc. This drives the real pass-through
chain with simulated mouse positions and records which menus are drawn.

Run in foreground Blender with event simulation and isolated user roots:
  blender --factory-startup --enable-event-simulate --python-exit-code 1 \
      --python tests/blender_outliner_rmb_smoke.py
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from types import SimpleNamespace

import bpy

REPOSITORY = Path(__file__).parents[1]
sys.path.insert(0, str(REPOSITORY.parent))

assert bpy.ops.preferences.addon_enable(module="gesture_helper") == {"FINISHED"}

from gesture_helper.gesture.pass_through import GesturePassThroughKeymap  # noqa: E402
from gesture_helper.gesture.pass_through.keymap_filter import (  # noqa: E402
    collect_pass_kmis,
    from_region_get_keymaps,
)

DRAWN: list[str] = []
MENUS = ("OUTLINER_MT_collection", "OUTLINER_MT_object", "OUTLINER_MT_context_menu")


def _recorder(name):
    def draw(_self, _context):
        DRAWN.append(name)
    return draw


RECORDERS = {name: _recorder(name) for name in MENUS}
for _name, _fn in RECORDERS.items():
    getattr(bpy.types, _name).append(_fn)


def _outliner():
    window = bpy.context.window_manager.windows[0]
    for area in window.screen.areas:
        if area.type == 'OUTLINER':
            region = next(r for r in area.regions if r.type == 'WINDOW')
            return window, area, region
    raise AssertionError("no Outliner area in factory startup")


def _fake_event(x, y, region):
    return SimpleNamespace(
        type='RIGHTMOUSE', value='RELEASE', shift=False, ctrl=False, alt=False,
        oskey=False, mouse_x=x, mouse_y=y,
        mouse_region_x=x - region.x, mouse_region_y=y - region.y,
    )


def _pass_at(window, area, region, x, y):
    window.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x, y=y)
    event = _fake_event(x, y, region)
    with bpy.context.temp_override(window=window, area=area, region=region):
        ctx = bpy.context
        keys = from_region_get_keymaps(ctx)
        kc = ctx.window_manager.keyconfigs
        kmis = collect_pass_kmis(ctx, event, keys, kc.active.keymaps, kc.user.keymaps)
        ids = [k.idname for k in kmis]
        assert ids[:2] == ['outliner.operation', 'wm.call_menu'], ids
        owner = GesturePassThroughKeymap()
        assert owner._pass_matched_kmis(ctx, area, event, kmis)


def _close_popup(window, x, y):
    window.event_simulate(type='ESC', value='PRESS', x=x, y=y)
    window.event_simulate(type='ESC', value='RELEASE', x=x, y=y)


def _steps():
    window, area, region = _outliner()
    row_height = int(20 * bpy.context.preferences.system.ui_scale)
    x = region.x + min(120, region.width // 2)
    # Row 0 = Scene Collection, row 1 = "Collection".
    row_y = region.y + region.height - row_height - row_height // 2
    empty_y = region.y + 8

    _pass_at(window, area, region, x, row_y)
    yield 0.5
    print("OUTLINER_RMB_SMOKE item:", DRAWN)
    assert "OUTLINER_MT_collection" in DRAWN, DRAWN
    assert "OUTLINER_MT_context_menu" not in DRAWN, DRAWN
    _close_popup(window, x, row_y)
    yield 0.3

    DRAWN.clear()
    _pass_at(window, area, region, x, empty_y)
    yield 0.5
    print("OUTLINER_RMB_SMOKE empty:", DRAWN)
    assert "OUTLINER_MT_context_menu" in DRAWN, DRAWN
    assert "OUTLINER_MT_collection" not in DRAWN, DRAWN
    _close_popup(window, x, empty_y)
    yield 0.3


_GEN = _steps()


def _tick():
    try:
        return next(_GEN)
    except StopIteration:
        print("OUTLINER_RMB_SMOKE: PASS")
        bpy.ops.wm.quit_blender()
    except Exception:
        traceback.print_exc()
        print("OUTLINER_RMB_SMOKE: FAIL")
        sys.stdout.flush()
        import os
        os._exit(1)
    return None


bpy.app.timers.register(_tick, first_interval=1.0)
