"""
camera_report.py -- The report of the guided "Help test with your GoPro" run.

A report is a plain dictionary (see build_report) with three renderings:
  JSON     complete, versioned, saved as a file
  text     complete, what the tester reviews and copies
  email    short enough for a mailto: link

Everything the camera, Windows or the tester put into it passes through
privacy.scrub(), so no rendering can contain personal details.
"""

from __future__ import annotations

import os
import platform
import re
import sys
from datetime import date
from typing import Any, Iterable
from urllib.parse import quote

from gomaxwebcam import __version__
from gomaxwebcam.privacy import scrub

FORMAT = "gomaxwebcam-camera-test"
VERSION = 1
ADDRESS = "devinfase@gmail.com"

PASS, FAIL, SKIPPED = "pass", "fail", "skipped"

#: Some mail programs cut a mailto: link off at about 2,000 characters
MAX_MAILTO = 1900
MAX_COMMENT = 1000

APPS = ("Zoom", "Google Meet", "Microsoft Teams", "OBS", "Discord", "Other")
_CHOICES = {
    "saw_yourself": ("yes", "no", "unsure"),
    "lag": ("none", "a little", "a lot"),
    "colours": ("fine", "odd"),
    "app_worked": ("yes", "no", "not tried"),
}


def clean_answers(raw: Any) -> dict[str, Any]:
    """Keep only known questions and values from the dashboard's form."""
    raw = raw if isinstance(raw, dict) else {}
    answers: dict[str, Any] = {
        key: raw[key] if raw.get(key) in choices else ""
        for key, choices in _CHOICES.items()
    }
    apps = raw.get("apps")
    answers["apps"] = [app for app in APPS if isinstance(apps, list) and app in apps]
    comments = raw.get("comments")
    answers["comments"] = comments.strip()[:MAX_COMMENT] if isinstance(comments, str) else ""
    return answers


def system_info() -> dict[str, str]:
    if sys.platform == "win32":
        build = sys.getwindowsversion().build
        name = f"Windows {'11' if build >= 22000 else '10'} (build {build})"
    else:
        name = f"{platform.system()} {platform.release()}"
    return {
        "os": name,
        "arch": platform.machine(),
        "python": platform.python_version(),
        "run_from": "exe" if getattr(sys, "frozen", False) else "python",
    }


def build_report(
    camera: dict[str, Any],
    connection: dict[str, Any],
    virtual_camera: dict[str, Any],
    steps: Iterable[dict[str, Any]],
    answers: Any,
    log_lines: Iterable[str] = (),
) -> dict[str, Any]:
    """Assemble a report and scrub every piece of text in it."""
    report = {
        "format": FORMAT,
        "version": VERSION,
        "date": date.today().isoformat(),
        "app_version": __version__,
        "system": system_info(),
        "camera": camera,
        "connection": connection,
        "virtual_camera": virtual_camera,
        "steps": [dict(step) for step in steps],
        "answers": clean_answers(answers),
        "log": list(log_lines)[-25:],
    }
    return _scrub_all(report)


