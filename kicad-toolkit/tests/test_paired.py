import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from routing.paired import _shared, route_group


class PairedTests(unittest.TestCase):
    def link(self, name, y):
        return SimpleNamespace(
            net=name,
            clearance=100000,
            width=100000,
            left=(((0, y), 0),),
            right=(((4000000, y), 0),),
        )

    def test_pair_spacing_and_reversed_ends(self):
        a, b = self.link("A", 0), self.link("B", 600000)
        b.left, b.right = b.right, b.left
        plans = _shared(Mock(), a, b, 150000)
        self.assertEqual([p["net"] for p in plans], ["A", "B"])
        y = [p["add"][0]["points"][1][1] for p in plans]
        self.assertEqual(abs(y[0] - y[1]), 250000)

    def test_one_blocked_member_rejects_both(self):
        geo = Mock()
        geo.legal_segment.side_effect = lambda name, *args: name == "A"
        self.assertIsNone(_shared(geo, self.link("A", 0), self.link("B", 600000), 150000))

    def test_no_cross_layer_shortcut(self):
        a, b = self.link("A", 0), self.link("B", 600000)
        b.right = ((b.right[0][0], 2),)
        self.assertIsNone(_shared(Mock(), a, b, 150000))

    def test_explicit_pair_required(self):
        with self.assertRaises(ValueError):
            route_group(None, {}, {"nets": ["A"]}, ["A", "B"], width=1, gap=1, diameter=2, drill=1)

    def test_branch_ends_at_first_contact(self):
        from routing.paired import _trim

        plan = {"add": [{"layer": 0, "points": [[0, 0], [1, 1], [3, 1], [4, 0], [6, 0]]}]}
        _trim(plan, [{"layer": 0, "points": [[0, 0], [5, 0]]}])
        self.assertEqual(plan["add"][0]["points"], [[5, 0], [6, 0]])

    def test_cross_layer_branch_is_untouched(self):
        from routing.paired import _trim

        plan = {"add": [{"layer": 0, "points": [[0, 0], [6, 0]]}]}
        _trim(plan, [{"layer": 2, "points": [[0, 0], [5, 0]]}])
        self.assertEqual(plan["add"][0]["points"], [[0, 0], [6, 0]])

    def test_preflight_missing_and_offboard(self):
        from unittest.mock import patch

        import shapely as sh

        from routing.paired import check_terminals

        pad = Mock()
        pad.GetNetname.return_value = "A"
        pad.GetPosition.return_value = (10, 10)
        board = Mock()
        board.GetPads.return_value = [pad, pad]
        with patch("routing.paired.BoardGeometry") as geo:
            geo.return_value.outline = sh.box(0, 0, 5, 5)
            with self.assertRaisesRegex(ValueError, "Off-board"):
                check_terminals(board, ["A"])
            with self.assertRaisesRegex(ValueError, "Insufficient"):
                check_terminals(board, ["B"])

    def test_unconnected_second_endpoint_fails(self):
        from unittest.mock import patch

        from benchmarks.paired import complete

        board = Mock()
        pad = Mock()
        pad.GetNetname.return_value = "A"
        board.GetPads.return_value = [pad, pad]
        report = {
            "unconnected_items": [{"items": [{"description": "Pad"}, {"description": "Track [A]"}]}]
        }
        with (
            patch("validation._components", return_value={"id": "island"}),
            patch("validation._identity", return_value="id"),
            patch("validation._repeated_pads"),
        ):
            self.assertFalse(complete(board, report, ["A"]))
            self.assertFalse(complete(board, {"unconnected_items": []}, ["A", "B"]))


class TimingTests(unittest.TestCase):
    def test_comparisons_require_equivalent_outcomes(self):
        from benchmarks.paired_summary import compare

        def series(status, seconds, snapshot="source"):
            return [
                {"status": status, "hash": snapshot, "route": seconds, "total": seconds + 1}
                for _ in range(5)
            ]

        result = compare(
            [
                series("failed", 1),
                series("degraded", 4),
                series("degraded", 3),
                series("paired", 2),
                series("paired", 1, "other"),
            ]
        )
        self.assertNotIn("baseline", result[2])
        self.assertEqual(result[2]["previous"]["route"]["time_saved_pct"], 25)
        self.assertNotIn("previous", result[3])
        self.assertNotIn("previous", result[4])
