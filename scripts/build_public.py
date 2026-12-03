#!/usr/bin/env python3
"""Build one state's venues, keeping only places the public can actually play.

This is the public-only builder: it reuses build_state.py's OSM reading and
grouping, decides each court with public_filter.py, and writes the same NDJSON
the app already reads plus the new "v" field:

  v: "park"    inside public-access PAD-US land (federal/state/local/regional)
     "school"  on a public high-school campus (OSM school area + NCES grades 9-12)
     "known"   named public rec/sports centre, beach court, or access=yes court

A park is judged as a whole, once, and every court inside it inherits that
verdict; a school's courts are grouped into one venue named after the school, the
same way a park's courts are grouped under the park, so a campus is one pin
rather than eight identical "Basketball courts" pins.

Usage:
  python3 build_public.py filtered.osm.pbf out/california.ndjson.gz \
      --padus-geojson padus/california.geojson \
      --schools nces/ccd_sch.zip --school-locations nces/edge_public.csv \
      --baseline --report out/california.report.json \
      --dropped out/california.dropped.jsonl --sample out/california.samples.txt
"""
import argparse
import gzip
import json
import math
import os
import random
import sys
from collections import Counter, defaultdict

import build_state
import pickleball_overlay
import public_filter

# A court nobody has tagged that stands within 25 m of a house is somebody's
# back-garden court, not the park's (see refuse_house_court).
HOUSE_NEAR_M = 25


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="filtered .osm.pbf")
    parser.add_argument("dest", help="output .ndjson.gz")
    parser.add_argument("--padus-geojson", required=True,
                        help="public PAD-US polygons from fetch_padus.py")
    parser.add_argument("--pickleball",
                        help="documented city pickleball sites (data/pickleball/<state>.json)")
    parser.add_argument("--schools", help="NCES CCD school directory zip (grades)")
    parser.add_argument("--school-locations", help="NCES EDGE public school locations CSV")
    parser.add_argument("--baseline", action="store_true",
                        help="also build the old way, to report before vs after")
    parser.add_argument("--report", help="write counts here (JSON)")
    parser.add_argument("--dropped", help="write every dropped court here (JSONL)")
    parser.add_argument("--sample", help="write 10 kept + 10 dropped examples here")
    parser.add_argument("--sample-bbox", help="minx,miny,maxx,maxy to sample from, e.g. Los Angeles")
    parser.add_argument("--seed", type=int, default=7)
    return parser.parse_args(argv)


def items_of(areas):
    """OSM area dicts -> indexable items with a shapely geometry."""
    out = []
    for area in areas:
        geom = public_filter.polygons_of_rings(area["rings"])
        if geom is not None:
            out.append({"id": area["id"], "name": area["name"] or "", "geom": geom,
                        "centroid": area["centroid"],
                        "operator": area.get("operator") or "",
                        "owner": area.get("owner") or "",
                        "ownership": area.get("ownership") or ""})
    return out


def is_field_number(name):
    """True for a bare field number: "3", "12", "Field 7".

    A city's diamonds are often named only by their number. That is not a
    facility name — it is one more diamond of the park's — and a pin labelled
    "12" helps nobody, so the name is dropped and the court is grouped like any
    other unnamed diamond.
    """
    text = " ".join(str(name or "").lower().split())
    if not text:
        return False
    if text.startswith("field "):
        text = text[len("field "):].strip()
    return text.isdigit()


