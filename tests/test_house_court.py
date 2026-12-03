"""Unit tests for the garden-court test: a court edge against a house wall.

Coldwater Canyon Park and Admiralty Park kept untagged courts because the
pitches stand among buildings that OSM never wraps in a residential landuse
polygon, so public_filter's excluded-ground test cannot see them.
build_public.refuse_house_court() drops the near-park rescue when the court's own
outline comes within HOUSE_NEAR_M (10 m) of a house outline — edge to wall, not
centre to centre — and leaves every other rescue alone.

Synthetic geometry only: a small square for the park, a square for the court and
one for the house, all measured in metres on the ground. shapely is needed to
import public_filter; without it the module skips with a reason, and a skip is
not a pass.
"""
import math
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))

try:
    import osmium  # noqa: F401  read_buildings reads OSM with it
    import shapely  # noqa: F401  the filter needs it at import time
except ImportError:  # pragma: no cover - the workflow installs both before this runs
    raise unittest.SkipTest("shapely and osmium are needed; pip install shapely 'osmium>=4,<5'")

import build_public  # noqa: E402
import build_state  # noqa: E402
import public_filter  # noqa: E402

LAT = 34.0
LON = -118.0
METRE_LAT = 1.0 / 111_320.0
METRE_LON = 1.0 / (111_320.0 * math.cos(math.radians(LAT)))


def square(lat, lon, width_m, height_m):
    """A closed ring `width_m` by `height_m` centred on (lon, lat)."""
    half_y = height_m / 2.0 * METRE_LAT
    half_x = width_m / 2.0 * METRE_LON
    return [[(lon - half_x, lat - half_y), (lon + half_x, lat - half_y),
             (lon + half_x, lat + half_y), (lon - half_x, lat + half_y),
             (lon - half_x, lat - half_y)]]


def north(lat, metres):
    return lat + metres * METRE_LAT


def park_area():
    # 200 m square: its north fence is 100 m from its centre.
    return {"id": "way/1", "name": "Coldwater Canyon Park",
            "geom": public_filter.polygons_of_rings(square(LAT, LON, 200, 200))}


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


def building(lat, lon, width_m=10.0, height_m=10.0, tag="house"):
    rings = square(lat, lon, width_m, height_m)
    xs = [p[0] for ring in rings for p in ring]
    ys = [p[1] for ring in rings for p in ring]
    return {"id": "way/9", "rings": rings,
            "bbox": (min(xs), min(ys), max(xs), max(ys)), "building": tag}


def house_index(*buildings):
    return build_public.build_house_index(list(buildings))


def pitch(lat, lon, width_m=20.0, height_m=20.0, access=""):
    return {"lon": lon, "lat": lat, "sports": ("tennis",), "access": access,
            "rings": square(lat, lon, width_m, height_m)}


def near_court(width_m=20.0, height_m=20.0, gap_m=8.0, access=""):
    """A court 30 m past the park fence, with a house wall `gap_m` away.

    The court's south edge is 30 m north of the park's fence (inside the near
    rule's 50 m), and the house's south wall is `gap_m` north of the court's
    north edge. Returns (pitch, house building).
    """
    court_lat = north(LAT, 100 + 30 + height_m / 2.0)
    house_lat = north(court_lat, height_m / 2.0 + gap_m + 5.0)
    return pitch(court_lat, LON, width_m, height_m, access), building(house_lat, LON)


def decide(pitch_dict):
    point = (pitch_dict["lon"], pitch_dict["lat"])
    return public_filter.classify(point, {**context(), **facts(pitch_dict["access"])})


