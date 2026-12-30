#!/usr/bin/env python3
"""
camera_reports.py -- Compatibility table from saved GoMaxWebcam test reports.

    python tools/camera_reports.py FOLDER

Reads every .json file in the folder (not in subfolders) and prints one row
per camera model and firmware. The files come from strangers: they are only
read as data, anything unexpected is left out, and control characters never
reach the terminal. Needs nothing but Python.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

FORMAT = "gomaxwebcam-camera-test"
VERSION = 1
MAX_BYTES = 256 * 1024
STEPS = ("detect", "identify", "start", "frames", "modes", "windows", "stability", "replug")
RESULTS = ("pass", "fail", "skipped")


def clean(value: Any, length: int = 40) -> str:
    """Printable, single-line, length-limited text; '' for anything else."""
    if not isinstance(value, str):
        return ""
    # "|" would break the table; "\u202e" and friends are not printable
    return "".join(c for c in value if c.isprintable() and c != "|").strip()[:length]


def read_report(path: Path) -> dict[str, Any]:
    """The few fields the table needs. Raises ValueError with the reason if unusable."""
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("too large")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("not valid JSON") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("not a GoMaxWebcam report")
    if data.get("version") != VERSION:
        raise ValueError("unknown report version")
    camera = data.get("camera") if isinstance(data.get("camera"), dict) else {}
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else {}
    results = {}
    for step in data.get("steps") if isinstance(data.get("steps"), list) else []:
        if isinstance(step, dict) and step.get("id") in STEPS and step.get("result") in RESULTS:
            results[step["id"]] = step["result"]
    return {
        "model": clean(camera.get("model")) or "unknown",
        "firmware": clean(camera.get("firmware")) or "unknown",
        "results": results,
        "worked": answers.get("app_worked") if answers.get("app_worked") in ("yes", "no") else "",
    }


def table(reports: list[dict[str, Any]]) -> str:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for report in reports:
        groups[report["model"], report["firmware"]].append(report)
    rows = [["Model", "Firmware", "Reports", *STEPS, "used in an app"]]
    for (model, firmware), group in sorted(groups.items()):
        row = [model, firmware, str(len(group))]
        for step in STEPS:
            results = [report["results"].get(step) for report in group]
            passed, judged = results.count("pass"), results.count("pass") + results.count("fail")
            row.append(f"{passed}/{judged}" if judged else "-")
        tried = [report["worked"] for report in group if report["worked"]]
        row.append(f"{tried.count('yes')}/{len(tried)}" if tried else "-")
        rows.append(row)
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = ["| " + " | ".join(c.ljust(w) for c, w in zip(row, widths)) + " |" for row in rows]
    lines.insert(1, "|" + "|".join("-" * (w + 2) for w in widths) + "|")
    return "\n".join(lines)


def main(arguments: list[str]) -> int:
    if len(arguments) != 1 or not Path(arguments[0]).is_dir():
        print("Usage: python tools/camera_reports.py FOLDER", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8")
    reports = []
    for path in sorted(Path(arguments[0]).glob("*.json")):
        try:
            reports.append(read_report(path))
        except (OSError, ValueError) as exc:
            reason = "cannot be read" if isinstance(exc, OSError) else exc
            print(f"Left out {clean(path.name, 80)}: {reason}", file=sys.stderr)
    if not reports:
        print("No reports found.")
        return 1
    print(table(reports))
    print("\nEach cell: passed / tested. Skipped steps are not counted.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
