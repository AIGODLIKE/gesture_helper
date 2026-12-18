"""Thick AA polyline with round joins/caps (gap-less at sharp corners).

Problem: per-segment quads (Blender POLYLINE / butt joins) leave wedges at
sharp turns. The common fix used by SVG, Canvas, ImGui and GPU line libs is
**round joins**: a disc of radius ``half_width`` at every vertex fills the
outer wedge so the stroke never breaks.

Each disc is emitted as a single quad whose ``lineCoord`` spans
``[-half, half]``; the fragment shader's radial fringe below cuts the exact
anti-aliased circle out of it, so no trigonometric fan is needed.

AA matches Blender's POLYLINE fringe:

    alpha *= clamp(half - dist, 0, 1)

where ``dist`` is the distance from the stroke centerline / join center
(``length(lineCoord)``).
"""

from __future__ import annotations

import math
from collections import OrderedDict

import gpu
from gpu_extras.batch import batch_for_shader

from .color import color_to_gpu

SMOOTH_WIDTH = 1.0
# Kept for API compatibility: joins are analytic quads, not polygon fans.
JOIN_SEGMENTS = 16

_STROKE_SHADER = None
_STROKE_SHADER_FAILED = False
# Keep the stage interface alive alongside the shader. ``GPUShader`` has no
# ``__dict__`` on current Blender, so it cannot be stored as a shader attribute.
_STROKE_IFACE = None

# Static outlines are redrawn every frame with identical geometry; building the
# round-join mesh in Python and uploading a new batch each time dominated the
# stroke cost. Keep a bounded LRU of ready GPU batches keyed by local geometry
# (the model-view matrix is a uniform, so transforms do not affect the key).
_STROKE_BATCH_CACHE_MAX = 768
_STROKE_BATCHES: OrderedDict = OrderedDict()
_EMPTY_STROKE = object()

_VERT = """
void main()
{
    vLineCoord = lineCoord;
    gl_Position = ModelViewProjectionMatrix * vec4(pos, 0.0, 1.0);
}
"""

_FRAG = """
/* Match builtin UNIFORM_COLOR: IEC sRGB → linear for sRGB framebuffer encode. */
vec4 gesture_srgb_to_framebuffer_space(vec4 in_color)
{
    vec3 c = max(in_color.rgb, vec3(0.0));
    vec3 c1 = c * (1.0 / 12.92);
    vec3 c2 = pow((c + 0.055) * (1.0 / 1.055), vec3(2.4));
    in_color.rgb = mix(c1, c2, step(vec3(0.04045), c));
    return in_color;
}

void main()
{
    /* Radial distance from stroke center (strip: |y|; join/cap: length). */
    float dist = length(vLineCoord);
    float half_width = (lineWidth + SMOOTH_WIDTH) * 0.5;
    /* Decode before AA so fringe blends in linear (same as sRGB FB blending). */
    vec4 col = gesture_srgb_to_framebuffer_space(color);
    col.a *= clamp(half_width - dist, 0.0, 1.0);
    fragColor = col;
}
"""


def _create_stroke_shader():
    global _STROKE_IFACE
    vert_out = gpu.types.GPUStageInterfaceInfo("GestureStrokeIface")
    vert_out.no_perspective("VEC2", "vLineCoord")

    info = gpu.types.GPUShaderCreateInfo()
    info.define("SMOOTH_WIDTH", "1.0")
    info.push_constant("MAT4", "ModelViewProjectionMatrix")
    info.push_constant("VEC4", "color")
    info.push_constant("FLOAT", "lineWidth")
    info.vertex_in(0, "VEC2", "pos")
    info.vertex_in(1, "VEC2", "lineCoord")
    info.vertex_out(vert_out)
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source(_VERT)
    info.fragment_source(_FRAG)
    shader = gpu.shader.create_from_info(info)
    _STROKE_IFACE = vert_out
    return shader