class HouseCourtTest(unittest.TestCase):
    """A court beside a house is not the park's court."""

    def test_a_court_fence_eight_metres_from_a_house_stays_out(self):
        court, house = near_court(gap_m=8.0)
        decided = decide(court)
        self.assertEqual(decided["attach"], "way/1", "the near rule keeps it first")

        decided = build_public.refuse_house_court(
            decided, court, house_index(house))

        self.assertIsNone(decided["verdict"])
        self.assertIsNone(decided["attach"])
        self.assertIn("beside a house", decided["reason"])

    def test_the_court_outline_counts_not_its_centre(self):
        # A 24 m wide court with its fence 9 m from the wall has its centre
        # 26 m away: a 25 m centre-to-centre test kept it. The outline does not.
        court, house = near_court(width_m=24.0, height_m=24.0, gap_m=9.0)
        centre_gap = (house["bbox"][1] + house["bbox"][3]) / 2.0 - court["lat"]
        self.assertGreater(centre_gap / METRE_LAT, 25.0)

        decided = build_public.refuse_house_court(
            decide(court), court, house_index(house))

        self.assertIsNone(decided["verdict"])

    def test_a_court_forty_metres_from_a_house_inside_the_park_stays_in(self):
        court = pitch(LAT, LON)
        house = building(north(LAT, 10 + 40 + 5), LON)
        self.assertIsNone(build_public.house_within(
            house_index(house), (court["lon"], court["lat"]), court["rings"]))

        decided = decide(court)
        self.assertEqual(decided["verdict"], "park")
        self.assertEqual(
            build_public.refuse_house_court(decided, court, house_index(house))["verdict"],
            "park")

    def test_a_court_beside_the_parks_own_building_stays_in(self):
        # Reed Park's lit tennis court stands 9 m from the park's restroom, which
        # is inside the park polygon: that wall is the park's, not a neighbour's.
        court = pitch(north(LAT, 100 + 1 + 10), LON)
        restroom = building(north(LAT, 100 - 5), LON, 10.0, 10.0, tag="yes")
        index = house_index(restroom)
        decided = decide(court)
        self.assertEqual(decided["attach"], "way/1")

        self.assertIsNone(build_public.refuse_house_court(
            decided, court, index)["verdict"])
        self.assertEqual(build_public.refuse_house_court(
            decided, court, index, {"way/1": park_area()["geom"]})["attach"], "way/1")

    def test_a_court_tagged_open_beside_a_house_still_joins(self):
        # access=yes is its own proof: this is not an untagged court.
        court, house = near_court(gap_m=2.0, access="yes")
        decided = decide(court)
        self.assertEqual(decided["attach"], "way/1")

        self.assertEqual(
            build_public.refuse_house_court(decided, court, house_index(house))["attach"],
            "way/1")

    def test_a_court_with_no_house_nearby_still_joins_the_park(self):
        court, _ = near_court()
        decided = decide(court)

        self.assertEqual(
            build_public.refuse_house_court(decided, court, None)["attach"], "way/1")

    def test_a_house_thirty_metres_away_does_not_count(self):
        court, house = near_court(gap_m=30.0)
        close, close_house = near_court(gap_m=5.0)

        self.assertIsNone(build_public.house_within(
            house_index(house), (court["lon"], court["lat"]), court["rings"]))
        self.assertIsNotNone(build_public.house_within(
            house_index(close_house), (close["lon"], close["lat"]), close["rings"]))

    def test_an_untagged_building_of_house_size_counts(self):
        # Admiralty Park's courts stand 0.2 m and 1 m from 16 m2 building=yes
        # cabanas; without the size test the rule never fires there.
        court, _ = near_court(gap_m=1.0)
        cabana = building(north(court["lat"], 10 + 1 + 2), LON, 4.0, 4.0, tag="yes")

        self.assertTrue(build_public.is_house_outline(cabana))
        self.assertIsNone(build_public.refuse_house_court(
            decide(court), court, house_index(cabana))["verdict"])

    def test_a_large_building_beside_a_court_does_not_count(self):
        # A hall, a shop or a grandstand is not a house: a park's own court
        # beside one must not be dropped.
        court, _ = near_court(gap_m=2.0)
        hall = building(north(court["lat"], 10 + 2 + 10), LON, 40.0, 20.0, tag="commercial")

        self.assertFalse(build_public.is_house_outline(hall))
        self.assertEqual(build_public.refuse_house_court(
            decide(court), court, house_index(hall))["attach"], "way/1")

    def test_the_recreation_ground_door_is_not_affected(self):
        # A city complex's field is public ground of its own, garden or not.
        point = (LON, LAT)
        ground = {"id": "way/52", "name": "Sports Complex",
                  "geom": public_filter.polygons_of_rings(square(LAT, LON, 400, 400))}
        settled = {"recreation": public_filter.build_index([ground]),
                   "public_areas": None, "excluded": None}
        decided = build_public.public_shortcut(
            point, {"sports": ("tennis",), "access": "", "operator": ""}, settled)
        court = pitch(LAT, LON)
        house = building(north(LAT, 12), LON)

        self.assertEqual(decided["verdict"], "known")
        self.assertEqual(
            build_public.refuse_house_court(decided, court, house_index(house))["verdict"],
            "known")

    def test_a_campus_rescue_is_not_affected(self):
        # A public school's courts keep the school's own proof, house or not.
        court, house = near_court(gap_m=2.0)
        decided = {"verdict": "school", "reason": "just outside a public high school",
                   "campus": {"id": "way/5"}, "attach": None, "near": True}

        self.assertFalse(build_public.needs_garden_test(decided, ""))
        self.assertEqual(
            build_public.refuse_house_court(decided, court, house_index(house))["verdict"],
            "school")


