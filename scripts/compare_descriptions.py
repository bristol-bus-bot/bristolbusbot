"""Compare private weekly gaps with repository text on the PC. Never publish."""
import argparse
import json
from pathlib import Path

FILES = {"in_service": "bus", "waiting": "waiting", "depot": "depot"}


def compare(report, root):
    gaps = report.get("weekly_description_gaps")
    if gaps is None:
        raise ValueError("This report predates the weekly description inventory")
    sources = {(folder, variant): json.loads(
        (root / folder / f"{name}-descriptions.json").read_text(encoding="utf-8"))
        for folder in ("pipeline", "site") for variant, name in FILES.items()}
    rows = []
    for key, item in gaps["items"].items():
        code = key.split(":", 1)[1]
        for variant in item["variants"]:
            matches = {}
            for folder in ("pipeline", "site"):
                source = sources[folder, variant]
                for identifier in (key, code):
                    value = source.get(identifier)
                    if isinstance(value, str) and value.strip():
                        matches[f"{folder}/{identifier}"] = value
            if not matches:
                status = "no text"
            elif not item["unique_code"] or not item.get("model"):
                status = "check vehicle identity"
            elif len(set(matches.values())) > 1:
                status = "conflicting text"
            else:
                status = "check model and wording"
            rows.append(dict(vehicle=key, model=item.get("model"), variant=variant,
                             status=status, matches=matches))
    return {"omitted": gaps["total"] - len(gaps["items"]), "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    data = json.loads(args.report.read_text(encoding="utf-8"))
    print(json.dumps(compare(data, Path(__file__).resolve().parents[1]), indent=2))
