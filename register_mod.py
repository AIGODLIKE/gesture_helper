import bpy
from bpy.app.handlers import persistent

from . import ops, ui, props, preferences
from .gesture import gesture_keymap
from .src import translate
from .utils import public_cache
from .gesture.temp_keymap import clear_temp_keymap

module_list = (
    ui,
    ops,
    preferences,
    props,
    translate,
)

_load_pre_handler = None
_load_post_handler = None
_animation_playback_pre_handler = None
_animation_playback_post_handler = None
_load_gesture_snapshot = None
_deferred_init_done = False


def _matches_load_handler(candidate, callback) -> bool:
    return candidate is callback or (
        getattr(candidate, '__module__', None) == callback.__module__
        and getattr(candidate, '__name__', None) == callback.__name__
    )


def _ensure_load_handler(handler_list, callback):
    """Keep one current callback and discard copies left by module reloads."""
    current_found = False
    for candidate in tuple(handler_list):
        if candidate is callback and not current_found:
            current_found = True
            continue
        if _matches_load_handler(candidate, callback):
            try:
                handler_list.remove(candidate)
            except ValueError:
                ...
    if not current_found:
        handler_list.append(callback)
    return callback


def _remove_load_handler(handler_list, callback):
    for candidate in tuple(handler_list):
        if not _matches_load_handler(candidate, callback):
            continue
        try:
            handler_list.remove(candidate)
        except ValueError:
            ...


def _register_load_handlers():
    # WM GestureStore is SKIP_SAVE, so Blender wipes it during file loading.
    global _load_pre_handler, _load_post_handler
    _load_pre_handler = _ensure_load_handler(
        bpy.app.handlers.load_pre, _on_load_pre
    )
    _load_post_handler = _ensure_load_handler(
        bpy.app.handlers.load_post, _on_load_post
    )


def _register_animation_handlers():
    """Invalidate the panel pause snapshot only at playback transitions."""
    global _animation_playback_pre_handler, _animation_playback_post_handler
    handlers = bpy.app.handlers
    playback_pre = getattr(handlers, 'animation_playback_pre', None)
    playback_post = getattr(handlers, 'animation_playback_post', None)
    if playback_pre is not None:
        _animation_playback_pre_handler = _ensure_load_handler(
            playback_pre, _on_animation_playback_transition
        )
    if playback_post is not None:
        _animation_playback_post_handler = _ensure_load_handler(
            playback_post, _on_animation_playback_transition
        )


def _unregister_load_handlers():
    global _load_pre_handler, _load_post_handler, _load_gesture_snapshot
    _remove_load_handler(
        bpy.app.handlers.load_pre, _load_pre_handler or _on_load_pre
    )
    _remove_load_handler(
        bpy.app.handlers.load_post, _load_post_handler or _on_load_post
    )
    _load_pre_handler = None
    _load_post_handler = None
    _load_gesture_snapshot = None


def _unregister_animation_handlers():
    global _animation_playback_pre_handler, _animation_playback_post_handler
    handlers = bpy.app.handlers
    playback_pre = getattr(handlers, 'animation_playback_pre', None)
    playback_post = getattr(handlers, 'animation_playback_post', None)
    if playback_pre is not None:
        _remove_load_handler(
            playback_pre,
            _animation_playback_pre_handler or _on_animation_playback_transition,
        )
    if playback_post is not None:
        _remove_load_handler(
            playback_post,
            _animation_playback_post_handler or _on_animation_playback_transition,
        )
    _animation_playback_pre_handler = None
    _animation_playback_post_handler = None


def _sync_addon_state():
    """Refresh caches and keymap sync after file load or deferred init."""
    from .utils.pref import clear_pref_cache, get_pref
    from .utils.selection import clear_all_active_element_caches

    clear_pref_cache()
    pref = get_pref()
    public_cache.PublicCacheFunc.cache_clear()
    clear_all_active_element_caches(pref)
    pref.update_state()


@persistent
def _on_load_pre(*_args):
    """Flush pending global gesture edits before Blender clears the WM store."""
    global _load_gesture_snapshot
    _load_gesture_snapshot = None
    snapshot_captured = False
    try:
        from .utils.gesture_persistence import (
            cancel_scheduled_gesture_save,
            capture_gesture_snapshot,
            has_unsaved_gesture_changes,
            save_gestures_to_disk,
        )
        try:
            _load_gesture_snapshot = capture_gesture_snapshot()
            snapshot_captured = True
        except Exception:
            ...
        # Only flush when edits are actually pending. An unconditional write
        # here serialized the whole store twice on every file open.
        if (
                not snapshot_captured
                or has_unsaved_gesture_changes(_load_gesture_snapshot)
        ):
            cancel_scheduled_gesture_save()
            save_gestures_to_disk(description='before_file_load')
    except (KeyError, AttributeError, RuntimeError):
        ...
    return None


@persistent
def _on_load_post(*_args):
    global _load_gesture_snapshot
    snapshot = _load_gesture_snapshot
    _load_gesture_snapshot = None
    try:
        # WM GestureStore is SKIP_SAVE: File > Open often resets it to empty.
        from .utils.gesture_persistence import (
            load_gestures_from_disk,
            restore_gesture_snapshot,
            suppress_gesture_disk_save,
        )
        from .utils.gesture_store import get_gestures
        from .utils.selection import suppress_radio_updates
        with suppress_radio_updates(), suppress_gesture_disk_save():
            gestures = get_gestures()
            if gestures is None or len(gestures) == 0:
                restored = (
                    snapshot is not None
                    and restore_gesture_snapshot(snapshot)
                )
                if not restored:
                    load_gestures_from_disk()
            _sync_addon_state()
    except (KeyError, AttributeError, RuntimeError):
        ...
    return None


