"""Pilot repair regressions. All IPC writes go to mocks."""
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kipy.board_types import BoardLayer, Net, Track
from kipy.geometry import Vector2
from kipy.util.units import from_mm
from tools import autoroute, placement, routing_and_rules


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.board = Mock()
        self.net = Net()
        self.net.name = "Signal"
        self.board.get_nets.return_value = [self.net]
        self.board.get_vias.return_value = []
        self.first = ("Signal", "F.Cu", 0.2, 1, 1, 2, 1)
        self.keep = ("Signal", "F.Cu", 0.2, 2, 1, 3, 1)
        self.new = ("Signal", "F.Cu", 0.2, 1, 2, 2, 1)
        self.tracks = []
        for _, _, w, x, y, a, b in [self.first, self.keep]:
            t = Track()
            t.net = self.net
            t.layer = BoardLayer.BL_F_Cu
            t.width = from_mm(w)
            t.start = Vector2.from_xy_mm(x, y)
            t.end = Vector2.from_xy_mm(a, b)
            self.tracks.append(t)
        self.board.get_tracks.return_value = self.tracks

    def inject(self, after):
        with patch.object(autoroute, "live_commit", return_value=nullcontext()):
            return autoroute._inject_routed_diff_into_live_board(
                self.board, [self.first, self.keep], [], after, [], {"Signal"}, "test", ["Signal"])

    def test_patch_preserves_unchanged(self):
        self.assertEqual(self.inject([self.new,self.keep]), (1,0,1))
        self.board.remove_items.assert_called_once_with([self.tracks[0]])

    def test_block_lock_stale_and_outside(self):
        self.tracks[0].locked = True
        with self.assertRaisesRegex(ValueError, "locked"):
            self.inject([self.new,self.keep])
        self.tracks[0].locked = False
        self.tracks[0].width = from_mm(0.3)
        with self.assertRaisesRegex(ValueError, "matches"):
            self.inject([self.new,self.keep])
        with self.assertRaisesRegex(ValueError, "outside"):
            self.inject([("signal", *self.new[1:])])
        with self.assertRaisesRegex(ValueError, "replacement"):
            self.inject([])
        self.board.remove_items.assert_not_called()
        self.board.create_items.assert_not_called()

    def test_invalid_selection(self):
        with patch.object(routing_and_rules, "connect", return_value=(None,self.board)):
            for args in (dict(box_uv=[42]), dict(net_names=[" "]), dict(net_names=["Signal"],layer="F.Cu")):
                self.assertEqual(json.loads(routing_and_rules.delete_tracks_and_vias(**args))["status"],"error")
            self.tracks[0].locked = True
            result = routing_and_rules.delete_tracks_and_vias(net_names=["Signal"])
            self.assertEqual(json.loads(result)["status"], "error")
        self.board.remove_items.assert_not_called()

    def test_unlock_uses_boolean(self):
        fp = Mock()
        with patch.object(placement,"connect",return_value=(None,self.board)), \
                patch.object(placement,"fp_by_ref",return_value={"U1":fp}), \
                patch.object(placement,"live_commit",return_value=nullcontext()):
            placement.lock_footprints(["U1"], False)
            self.assertIs(fp.locked, False)

    def test_journal_before_propagating_partial_failure(self):
        import mcp_server as server
        def move_group_and_reroute():
            raise ValueError("second stage failed")
        with patch.object(server,"capture_board_snapshot",side_effect=[{"before":1},{"after":1}]), \
                patch.object(server,"compute_revert_payload",return_value={"change":1}), \
                patch.object(server,"has_revert_data",return_value=True), \
                patch.object(server,"append_journal_entry") as journal:
            with self.assertRaisesRegex(ValueError,"second stage"):
                server._wrap_with_journal(move_group_and_reroute)()
            journal.assert_called_once_with("move_group_and_reroute",{"change":1})


if __name__ == "__main__":
    unittest.main()