def _scrub_all(value: Any) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {key: _scrub_all(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_all(item) for item in value]
    return value


def score(report: dict[str, Any]) -> tuple[int, int]:
    """(passed, counted). Skipped steps do not count."""
    results = [step["result"] for step in report["steps"]]
    return results.count(PASS), results.count(PASS) + results.count(FAIL)


def subject(report: dict[str, Any]) -> str:
    camera = report["camera"]
    passed, counted = score(report)
    parts = [camera.get("model") or "unknown camera"]
    if camera.get("firmware"):
        parts.append(f"fw {camera['firmware']}")
    parts.append(f"{passed}/{counted} passed" if counted else "no camera found")
    return "GoMaxWebcam test: " + ", ".join(parts)


def _step_line(step: dict[str, Any], detail: bool = True) -> str:
    line = f"[{step['result']}] {step['title']}"
    return f"{line}: {step['detail']}" if detail and step.get("detail") else line


def _head(report: dict[str, Any]) -> list[str]:
    camera, system, output = report["camera"], report["system"], report["virtual_camera"]
    chosen = " (chosen by tester)" if camera.get("model_source") == "tester" else ""
    return [
        f"Report: {FORMAT} v{report['version']}, {report['date']}",
        f"App: {report['app_version']} ({system['run_from']}, Python {system['python']})",
        f"System: {system['os']}, {system['arch']}",
        f"Camera: {camera.get('model') or 'unknown'}{chosen}, firmware {camera.get('firmware') or 'unknown'}"
        + (f", lens {camera['lens']}" if camera.get("lens") else ""),
        f"Connection: {', '.join(str(v) for v in report['connection'].values() if v) or 'none'}",
        f"Virtual camera: {output.get('name') or 'none'}",
    ]


def _answer_lines(answers: dict[str, Any]) -> list[str]:
    apps = ", ".join(answers["apps"]) or "none named"
    return [
        f"Saw a live picture: {answers['saw_yourself'] or 'not answered'}",
        f"Worked in another app: {answers['app_worked'] or 'not answered'} ({apps})",
        f"Lag: {answers['lag'] or 'not answered'}; colours: {answers['colours'] or 'not answered'}",
    ]


def as_text(report: dict[str, Any]) -> str:
    """The whole report as readable text."""
    answers = report["answers"]
    lines = [subject(report), "", *_head(report), "", "Steps"]
    lines += [_step_line(step) for step in report["steps"]]
    lines += ["", "Answers", *_answer_lines(answers)]
    if answers["comments"]:
        lines += [f"Comments: {answers['comments']}"]
    if report["log"]:
        lines += ["", "Warnings from the app", *report["log"]]
    return "\n".join(lines) + "\n"


def mailto(report: dict[str, Any], address: str = ADDRESS) -> str:
    """A mailto: link holding as much of the report as safely fits."""
    answers = report["answers"]
    steps = report["steps"]
    head = [*_head(report), ""]
    tail = ["", *_answer_lines(answers)]
    if answers["comments"]:
        tail.append(f"Comments: {answers['comments']}")

    def link(lines: list[str]) -> str:
        body = "\r\n".join(lines)
        return f"mailto:{address}?subject={quote(subject(report))}&body={quote(body)}"

    full = link(head + [_step_line(step) for step in steps] + tail)
    if len(full) <= MAX_MAILTO:
        return full
    # Failures matter most: keep their details, name the rest
    short = [_step_line(step, detail=step["result"] == FAIL) for step in steps]
    note = ["", "(Shortened. Please paste the copied report or attach the file.)"]
    lines = head + short + tail + note
    result = link(lines)
    while len(result) > MAX_MAILTO and len(lines) > len(head):
        longest = max(range(len(lines)), key=lambda i: len(lines[i]))
        if len(lines[longest]) > 60:
            lines[longest] = lines[longest][: max(57, len(lines[longest]) - 40)] + "..."
        else:
            del lines[-len(note) - 1]
        result = link(lines)
    return result


def file_name(report: dict[str, Any]) -> str:
    model = re.sub(r"[^A-Za-z0-9]+", "-", str(report["camera"].get("model") or "unknown")).strip("-")
    return f"gomaxwebcam-test-{model[:40]}-{report['date']}.json"


def recent_warnings(log_file: str | os.PathLike[str], since: str = "", limit: int = 25) -> list[str]:
    """Last warnings and errors from the log, from timestamp ``since`` on."""
    try:
        with open(log_file, encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, os.path.getsize(log_file) - 200_000))
            lines = handle.read().splitlines()
    except OSError:
        return []
    chosen = [
        line[:240] for line in lines
        if line[:19] >= since and re.search(r"\b(WARNING|ERROR|CRITICAL)\b", line[:40])
    ]
    return chosen[-limit:]