class ReadBuildingsTest(unittest.TestCase):
    """The house pass keeps only the building outlines near a query box."""

    def write_osm(self, directory, buildings):
        nodes, ways = [], []
        for way_id, tag, lat, lon in buildings:
            half_y = 5.0 / 111_320.0
            half_x = 5.0 / (111_320.0 * math.cos(math.radians(lat)))
            refs = []
            for corner, (sx, sy) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1))):
                node_id = way_id * 10 + corner
                nodes.append(f'<node id="{node_id}" lat="{lat + sy * half_y:.9f}" '
                             f'lon="{lon + sx * half_x:.9f}"/>')
                refs.append(f'<nd ref="{node_id}"/>')
            refs.append(f'<nd ref="{way_id * 10}"/>')  # OSM closes a ring by ref
            ways.append(f'<way id="{way_id}">' + "".join(refs)
                        + f'<tag k="building" v="{tag}"/></way>')
        path = os.path.join(directory, "houses.osm")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('<?xml version="1.0" encoding="UTF-8"?>'
                         '<osm version="0.6">' + "".join(nodes) + "".join(ways)
                         + "</osm>")
        return path

    def test_only_buildings_near_a_box_are_kept(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_osm(directory, [
                (101, "house", 34.0, -118.0),
                (102, "house", 34.0, -117.999),
                (103, "commercial", 34.01, -118.0),
            ])
            # Around the first house only: 20 m either side.
            lat, lon = 34.0, -118.0
            grow_y, grow_x = 20 / 111_320.0, 20 / (111_320.0 * math.cos(math.radians(lat)))
            found = build_state.read_buildings(
                path, [(lon - grow_x, lat - grow_y, lon + grow_x, lat + grow_y)])

        self.assertEqual([item["building"] for item in found], ["house"])
        self.assertEqual(len(found[0]["rings"]), 1)
        self.assertEqual(len(found[0]["rings"][0]), 5)
        self.assertEqual(found[0]["rings"][0][0], found[0]["rings"][0][-1])
        self.assertAlmostEqual(
            found[0]["bbox"][0],
            lon - 5 / (111_320.0 * math.cos(math.radians(lat))), places=6)

    def test_no_boxes_reads_nothing(self):
        self.assertEqual(build_state.read_buildings("missing.osm", []), [])


if __name__ == "__main__":
    unittest.main()
