"""Refresh private stop bearings from DfT NaPTAN access-nodes CSV exports.

Run from the repository root with the downloaded CSV paths as arguments.
Source: https://naptan.api.dft.gov.uk/v1/access-nodes?atcoAreaCodes=010,017,018,019,160,360,460,531,533&dataFormat=csv
"""
import csv
import json
import sys
import textwrap
from collections import defaultdict
from pathlib import Path

SITE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SITE))
from app.services.stops import BBOX  # noqa: E402


def bearings(paths):
    south, north, west, east = BBOX
    values = defaultdict(set)
    for path in paths:
        with open(path, encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                if row["Status"] != "active" or row["StopType"] != "BCT":
                    continue
                code = row["NaptanCode"].strip().lower()
                if (code and south <= float(row["Latitude"]) <= north
                        and west <= float(row["Longitude"]) <= east):
                    values[code].add(row["Bearing"].strip())
    groups = defaultdict(list)
    for code, directions in sorted(values.items()):
        if len(directions) == 1 and "" not in directions:
            groups[next(iter(directions))].append(code)
    return groups


if __name__ == "__main__":
    if not sys.argv[1:]:
        raise SystemExit("Supply the NaPTAN CSV files")
    groups = bearings(sys.argv[1:])
    if not groups:
        raise SystemExit("No active stop bearings found")
    target = SITE / "app/data/stop_bearings.json"
    # Wrap at spaces between stop codes to keep the snapshot reviewable.
    entries = [textwrap.fill(f'  "{key}": {json.dumps(codes)}', width=110,
                             subsequent_indent="    ", break_long_words=False)
               for key, codes in sorted(groups.items())]
    target.write_text("{\n" + ",\n".join(entries) + "\n}\n", encoding="utf-8", newline="\n")
