from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "utils" / "gpu_stroke.py"
PACKAGE = "_gpu_stroke_test"


class GpuStrokeMeshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = (
            "gpu",
            "gpu_extras",
            "gpu_extras.batch",
            PACKAGE,
            f"{PACKAGE}.utils",
            f"{PACKAGE}.utils.color",
            f"{PACKAGE}.utils.gpu_stroke",
        )
        cls.old_modules = {name: sys.modules.get(name) for name in names}

        cls.batches = []
        gpu_batch = types.ModuleType("gpu_extras.batch")

        def batch_for_shader(*args, **kwargs):
            batch = object()
            cls.batches.append((args, kwargs))
            return batch

        gpu_batch.batch_for_shader = batch_for_shader
        package = types.ModuleType(PACKAGE)
        package.__path__ = [str(MODULE_PATH.parents[1])]
        utils = types.ModuleType(f"{PACKAGE}.utils")
        utils.__path__ = [str(MODULE_PATH.parent)]
        color = types.ModuleType(f"{PACKAGE}.utils.color")
        color.color_to_gpu = tuple
        sys.modules.update({
            "gpu": types.ModuleType("gpu"),
            "gpu_extras": types.ModuleType("gpu_extras"),
            "gpu_extras.batch": gpu_batch,
            PACKAGE: package,
            f"{PACKAGE}.utils": utils,
            color.__name__: color,
        })
        spec = importlib.util.spec_from_file_location(
            f"{PACKAGE}.utils.gpu_stroke", MODULE_PATH,
        )
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        spec.loader.exec_module(cls.module)

    @classmethod
    def tearDownClass(cls):
        for name, module in cls.old_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def setUp(self):
        self.batches.clear()
        self.module._STROKE_BATCHES.clear()

    def test_round_joins_are_single_quads_covering_the_disc(self):
        pos, coords, indices = self.module.build_polyline_mesh(
            [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)], 3.0,
        )
        half = (3.0 + self.module.SMOOTH_WIDTH) * 0.5
        # 2 segment quads + 3 join quads, 4 vertices / 2 triangles each.
        self.assertEqual(len(pos), 5 * 4)
        self.assertEqual(len(pos), len(coords))
        self.assertEqual(len(indices), 5 * 2)
        self.assertTrue(all(max(tri) < len(pos) for tri in indices))
        join_pos = pos[8:12]
        join_coords = coords[8:12]
        self.assertEqual(
            join_pos,
            [(-half, -half), (half, -half), (-half, half), (half, half)],
        )
        # lineCoord spans the full square so the fragment fringe cuts a circle.
        self.assertEqual(join_coords, join_pos)

    def test_uncached_strokes_do_not_fill_the_lru(self):
        self.module._TRAIL_STATE = None
        shader = object()
        points = [(0.0, 0.0), (5.0, 5.0)]
        self.module._smooth_stroke_batch(shader, points, 2.0, False, cache=False)
        self.module._smooth_stroke_batch(shader, points, 2.0, False, cache=False)
        self.assertEqual(len(self.module._STROKE_BATCHES), 0)
        self.assertEqual(len(self.batches), 2)

        first = self.module._smooth_stroke_batch(shader, points, 2.0, False)
        second = self.module._smooth_stroke_batch(shader, points, 2.0, False)
        self.assertIs(first, second)
        self.assertEqual(len(self.module._STROKE_BATCHES), 1)
        self.assertEqual(len(self.batches), 3)

    @staticmethod
    def _quads(pos, coords):
        return sorted(
            (tuple(pos[i:i + 4]), tuple(coords[i:i + 4]))
            for i in range(0, len(pos), 4)
        )

    def _full_quads(self, points, lw):
        pos, coords, _indices = self.module.build_polyline_mesh(points, lw)
        return self._quads(pos, coords)

    def test_incremental_trail_matches_full_rebuild_while_growing(self):
        self.module._TRAIL_STATE = None
        points = [(0.0, 0.0), (0.0, 0.0), (4.0, 3.0)]
        for nxt in ((9.0, 1.0), (9.0, 1.0), (12.0, 8.0), (2.0, 15.0)):
            pos, coords, quads = self.module._incremental_trail_mesh(points, 3.0)
            self.assertEqual(quads * 4, len(pos))
            self.assertEqual(self._quads(pos, coords), self._full_quads(points, 3.0))
            points.append(nxt)
        state = self.module._TRAIL_STATE
        pos, coords, _quads = self.module._incremental_trail_mesh(points, 3.0)
        self.assertIs(self.module._TRAIL_STATE, state)
        self.assertEqual(self._quads(pos, coords), self._full_quads(points, 3.0))

    def test_incremental_trail_rebuilds_after_prefix_change(self):
        self.module._TRAIL_STATE = None
        points = [(0.0, 0.0), (5.0, 0.0), (10.0, 0.0), (15.0, 5.0)]
        self.module._incremental_trail_mesh(points, 2.0)
        first_state = self.module._TRAIL_STATE
        # Decimation keeps the anchor and newest point but drops the middle.
        points[:] = [(0.0, 0.0), (10.0, 0.0), (15.0, 5.0), (20.0, 9.0)]
        pos, coords, _quads = self.module._incremental_trail_mesh(points, 2.0)
        self.assertIsNot(self.module._TRAIL_STATE, first_state)
        self.assertEqual(self._quads(pos, coords), self._full_quads(points, 2.0))

    def test_quad_indices_cover_every_quad(self):
        indices = self.module._quad_indices(3)
        self.assertEqual(len(indices), 6)
        self.assertEqual(indices[4:], [(8, 9, 10), (10, 9, 11)])


if __name__ == "__main__":
    unittest.main()