def public_shortcut(point, facts, settled):
    """A court that is public ground on its own proof, ahead of the near rule.

    `landuse=recreation_ground` is a city's sports complex, and a pitch whose
    operator or owner is a city, county or parks department is public ground even
    when it stands hundreds of metres inside a park whose polygon the near rule
    never reaches (Sepulveda Basin's diamonds). Neither is subject to the 50 m
    cap: the cap exists to keep the untagged condo and estate courts out, and a
    court that names a public agency has proof of its own.

    Golf is still not a pickup court and a court tagged closed is still refused,
    so a city golf course and a private club cannot use this door; when this
    returns None, classify() decides the court as before.
    """
    access = str(facts.get("access") or "").strip().lower()
    sports = set(facts.get("sports") or ())
    if access in public_filter.CLOSED_ACCESS:
        return None
    if sports and sports <= public_filter.GOLF_SPORTS:
        return None
    if public_filter.inside(settled.get("recreation"), point) is not None:
        target = None
        if public_filter.inside(settled.get("excluded"), point) is None:
            # The complex's own diamonds are usually drawn a few metres outside
            # the park polygon they belong to: hand them to the park's pin so the
            # park counts them instead of publishing a pin per field number.
            target = public_filter.nearby(settled.get("public_areas"), point,
                                          limit_m=public_filter.NEAR_PUBLIC_M,
                                          accept=public_filter.is_play_area)
        return public_filter.decision("known", "inside recreation ground",
                                      attach=target["id"] if target else None, near=True)
    operator = facts.get("operator") or facts.get("owner")
    if operator and public_filter.is_public_operator(operator):
        target = None
        if public_filter.inside(settled.get("excluded"), point) is None:
            target = public_filter.nearby(settled.get("public_areas"), point,
                                          limit_m=public_filter.NEAR_PUBLIC_M,
                                          accept=public_filter.is_play_area)
        return public_filter.decision(
            "known", f"run by {public_filter.normalise(operator)}",
            attach=target["id"] if target else None, near=True)
    return None


def build_house_index(points, cell_deg=0.0003):
    """A grid of house centres: {cell: [(lon, lat), ...]} for `house_within`.

    Houses are far too numerous to keep as shapely polygons — a state extract has
    millions — so only the centre of each footprint is kept, in a grid of cells a
    few tens of metres across. A house is never much wider than 25 m, so its
    centre being outside the limit while its wall is inside is the rare case, and
    that case keeps a court rather than dropping one.
    """
    grid = {}
    for lon, lat in points:
        cell = (int(math.floor(lon / cell_deg)), int(math.floor(lat / cell_deg)))
        grid.setdefault(cell, []).append((lon, lat))
    return grid or None


def house_within(grid, point, limit_m=HOUSE_NEAR_M, cell_deg=0.0003):
    """The first house centre within `limit_m` of `point`, or None."""
    if not grid:
        return None
    lon, lat = point
    try:
        cx, cy = int(math.floor(lon / cell_deg)), int(math.floor(lat / cell_deg))
    except (TypeError, ValueError):
        return None
    cos_lat = math.cos(math.radians(lat))
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for hlon, hlat in grid.get((cx + dx, cy + dy), ()):
                if math.hypot((hlon - lon) * cos_lat, hlat - lat) * 111_320.0 <= limit_m:
                    return (hlon, hlat)
    return None


def refuse_house_court(decided, access, point, houses):
    """Drop a near-park rescue when the untagged court stands beside a house.

    Coldwater Canyon Park and Admiralty Park each kept untagged tennis courts
    this way: the pitches sit among `building=house` and `building=residential`
    footprints that OSM never wraps in a residential landuse polygon, so the
    excluded-ground test cannot see them. A court the park really owns stands
    inside the park or on the complex's own ground, so it never reaches here.

    Only the park rescue is affected: a campus rescue keeps its own proof, a
    recreation ground or a public operator keeps its own too, and a court tagged
    access=yes/public is not an untagged court at all.
    """
    if not decided or not decided.get("verdict") or not decided.get("near"):
        return decided
    if decided.get("campus") is not None:
        return decided
    if not str(decided.get("reason") or "").startswith("just outside "):
        return decided
    if str(access or "").strip().lower() in public_filter.OPEN_ACCESS:
        return decided
    if house_within(houses, point) is None:
        return decided
    return public_filter.decision(
        None, f"untagged court beside a house (within {HOUSE_NEAR_M} m), not the park's")