@persistent
def _on_animation_playback_transition(*_args):
    """Refresh the disabled panel once when playback starts or stops."""
    try:
        from .utils.ui_draw_sync import (
            cancel_modal_ui_refresh,
            invalidate_playback_panel_state,
            tag_gesture_ui_regions,
        )
        # A foreign-modal recovery timer can still be alive when playback
        # starts. Leaving it registered adds an otherwise pointless 8 Hz poll
        # to the playback hot path; playback has its own start/stop lifecycle.
        invalidate_playback_panel_state()
        cancel_modal_ui_refresh()
        tag_gesture_ui_regions()
    except (AttributeError, ReferenceError, RuntimeError, TypeError):
        ...
    return None


def init_register():
    from .utils.pref import clear_pref_cache, get_pref
    from .utils import icons
    from .utils.selection import suppress_radio_updates
    from .utils.gesture_persistence import (
        load_gestures_from_disk,
        suppress_gesture_disk_save,
    )
    from .ui.panel import register as register_panel

    clear_pref_cache()
    pref = get_pref()
    pref.draw_property.force_show_panels_during_modal = False
    register_panel()
    icons.Icons.register()

    with suppress_radio_updates(), suppress_gesture_disk_save():
        pref.preferences_restore()
        prop = getattr(pref, 'other_property', None)
        if prop and not prop.init_addon:
            prop.init_addon = True
        load_gestures_from_disk()
        _sync_addon_state()


def register():
    from .utils.pref import clear_pref_cache
    from .utils.session_state import SessionState
    from .utils import icons
    from .utils.texture import Texture
    from .utils.public_gpu import clear_gpu_caches
    from .utils.gesture_persistence import suppress_gesture_disk_save

    clear_pref_cache()
    SessionState.clear()
    Texture.clear()
    clear_gpu_caches()
    icons.Icons.register()

    for module in module_list:
        module.register()

    clear_temp_keymap()
    # The store is still empty here. Without the disk-save guard this cache
    # rebuild would schedule a debounced save that can overwrite the gesture
    # file with an empty payload before init_register() loads it.
    with suppress_gesture_disk_save():
        public_cache.PublicCacheFunc.cache_clear()
    gesture_keymap.GestureKeymap.key_clear_owned()

    global _deferred_init_done
    if not _deferred_init_done:
        # Mark done only after a successful init: if it raises, the next
        # enable attempt must run the gesture/preferences load again instead
        # of silently starting with an empty store.
        init_register()
        _deferred_init_done = True
    _register_load_handlers()
    _register_animation_handlers()
    from .utils.blf_text import schedule_font_warmup
    schedule_font_warmup()


def unregister():
    from .utils import icons, is_blender_close
    from .utils.pref import clear_pref_cache, get_pref
    from .utils.session_state import SessionState
    from .utils.selection import clear_all_active_element_caches
    from .utils.gesture_persistence import (
        cancel_scheduled_gesture_save,
        save_gestures_to_disk,
        suppress_gesture_disk_save,
    )
    from .utils.backups import log_backup
    from .ops.export_import import Export
    from .ops.quick_add import create_panel_menu
    from .element.element_poll import cancel_poll_cache_timer
    from .gesture.gesture_handle import GestureHandle
    from .gesture.gesture_draw_gpu import GestureGpuDraw
    from .gesture.pass_through import cancel_deferred_operator_timers
    from .utils.ui_draw_sync import (
        cancel_all as cancel_ui_draw_sync,
        clear_panel_layout_freezes,
    )

    from .utils.blf_text import cancel_font_warmup

    _unregister_load_handlers()
    _unregister_animation_handlers()
    cancel_font_warmup()
    cancel_poll_cache_timer()
    cancel_scheduled_gesture_save()
    cancel_ui_draw_sync()
    clear_panel_layout_freezes()
    GestureHandle.cancel_active_gesture_timeout_timer()
    cancel_deferred_operator_timers()
    GestureGpuDraw.force_unregister_draw()

    global _deferred_init_done
    _deferred_init_done = False

    create_panel_menu.stop_adding()
    SessionState.clear()

    pref = get_pref()
    clear_all_active_element_caches(pref)
    with suppress_gesture_disk_save():
        # Shutdown only needs the caches released; a full rebuild would walk
        # every gesture immediately before the store is cleared anyway.
        public_cache.PublicCacheFunc.prepare_store_replacement()
    def _shutdown_log(message):
        try:
            log_backup(message, critical=True)
        except Exception:
            pass

    # Persistence is best-effort during unregister.  A read-only user folder
    # or Blender teardown must not abort class/keymap cleanup halfway through.
    try:
        save_gestures_to_disk()
    except Exception as exc:
        _shutdown_log(f"gestures shutdown save failed: {exc}")
    try:
        pref.preferences_backups()
    except Exception as exc:
        _shutdown_log(f"preferences shutdown backup failed: {exc}")
    try:
        Export.backups(is_blender_close())
    except Exception as exc:
        _shutdown_log(f"automatic shutdown backup failed: {exc}")
    clear_pref_cache()
    gesture_keymap.GestureKeymap.key_clear_owned()

    from .utils.gesture_store import get_gesture_store
    store = get_gesture_store()
    if store is not None:
        with suppress_gesture_disk_save():
            store.gesture.clear()

    for module in module_list:
        module.unregister()
    icons.Icons.unregister()
    from .utils.texture import Texture
    from .utils.public_gpu import clear_gpu_caches
    Texture.clear()
    clear_gpu_caches()
    clear_temp_keymap()
