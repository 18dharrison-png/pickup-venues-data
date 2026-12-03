"""Unit tests for the garden-court test: an untagged court beside a house.

Coldwater Canyon Park and Admiralty Park kept untagged tennis courts because the
pitches stand among `building=house` footprints that OSM never wraps in a
residential landuse polygon, so public_filter's excluded-ground test cannot see
them. build_public.refuse_house_court() drops the near-park rescue in that case
and leaves every other rescue alone.

Synthetic geometry only: a small square for the park, houses as points on paper.
shapely is needed to import public_filter; without it the module skips with a
reason, and a skip is not a pass.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))

try:
    import shapely  # noqa: F401  the filter needs it at import time
except ImportError:  # pragma: no cover - the workflow installs it before this runs
    raise unittest.SkipTest("shapely is needed to import public_filter; pip install shapely")

import build_public  # noqa: E402
import public_filter  # noqa: E402


def square(lat, lon, side_deg):
    half = side_deg / 2.0
    return [[(lon - half, lat - half), (lon + half, lat - half),
             (lon + half, lat + half), (lon - half, lat + half),
             (lon - half, lat - half)]]


def park_area():
    return {"id": "way/1", "name": "Coldwater Canyon Park",
            "geom": public_filter.polygons_of_rings(square(34.0, -118.0, 0.002))}


def north(lat, metres):
    return lat + metres / 111_000.0


def context():
    return {
        "padus": None,
        "campuses_by_id": {},
        "campus_index": None,
        "school_areas": None,
        "osm_parks": None,
        "public_areas": public_filter.build_index(
            [{**park_area(), "verdict": "park"}]),
        "recreation": None,
        "excluded": None,
    }


def facts(access="", name=""):
    return {"name": name, "sports": ("tennis",), "access": access,
            "leisure": "pitch", "operator": "", "owner": ""}


class HouseCourtTest(unittest.TestCase):
    """A court beside a house is not the park's court."""

    def fence_and_thirty(self):
        # The park's fence is 111 m from its centre; the court is 30 m past it.
        return (-118.0, north(34.0, 111 + 30))

    def houses(self, point, metres_away=12):
        return build_public.build_house_index(
            [(-118.0, north(point[1], metres_away))])

    def test_an_untagged_court_beside_a_house_stays_out(self):
        point = self.fence_and_thirty()
        decided = public_filter.classify(point, {**context(), **facts()})
        self.assertEqual(decided["attach"], "way/1", "the near rule keeps it first")

        decided = build_public.refuse_house_court(
            decided, "", point, self.houses(point))

        self.assertIsNone(decided["verdict"])
        self.assertIsNone(decided["attach"])
        self.assertIn("beside a house", decided["reason"])

    def test_a_court_with_no_house_nearby_still_joins_the_park(self):
        point = self.fence_and_thirty()
        decided = public_filter.classify(point, {**context(), **facts()})
        houses = build_public.build_house_index([(-118.0, north(34.0, 260))])

        self.assertEqual(
            build_public.refuse_house_court(decided, "", point, houses)["attach"],
            "way/1")

    def test_a_court_inside_the_park_counts_with_a_house_across_the_fence(self):
        # A court inside the park is public ground on its own; a house 200 m
        # away cannot take it.
        point = (-118.0, 34.0)
        decided = public_filter.classify(point, {**context(), **facts()})
        houses = build_public.build_house_index([(-118.0, north(34.0, 200))])

        self.assertEqual(
            build_public.refuse_house_court(decided, "", point, houses)["verdict"],
            "park")

    def test_a_court_tagged_open_beside_a_house_still_joins(self):
        # access=yes is its own proof: this is not an untagged court.
        point = self.fence_and_thirty()
        decided = public_filter.classify(point, {**context(), **facts(access="yes")})

        self.assertEqual(
            build_public.refuse_house_court(decided, "yes", point, self.houses(point))["attach"],
            "way/1")

    def test_a_house_thirty_metres_away_does_not_count(self):
        point = self.fence_and_thirty()

        self.assertIsNone(
            build_public.house_within(self.houses(point, 30), point))
        self.assertIsNotNone(
            build_public.house_within(self.houses(point, 20), point))

    def test_the_recreation_ground_door_is_not_affected(self):
        # A city complex's field is public ground of its own, garden or not.
        point = (-118.0, 34.0)
        ground = {"id": "way/52", "name": "Sports Complex",
                  "geom": public_filter.polygons_of_rings(square(34.0, -118.0, 0.004))}
        settled = {"recreation": public_filter.build_index([ground]),
                   "public_areas": None, "excluded": None}
        decided = build_public.public_shortcut(
            point, {"sports": ("tennis",), "access": "", "operator": ""}, settled)

        self.assertEqual(decided["verdict"], "known")
        self.assertEqual(
            build_public.refuse_house_court(decided, "", point, self.houses(point))["verdict"],
            "known")


if __name__ == "__main__":
    unittest.main()