def main(argv=None):
    args = parse_args(argv or sys.argv[1:])
    if public_filter.Point is None:
        sys.exit("shapely is required: pip install shapely")

    # Geometry is repaired once here, when the extract is loaded, and one STRtree
    # is built over the result: the park verdicts are cheap point tests from then
    # on. Anything that cannot be repaired is dropped and counted in the report.
    padus_stats = {}
    padus = public_filter.build_index(
        public_filter.load_padus_geojson(args.padus_geojson, stats=padus_stats))
    if padus_stats:
        print(f"padus: {padus_stats.get('repaired', 0)} invalid polygons repaired, "
              f"{padus_stats.get('unrepaired', 0)} dropped")
    schools = (public_filter.load_schools(args.schools, args.school_locations)
               if args.schools and args.school_locations else [])

    # keep_private: a public school's courts are usually tagged access=private in
    # OSM, so dropping them at read time made the school rule unreachable.
    collector = build_state.read(args.source, keep_private=True)

    school_area_items = items_of([area for area in collector.restricted
                                  if (area.get("amenity") or "") == "school"])
    campuses = public_filter.resolve_campuses(school_area_items, schools)
    campuses_by_id = {campus["id"]: campus for campus in campuses}
    school_area_index = public_filter.build_index(school_area_items)
    park_items = items_of(collector.parks)

    # Parks and rec centres are judged as a whole, once, instead of court by
    # court: public land covering at least half of the area makes every court
    # inside it public ground. Testing each court against PAD-US on its own lost
    # real courts, because a park boundary and its PAD-US polygon never line up
    # exactly — Palms Park lost its basketball court and Sepulveda Basin 28 of
    # 36 baseball fields that way.
    public_areas = []
    unmeasured_parks = 0
    agency_parks = 0
    for item in park_items:
        try:
            coverage = public_filter.public_coverage(item["geom"], padus)
        except Exception:
            # A park GEOS cannot measure is skipped and counted, never fatal.
            unmeasured_parks += 1
            continue
        if coverage >= public_filter.PARK_COVERAGE:
            public_areas.append({**item, "verdict": "park"})
        elif public_filter.is_public_agency_park(item):
            # PAD-US covers under half of plenty of real city parks, so the
            # coverage test alone leaves their courts to be judged one by one and
            # drops the ones outside the public parcels. OSM says who runs a park
            # far more often than PAD-US draws it: an operator or owner of "City
            # of ...", a park district or a community services district is proof
            # the park is public ground, and it is then judged as a whole like
            # any other verified park. Clubs and private owners are refused
            # inside is_public_agency_park.
            public_areas.append({**item, "verdict": "park"})
            agency_parks += 1
        elif public_filter.is_public_rec_name(item["name"]):
            # PAD-US has no polygon for all public ground: Sepulveda Basin's park
            # polygon is only 36% covered by it, split between the city's golf
            # and sports units, while every one of its 36 baseball fields is
            # inside the park and outside those units. A park whose own name
            # calls it a public recreation area is public ground by name, the
            # same proof a named recreation centre gets, and is judged as a
            # whole like any other verified park. A club or other private name
            # is refused by is_public_rec_name.
            public_areas.append({**item, "verdict": "park"})
    for item in items_of(collector.centres):
        if public_filter.is_public_rec_name(item["name"]):
            public_areas.append({**item, "verdict": "known"})
    public_area_index = public_filter.build_index(public_areas)
    park_index = public_filter.build_index(park_items)

    # A court drawn just outside a park or campus is kept when it is within
    # NEAR_PUBLIC_M of one (public_filter.classify). A club, private school or
    # golf course next door must not borrow that proof, so the areas that are
    # not public places are indexed too: OSM restricted areas (school, college,
    # golf course, club) plus any park or centre whose name says club, HOA,
    # apartments or a chain gym.
    private_named = [item for item in park_items + items_of(collector.centres)
                     if public_filter.is_private_name(item["name"])]
    # Private ground too: a residential subdivision, an apartment or hotel
    # building, a hotel's grounds, a private garden or a historic estate. A court
    # standing on any of it never joins the park beside it — the condo courts
    # behind a park fence are the residents' courts, and they usually carry no
    # access tag at all.
    private_ground = items_of(collector.private_land)
    # landuse=recreation_ground: a city's sports complex. A field on that ground
    # is a public place of its own, so it is kept even beyond the near rule's
    # 50 m cap.
    recreation = items_of(collector.recreation)
    # Houses, flats and apartment blocks, as centre points: an untagged court
    # standing within HOUSE_NEAR_M of one is a garden court, not the park's.
    houses = build_house_index(collector.houses)
    excluded_index = public_filter.build_index(
        items_of(collector.restricted) + private_named + private_ground)
    campus_index = public_filter.build_index(campuses)
    print(f"  private ground: {len(private_ground)} areas, "
          f"{len(recreation)} recreation grounds, "
          f"{len(collector.houses)} houses, "
          f"{len(public_areas)} public areas "
          f"({agency_parks} verified by operator/owner, {unmeasured_parks} unmeasured)")

    # School areas that are NOT proven public (private schools, elementary and
    # middle schools, anything NCES has no 9-12 record for). Courts inside them
    # must all be dropped, so their kept/dropped totals are reported: that is
    # what proves a private school like Loyola High School stays off the map.
    unproven_index = public_filter.build_index(
        [area for area in school_area_items if area["id"] not in campuses_by_id]
    )
    unproven = defaultdict(lambda: {"kept": 0, "dropped": 0, "name": ""})

    settled = {
        "padus": padus,
        "campuses_by_id": campuses_by_id,
        "campus_index": campus_index,
        "school_areas": school_area_index,
        "osm_parks": park_index,
        "public_areas": public_area_index,
        "recreation": public_filter.build_index(recreation),
        "houses": houses,
        "excluded": excluded_index,
    }
    before = len(collector.pitches)
    kept, dropped = [], []
    school_members = defaultdict(list)
    school_details = {}
    nearby_kept = []

    for pitch in collector.pitches:
        point = (pitch["lon"], pitch["lat"])
        park = public_filter.inside(park_index, point)
        if park is not None:
            # Remember which park's ground the court stands on. The regression
            # check below counts courts per park, so a court that moved into a
            # facility pin is still counted as that park's court.
            pitch["park"] = park["id"]
        if is_field_number(pitch["name"]):
            pitch["name"] = None
        facts = {
            **settled,
            "name": (park or {}).get("name") or pitch["name"],
            "sports": pitch["sports"],
            "access": pitch["access"],
            "leisure": pitch.get("leisure") or "",
            "operator": pitch.get("operator") or "",
            "owner": pitch.get("owner") or "",
        }
        # Public ground on its own proof first (recreation ground, a city or
        # county operator); everything else goes through the full rule.
        decided = public_shortcut(point, facts, settled) or public_filter.classify(point, facts)
        # The garden-court test: an untagged court kept only because it stands
        # near a park fence, with a house within 25 m of it, is the neighbour's.
        decided = refuse_house_court(decided, pitch["access"], point, houses)
        verdict, reason, campus = decided["verdict"], decided["reason"], decided["campus"]

        # Count against every unproven school site the court sits in, so a
        # campus nested inside a district parcel is still reported.
        for area in public_filter.inside_all(unproven_index, point):
            entry = unproven[area["id"]]
            entry["name"] = area["name"]
            entry["kept" if verdict else "dropped"] += 1

        if verdict is None:
            dropped.append({
                "id": pitch["id"], "name": pitch["name"] or (park or {}).get("name"),
                "lat": round(pitch["lat"], 6), "lon": round(pitch["lon"], 6),
                "sports": sorted(pitch["sports"]), "access": pitch["access"],
                "leisure": pitch.get("leisure") or "", "reason": reason,
            })
            continue
        pitch["v"] = verdict
        if decided["attach"]:
            # group() puts a pitch carrying this on the named park's pin, so a
            # court just outside the fence counts under the park, not beside it.
            pitch["attach_park"] = decided["attach"]
        if decided["near"]:
            nearby_kept.append({
                "id": pitch["id"], "name": pitch["name"],
                "lat": round(pitch["lat"], 6), "lon": round(pitch["lon"], 6),
                "sports": sorted(pitch["sports"]), "verdict": verdict,
                "reason": reason, "attached_to": decided["attach"],
            })
        if verdict == "school":
            school_members[campus["id"]].append(pitch)
            school_details[campus["id"]] = campus
        else:
            kept.append(pitch)

    # One facility drawn as many pitches under one name is one place. Some of its
    # pitches can fall inside a park polygon and some outside, which published
    # the facility twice: six pickleball courts counted under the bird refuge and
    # the rest under the centre's own name. A non-generic name shared by two or
    # more pitches marks the whole set as a facility of its own, so group() keeps
    # them together and out of the park.
    facility_names = Counter(
        public_filter.normalise(pitch["name"]) for pitch in kept
        if pitch["name"] and not public_filter.is_generic_court_name(pitch["name"]))
    for pitch in kept:
        name = public_filter.normalise(pitch["name"])
        if name and facility_names[name] > 1:
            pitch["own_facility"] = True

    collector.pitches = kept
    venues = build_state.group(collector, keep_restricted=True)

    # A grouped venue is named after its park or first court; give it that
    # verdict so the app can label it.
    labels = {}
    for pitch in kept:
        labels.setdefault(pitch["id"], pitch["v"])
    for park in collector.parks:
        if park["id"] in labels:
            continue
        # A park is judged on its own ground; a school site inside it doesn't
        # change what the park is. The near rule is off here: a park's own
        # label must not come from the park next door.
        decided = public_filter.classify(park["centroid"], {
            **settled, "school_areas": None, "name": park["name"], "sports": (),
            "access": "", "leisure": "park", "allow_near": False,
        })
        if decided["verdict"]:
            labels[park["id"]] = decided["verdict"]
    for venue in venues:
        venue["v"] = labels.get(venue["id"], "known")

    for campus_id, members in school_members.items():
        campus = school_details[campus_id]
        lon, lat = campus["centroid"]
        name = campus["name"] or campus.get("school") or "Public high school"
        school_venue = build_state.venue(campus_id, name, lon, lat, members, None)
        if school_venue:
            school_venue["v"] = "school"
            venues.append(school_venue)

    venues.sort(key=lambda venue: venue["id"])

    # Pickleball after every OSM rule: the city's own list fills in the hybrid
    # courts OSM tags as tennis, and a venue that already carries an explicit
    # pickleball count from OSM is left exactly as it is.
    pickleball_stats = {"osm": 0, "merged": 0, "added": 0, "skipped": 0}
    pickleball_source = None
    if args.pickleball:
        entries, pickleball_source = pickleball_overlay.load(args.pickleball)
        venues, pickleball_stats = pickleball_overlay.apply(venues, entries)
        print("  " + pickleball_overlay.describe(pickleball_stats, pickleball_source))
        venues.sort(key=lambda venue: venue["id"])

    os.makedirs(os.path.dirname(args.dest) or ".", exist_ok=True)
    with gzip.open(args.dest, "wt", encoding="utf-8") as handle:
        for venue in venues:
            handle.write(json.dumps(venue, ensure_ascii=False, separators=(",", ":")) + "\n")

    by_verdict = Counter(venue["v"] for venue in venues)
    by_reason = Counter(item["reason"] for item in dropped)
    print(f"{args.source}: {before} courts/fields read -> {len(venues)} venues "
          f"({dict(sorted(by_verdict.items()))}), {len(dropped)} courts dropped")
    print(f"  courts just outside a public park or school: {len(nearby_kept)} kept "
          f"(within {public_filter.NEAR_PUBLIC_M} m, {public_filter.NEAR_PUBLIC_UNTAGGED_M} m untagged)")

    baseline_venues = build_state.group(build_state.read(args.source)) if args.baseline else []
    baseline = len(baseline_venues) if args.baseline else None
    if args.baseline:
        print(f"  baseline (old rules, same extract): {baseline} venues")

    # The old builder kept every court standing in a park. This one may only lose
    # courts to rules that are meant to fire (private access, club names, a park
    # nobody could verify), so a park that comes out smaller is counted and
    # reported: the CI check fails when more than 2% of kept parks lose courts.
    old_courts = {venue["id"]: sum(venue["s"].values()) for venue in baseline_venues}
    # Count courts per park, not per pin. A named facility that keeps its own pin
    # takes its courts out of the park's pin without losing them, and this check
    # is about courts the map lost, not about where their pin sits.
    park_court_totals = Counter()
    for pitch in kept:
        if pitch.get("park"):
            park_court_totals[pitch["park"]] += len(pitch["sports"])
    park_venues = [venue for venue in venues if venue["v"] == "park"]
    regressed = []
    for venue in park_venues:
        was = old_courts.get(venue["id"])
        if was is None:
            continue
        now = park_court_totals.get(venue["id"], sum(venue["s"].values()))
        if now < was:
            regressed.append({"id": venue["id"], "name": venue["n"],
                              "old": was, "new": now, "lost": was - now})
    regressed.sort(key=lambda item: (-item["lost"], item["id"]))
    rate = len(regressed) / len(park_venues) if park_venues else 0.0
    park_courts = {
        "parks": len(park_venues),
        "regressed": len(regressed),
        "rate": round(rate, 4),
        "examples": regressed[:10],
    }
    if park_venues:
        print(f"  parks: {len(park_venues)}, losing courts vs the old builder: "
              f"{len(regressed)} ({rate:.2%})")

    if args.dropped:
        os.makedirs(os.path.dirname(args.dropped) or ".", exist_ok=True)
        with open(args.dropped, "w", encoding="utf-8") as handle:
            for item in dropped:
                handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")

    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump({
                "state": os.path.basename(args.dest).split(".")[0],
                "baseline_venues": baseline,
                "courts_before": before,
                "venues_after": len(venues),
                "by_verdict": dict(sorted(by_verdict.items())),
                "school_campuses": len(school_members),
                "unproven_school_areas": [
                    {"id": area_id, "name": entry["name"],
                     "kept": entry["kept"], "dropped": entry["dropped"]}
                    for area_id, entry in sorted(unproven.items())
                ],
                "padus_polygons": len(padus[1]) if padus else 0,
                "padus_repaired": padus_stats.get("repaired", 0),
                "padus_unrepaired": padus_stats.get("unrepaired", 0),
                "parks_unmeasured": unmeasured_parks,
                "parks_verified_by_agency": agency_parks,
                "public_areas": len(public_areas),
                "private_ground_areas": len(private_ground),
                "recreation_ground_areas": len(recreation),
                "park_courts": park_courts,
                "schools_9_12": len(schools),
                "nearby_public": {
                    "limit_m": public_filter.NEAR_PUBLIC_M,
                    "untagged_limit_m": public_filter.NEAR_PUBLIC_UNTAGGED_M,
                    "count": len(nearby_kept),
                    "courts": nearby_kept,
                },
                "pickleball": {
                    "source": pickleball_source,
                    "merged": pickleball_stats.get("merged", 0),
                    "added": pickleball_stats.get("added", 0),
                    "left_to_osm": pickleball_stats.get("osm", 0),
                    "added_names": pickleball_stats.get("added_names", []),
                },
                "dropped": len(dropped),
                "dropped_by_reason": dict(by_reason.most_common()),
            }, handle, indent=2, sort_keys=True)

    if args.sample:
        random.seed(args.seed)
        box = None
        if args.sample_bbox:
            box = tuple(float(value) for value in args.sample_bbox.split(","))
        inside_box = (lambda lat, lon: box[0] <= lon <= box[2] and box[1] <= lat <= box[3])
        kept_pool = [v for v in venues if not box or inside_box(v["la"], v["lo"])]
        drop_pool = [d for d in dropped if not box or inside_box(d["lat"], d["lon"])]
        lines = [f"# 10 random KEPT ({len(kept_pool)} candidates)"]
        for venue in random.sample(kept_pool, min(10, len(kept_pool))):
            lines.append(f"{venue['n']}\t{venue['la']},{venue['lo']}\t{venue['v']}\t{venue['id']}")
        lines += ["", f"# 10 random DROPPED ({len(drop_pool)} candidates)"]
        for item in random.sample(drop_pool, min(10, len(drop_pool))):
            lines.append(f"{item['name'] or '(unnamed)'}\t{item['lat']},{item['lon']}\t"
                         f"{','.join(item['sports'])}\t{item['reason']}")
        text = "\n".join(lines) + "\n"
        os.makedirs(os.path.dirname(args.sample) or ".", exist_ok=True)
        with open(args.sample, "w", encoding="utf-8") as handle:
            handle.write(text)
        print(text)


if __name__ == "__main__":
    main()