def get_stroke_shader():
    global _STROKE_SHADER, _STROKE_SHADER_FAILED
    if _STROKE_SHADER is not None:
        return _STROKE_SHADER
    if _STROKE_SHADER_FAILED:
        return None
    try:
        _STROKE_SHADER = _create_stroke_shader()
    except Exception as exc:
        if "background" in str(exc).lower():
            return None
        _STROKE_SHADER_FAILED = True
        return None
    return _STROKE_SHADER


def clear_stroke_shader_cache():
    global _STROKE_SHADER, _STROKE_SHADER_FAILED, _STROKE_IFACE, _TRAIL_STATE
    _STROKE_SHADER = None
    _STROKE_SHADER_FAILED = False
    _STROKE_IFACE = None
    _TRAIL_STATE = None
    _STROKE_BATCHES.clear()


def _as_xy(v):
    return float(v[0]), float(v[1])


def _emit_round_disc(
        pos: list,
        coords: list,
        indices: list,
        cx: float,
        cy: float,
        half: float,
        segments: int = JOIN_SEGMENTS,
) -> None:
    """Round join / cap: one quad, clipped to a circle by the fragment fringe."""
    del segments
    base = len(pos)
    x0 = cx - half
    x1 = cx + half
    y0 = cy - half
    y1 = cy + half
    pos.extend(((x0, y0), (x1, y0), (x0, y1), (x1, y1)))
    coords.extend(((-half, -half), (half, -half), (-half, half), (half, half)))
    indices.append((base, base + 1, base + 2))
    indices.append((base + 2, base + 1, base + 3))


def build_polyline_mesh(
        points,
        line_width: float,
        *,
        is_cycle: bool = False,
        join_segments: int = JOIN_SEGMENTS,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[tuple[int, int, int]]] | None:
    """Build segment quads + round joins/caps (no gaps at sharp corners)."""
    if not points or len(points) < 2:
        return None

    pts = [_as_xy(p) for p in points]
    if is_cycle and pts[0] != pts[-1]:
        pts.append(pts[0])

    # Drop zero-length consecutive duplicates (keeps join math stable).
    cleaned = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - cleaned[-1][0], p[1] - cleaned[-1][1]) > 1e-4:
            cleaned.append(p)
    if is_cycle and len(cleaned) >= 2:
        if math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) > 1e-4:
            cleaned.append(cleaned[0])
    pts = cleaned
    if len(pts) < 2:
        return None

    lw = max(1.0, float(line_width))
    half = (lw + SMOOTH_WIDTH) * 0.5
    del join_segments

    pos: list[tuple[float, float]] = []
    coords: list[tuple[float, float]] = []
    indices: list[tuple[int, int, int]] = []

    count = len(pts)
    # Open path: last point is endpoint; closed path with duplicated first: skip last for joins.
    if is_cycle and count >= 3 and pts[0] == pts[-1]:
        body = count - 1
    else:
        body = count

    # --- segment quads (butt ends) ---
    seg_n = body if is_cycle else (body - 1)
    for i in range(seg_n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % body] if is_cycle else pts[i + 1]
        dx = x1 - x0
        dy = y1 - y0
        length = math.hypot(dx, dy)
        if length < 1e-6:
            continue
        ex = dx / length
        ey = dy / length
        ox = -ey * half
        oy = ex * half

        base = len(pos)
        # lineCoord.y = signed distance across stroke (Blender smoothline).
        pos.append((x0 + ox, y0 + oy))
        coords.append((0.0, half))
        pos.append((x0 - ox, y0 - oy))
        coords.append((0.0, -half))
        pos.append((x1 + ox, y1 + oy))
        coords.append((0.0, half))
        pos.append((x1 - ox, y1 - oy))
        coords.append((0.0, -half))
        indices.append((base + 0, base + 1, base + 2))
        indices.append((base + 1, base + 3, base + 2))

    # --- round joins at every vertex (open ends become round caps) ---
    pos_extend = pos.extend
    coords_extend = coords.extend
    indices_append = indices.append
    corner_coords = ((-half, -half), (half, -half), (-half, half), (half, half))
    base = len(pos)
    for i in range(body):
        x, y = pts[i]
        x0 = x - half
        x1 = x + half
        y0 = y - half
        y1 = y + half
        pos_extend(((x0, y0), (x1, y0), (x0, y1), (x1, y1)))
        coords_extend(corner_coords)
        indices_append((base, base + 1, base + 2))
        indices_append((base + 2, base + 1, base + 3))
        base += 4

    if not indices:
        return None
    return pos, coords, indices


