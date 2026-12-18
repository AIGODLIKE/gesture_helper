"""Plain RMB pass-through replays Blender's keymap order (Outliner/File Browser)."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).parents[1]
PACKAGE = "gesture_helper_pass_through_chain_test"
CALLS: list = []
RESULTS: dict = {}
TIMERS: list = []


def _module(name, **attributes):
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class _Op:
    def __init__(self, idname):
        self.idname = idname

    def __call__(self, operator_context, _undo, **props):
        CALLS.append((self.idname, props))
        result = RESULTS.get(self.idname, {'FINISHED'})
        if isinstance(result, Exception):
            raise result
        return result

    @staticmethod
    def poll():
        return True


class _OpsNamespace:
    def __getattr__(self, prefix):
        return types.SimpleNamespace(**{
            suffix: _Op(f"{prefix}.{suffix}")
            for suffix in ("operation", "call_menu", "select", "call_panel")
        })


def _load():
    for name in (
            PACKAGE,
            f"{PACKAGE}.gesture",
            f"{PACKAGE}.gesture.pass_through",
            f"{PACKAGE}.utils",
    ):
        _module(name).__path__ = []

    bpy = _module("bpy")
    bpy.ops = _OpsNamespace()
    bpy.context = types.SimpleNamespace(window_manager=None, window=None)
    bpy.app = types.SimpleNamespace(timers=types.SimpleNamespace(
        register=lambda fn, first_interval=0: TIMERS.append(fn),
        is_registered=lambda fn: fn in TIMERS,
        unregister=lambda fn: TIMERS.remove(fn),
    ))
    bpy.types = types.SimpleNamespace(
        Context=object, Event=object, KeyMapItem=object)

    _module(f"{PACKAGE}.utils.debug_util", debug_print=lambda *a, **k: None)
    _module(f"{PACKAGE}.utils.input_event", POINTER_MOVE_EVENT_TYPES=frozenset())
    _module(
        f"{PACKAGE}.gesture.addon_keymap",
        get_kmi_operator_properties=lambda kmi: dict(kmi.props),
    )

    loaded = {}
    for short in ("ui_filter", "invoke", "cursor", "keymap_filter", "core"):
        name = f"{PACKAGE}.gesture.pass_through.{short}"
        spec = importlib.util.spec_from_file_location(
            name, ROOT / "gesture" / "pass_through" / f"{short}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        loaded[short] = module
    return loaded


MODULES = _load()
core = MODULES["core"]


class _Kmi:
    def __init__(self, idname, props=None, active=True):
        self.idname = idname
        self.props = props or {}
        self.active = active
        self.type = 'RIGHTMOUSE'


class _Context:
    window = object()
    region = None

    @contextmanager
    def temp_override(self, **_kw):
        yield


def _event(**mods):
    base = dict(type='RIGHTMOUSE', shift=False, ctrl=False, alt=False, oskey=False)
    base.update(mods)
    return types.SimpleNamespace(**base)


class PassThroughChainTest(unittest.TestCase):
    def setUp(self):
        CALLS.clear()
        RESULTS.clear()
        TIMERS.clear()
        self.owner = core.GesturePassThroughKeymap()

    def _run(self, kmis, event=None):
        handled = self.owner._pass_matched_kmis(_Context(), None, event or _event(), kmis)
        for fn in list(TIMERS):
            fn()
        return handled

    def test_outliner_item_menu_runs_before_generic_menu(self):
        kmis = [
            _Kmi('outliner.operation'),
            _Kmi('wm.call_menu', {'name': 'OUTLINER_MT_context_menu'}),
        ]
        self.assertTrue(self._run(kmis))
        self.assertEqual([c[0] for c in CALLS], ['outliner.operation'])

    def test_outliner_empty_space_falls_back_to_generic_menu(self):
        RESULTS['outliner.operation'] = {'PASS_THROUGH'}
        kmis = [
            _Kmi('outliner.operation'),
            _Kmi('wm.call_menu', {'name': 'OUTLINER_MT_context_menu'}),
        ]
        self.assertTrue(self._run(kmis))
        self.assertEqual(
            CALLS,
            [('outliner.operation', {}),
             ('wm.call_menu', {'name': 'OUTLINER_MT_context_menu'})],
        )

    def test_poll_failure_continues_to_next_entry(self):
        RESULTS['outliner.operation'] = RuntimeError("poll failed")
        kmis = [_Kmi('outliner.operation'), _Kmi('wm.call_menu', {'name': 'M'})]
        self.assertTrue(self._run(kmis))
        self.assertEqual([c[0] for c in CALLS], ['outliner.operation', 'wm.call_menu'])

    def test_file_select_pass_through_then_menu(self):
        RESULTS['file.select'] = {'FINISHED', 'PASS_THROUGH'}
        kmis = [
            _Kmi('file.select', {'pass_through': True}),
            _Kmi('wm.call_menu', {'name': 'FILEBROWSER_MT_context_menu'}),
        ]
        self.assertTrue(self._run(kmis))
        self.assertEqual([c[0] for c in CALLS], ['file.select', 'wm.call_menu'])

    def test_unavailable_menu_passes_to_next_menu(self):
        RESULTS['wm.call_menu'] = {'CANCELLED', 'PASS_THROUGH'}
        kmis = [
            _Kmi('wm.call_menu', {'name': 'FILEBROWSER_MT_context_menu'}),
            _Kmi('wm.call_menu', {'name': 'ASSETBROWSER_MT_context_menu'}),
        ]
        self._run(kmis)
        self.assertEqual(
            [c[1]['name'] for c in CALLS],
            ['FILEBROWSER_MT_context_menu', 'ASSETBROWSER_MT_context_menu'],
        )

    def test_inactive_prelude_and_unknown_operators_are_skipped(self):
        kmis = [
            _Kmi('outliner.operation', active=False),
            _Kmi('view3d.select'),
            _Kmi('wm.call_menu', {'name': 'M'}),
        ]
        self._run(kmis)
        self.assertEqual([c[0] for c in CALLS], ['wm.call_menu'])

    def test_modified_rmb_does_not_open_menus(self):
        kmis = [_Kmi('outliner.operation'), _Kmi('wm.call_menu', {'name': 'M'})]
        self._run(kmis, _event(ctrl=True))
        self.assertNotIn('wm.call_menu', [c[0] for c in CALLS])


if __name__ == "__main__":
    unittest.main()