# --- incremental open stroke (live mouse trail) -----------------------------
# The trail only grows by appending samples, so rebuilding its whole mesh every
# frame is wasted work. Segment and join quads are emitted interleaved per
# point (same-color src-over blending is order independent), which makes the
# mesh append-only; any prefix change (decimation, new gesture) rebuilds.
_QUAD_INDICES: list[tuple[int, int, int]] = []
_TRAIL_STATE: dict | None = None


def _quad_indices(quads: int) -> list[tuple[int, int, int]]:
    """Two triangles per 4-vertex quad laid out as (a, b, c, d)."""
    have = len(_QUAD_INDICES) // 2
    if have < quads:
        extend = _QUAD_INDICES.extend
        for q in range(have, max(quads, have * 2, 64)):
            b = q * 4
            extend(((b, b + 1, b + 2), (b + 2, b + 1, b + 3)))
    return _QUAD_INDICES[:quads * 2]


def _append_trail_points(state: dict, points, start: int) -> None:
    half = state["half"]
    pos_extend = state["pos"].extend
    coords_extend = state["coords"].extend
    seg_coords = ((0.0, half), (0.0, -half), (0.0, half), (0.0, -half))
    join_coords = ((-half, -half), (half, -half), (-half, half), (half, half))
    hypot = math.hypot
    last = state["last"]
    quads = state["quads"]
    for i in range(start, len(points)):
        p = points[i]
        x = float(p[0])
        y = float(p[1])
        if last is not None:
            lx, ly = last
            dx = x - lx
            dy = y - ly
            length = hypot(dx, dy)
            if length <= 1e-4:
                continue
            ox = -dy / length * half
            oy = dx / length * half
            pos_extend((
                (lx + ox, ly + oy), (lx - ox, ly - oy),
                (x + ox, y + oy), (x - ox, y - oy),
            ))
            coords_extend(seg_coords)
            quads += 1
        pos_extend((
            (x - half, y - half), (x + half, y - half),
            (x - half, y + half), (x + half, y + half),
        ))
        coords_extend(join_coords)
        quads += 1
        last = (x, y)
    state["last"] = last
    state["quads"] = quads
    state["consumed"] = len(points)
    state["tail"] = _as_xy(points[-1]) if len(points) else None


def _trail_prefix_matches(state, points, lw: float) -> bool:
    consumed = state["consumed"]
    if (
            state["source"] is not points
            or state["lw"] != lw
            or consumed > len(points)
            or consumed == 0
    ):
        return False
    try:
        return (
            _as_xy(points[0]) == state["head"]
            and _as_xy(points[consumed - 1]) == state["tail"]
        )
    except (TypeError, IndexError, ValueError):
        return False


def _incremental_trail_mesh(points, lw: float):
    """Return ``(pos, coords, quads)`` for a growing open polyline."""
    global _TRAIL_STATE
    state = _TRAIL_STATE
    if state is not None and _trail_prefix_matches(state, points, lw):
        if state["consumed"] < len(points):
            _append_trail_points(state, points, state["consumed"])
    else:
        state = {
            "source": points,
            "lw": lw,
            "half": (lw + SMOOTH_WIDTH) * 0.5,
            "pos": [],
            "coords": [],
            "quads": 0,
            "last": None,
            "consumed": 0,
            "head": _as_xy(points[0]),
            "tail": None,
        }
        _append_trail_points(state, points, 0)
        _TRAIL_STATE = state
    return state["pos"], state["coords"], state["quads"]


def _smooth_stroke_batch(shader, points, lw: float, is_cycle: bool, cache: bool = True):
    """Return a cached TRIS batch for *points* (``None`` for an empty stroke).

    ``cache=False`` is for geometry that changes every frame (the live mouse
    trajectory): hashing it would only churn the LRU with dead batches.
    """
    key = None
    if not cache and not is_cycle:
        try:
            if len(points) < 2:
                return None
            pos, coords, quads = _incremental_trail_mesh(points, lw)
        except (TypeError, IndexError, ValueError):
            pos = None
        else:
            # A single point (all duplicates) leaves one join quad: nothing
            # to draw, matching build_polyline_mesh's ``None``.
            if quads < 2:
                return None
            return batch_for_shader(
                shader,
                "TRIS",
                {"pos": pos, "lineCoord": coords},
                indices=_quad_indices(quads),
            )
    if cache:
        try:
            key = (tuple((float(p[0]), float(p[1])) for p in points), lw, bool(is_cycle))
        except (TypeError, IndexError, ValueError):
            key = None
    if key is not None:
        cached = _STROKE_BATCHES.get(key)
        if cached is not None:
            _STROKE_BATCHES.move_to_end(key)
            return None if cached is _EMPTY_STROKE else cached
    mesh = build_polyline_mesh(points, lw, is_cycle=is_cycle)
    if mesh is None:
        batch = None
    else:
        pos, line_coords, indices = mesh
        batch = batch_for_shader(
            shader,
            "TRIS",
            {"pos": pos, "lineCoord": line_coords},
            indices=indices,
        )
    if key is not None:
        _STROKE_BATCHES[key] = _EMPTY_STROKE if batch is None else batch
        if len(_STROKE_BATCHES) > _STROKE_BATCH_CACHE_MAX:
            _STROKE_BATCHES.popitem(last=False)
    return batch


def draw_smooth_stroke(
        points,
        color,
        line_width: float,
        *,
        is_cycle: bool = False,
        smooth: bool = True,
        cache: bool = True,
) -> bool:
    """Draw a gap-less AA stroke with round joins. Returns False to request fallback."""
    del smooth  # kept for call-site compatibility
    shader = get_stroke_shader()
    if shader is None:
        return False

    lw = max(1.0, float(line_width))
    batch = _smooth_stroke_batch(shader, points, lw, is_cycle, cache)
    if batch is None:
        return True

    gpu.state.blend_set("ALPHA")
    shader.bind()
    mvp = gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix()
    shader.uniform_float("ModelViewProjectionMatrix", mvp)
    shader.uniform_float("color", color_to_gpu(color))
    shader.uniform_float("lineWidth", lw)
    batch.draw(shader)
    return True


def draw_blender_polyline(points, color, line_width: float, *, is_cycle: bool = False) -> bool:
    """Fallback: built-in POLYLINE (still has butt-join gaps at sharp corners)."""
    if not points or len(points) < 2:
        return True

    pts = [_as_xy(p) for p in points]
    if is_cycle and pts[0] != pts[-1]:
        pts.append(pts[0])

    paired = []
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        paired.append((x0, y0, 0.0))
        paired.append((x1, y1, 0.0))
    if len(paired) < 2:
        return True

    try:
        shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    except Exception:
        return False

    import bpy
    region = getattr(bpy.context, "region", None)
    if region is not None:
        viewport = (float(region.width), float(region.height))
    else:
        viewport = tuple(float(v) for v in gpu.state.viewport_get()[2:])

    gpu.state.blend_set("ALPHA")
    batch = batch_for_shader(shader, "LINES", {"pos": paired})
    shader.bind()
    shader.uniform_float("viewportSize", viewport)
    shader.uniform_float("lineWidth", max(1.0, float(line_width)))
    shader.uniform_float("color", color_to_gpu(color))
    batch.draw(shader)
    return True
