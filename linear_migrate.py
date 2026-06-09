#!/usr/bin/env python3
"""
Pivotal Tracker + LiteTracker → Linear Migration Script
========================================================

Multi-team design: each team has its own config folder under teams/
Never edit this script for a new team — just add a new config folder.

Folder structure:
  linear_migrate.py
  teams/
    <team-slug>/
      config.json       ← CSV file paths for this project
  logs/
    <team-slug>/
      migration.log     ← full log (isolated per team)
      progress.json     ← resume checkpoint (isolated per team)
      user_mapping.json ← audit of interactive user mapping

Usage:
  python3 linear_migrate.py --list-projects
  python3 linear_migrate.py --create-project <slug>
  python3 linear_migrate.py --team <slug> --dry-run
  python3 linear_migrate.py --team <slug>
  python3 linear_migrate.py --team <slug> --resume

User mapping:
  - Interactive terminal picker — arrow keys to assign or skip each name
  - Mapped users   → set as assignee via Linear API
  - Skipped users  → kept as plain text in description (no data loss)
  - user_mapping.json audit written to logs/<team>/ after each run
"""

import csv
import json
import os
import sys
import time
import mimetypes
import argparse
import logging
import datetime
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    import subprocess, sys
    print("\n  Installing missing dependency: requests…")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import requests

import threading
import itertools

# ─────────────────────────────────────────────────────────────
# TERMINAL UI
# ─────────────────────────────────────────────────────────────

def _supports_colour() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

CYAN   = "\033[96m"  if _supports_colour() else ""
GREEN  = "\033[92m"  if _supports_colour() else ""
YELLOW = "\033[93m"  if _supports_colour() else ""
RED    = "\033[91m"  if _supports_colour() else ""
GREY   = "\033[90m"  if _supports_colour() else ""
BOLD   = "\033[1m"   if _supports_colour() else ""
RESET  = "\033[0m"   if _supports_colour() else ""

LOGO = f"""{CYAN}{BOLD}
  ██╗     ██╗███╗   ██╗███████╗ █████╗ ██████╗
  ██║     ██║████╗  ██║██╔════╝██╔══██╗██╔══██╗
  ██║     ██║██╔██╗ ██║█████╗  ███████║██████╔╝
  ██║     ██║██║╚██╗██║██╔══╝  ██╔══██║██╔══██╗
  ███████╗██║██║ ╚████║███████╗██║  ██║██║  ██║
  ╚══════╝╚═╝╚═╝  ╚═══╝╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝
{RESET}{GREY}  Pivotal Tracker + LiteTracker → Linear Migration{RESET}
"""

def ui_logo():
    print(LOGO)

def ui_step(label: str, value: str = "", warn: bool = False):
    check = f"{YELLOW}⚠{RESET}" if warn else f"{GREEN}✓{RESET}"
    val   = f" {CYAN}{value}{RESET}" if value else ""
    print(f"  {check} {label}:{val}")

def ui_error_line(label: str, value: str = ""):
    val = f" {RED}{value}{RESET}" if value else ""
    print(f"  {RED}✗{RESET} {label}:{val}")

def ui_section(title: str):
    print(f"\n  {CYAN}{'─' * 42}{RESET}")
    print(f"  {BOLD}{title}{RESET}")
    print(f"  {CYAN}{'─' * 42}{RESET}")

def ui_blank():
    print()


class Spinner:
    FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    def __init__(self, message: str):
        self.message = message
        self._stop   = threading.Event()
        self._thread = threading.Thread(target=self._spin, daemon=True)

    def _spin(self):
        for frame in itertools.cycle(self.FRAMES):
            if self._stop.is_set():
                break
            sys.stdout.write(f"\r  {CYAN}{frame}{RESET} {self.message}   ")
            sys.stdout.flush()
            time.sleep(0.08)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        sys.stdout.write("\r" + " " * (len(self.message) + 12) + "\r")
        sys.stdout.flush()


def ui_summary_box(stories: list, progress: dict, att_dir: str, dry_run: bool):
    already   = len(progress)
    remaining = [s for s in stories if norm_title(s.get("Title","")) not in progress]

    by_type: dict[str, int] = {}
    by_source: dict[str, int] = {}
    att_count = 0
    for s in remaining:
        t = s.get("Type", "unknown").lower()
        by_type[t] = by_type.get(t, 0) + 1
        src = s.get("_source", "unknown")
        by_source[src] = by_source.get(src, 0) + 1
        if s.get("_pivotal_id") and find_attachments(s["_pivotal_id"], att_dir):
            att_count += 1

    ui_section("Import Summary")
    if already:
        print(f"    {GREY}Already imported:{RESET}  {CYAN}{already}{RESET}")
        print()
    for src, count in sorted(by_source.items()):
        label = "Pivotal Tracker" if src == "pivotal" else "LiteTracker"
        print(f"    {GREY}Source — {label}:{RESET}  {CYAN}{count}{RESET}")
    print()
    type_colours = {"bug": RED, "feature": GREEN, "chore": GREY, "release": YELLOW}
    for story_type, count in sorted(by_type.items()):
        colour = type_colours.get(story_type, RESET)
        print(f"    {story_type:<18} {colour}{count}{RESET}")
    print(f"    {GREY}{'─' * 26}{RESET}")
    print(f"    {'Total remaining:':<18} {CYAN}{len(remaining)}{RESET}")
    if att_count:
        print(f"    {'With attachments:':<18} {CYAN}{att_count}{RESET}")
    if dry_run:
        print(f"\n    {YELLOW}Mode: DRY-RUN — nothing will be sent to Linear{RESET}")
    ui_blank()


def ui_confirm(question: str) -> bool:
    """Arrow-key Yes/No prompt. Falls back to y/n input when not a tty."""
    print(f"  {GREEN}?{RESET} {BOLD}{question}{RESET}  {GREY}(Use arrow keys){RESET}")
    options = ["Yes", "No"]

    if not _supports_colour():
        ans = input("  → [Y/n]: ").strip().lower()
        return ans in ("", "y", "yes")

    try:
        import tty, termios
    except ImportError:
        # Windows fallback
        ans = input("  → [Y/n]: ").strip().lower()
        return ans in ("", "y", "yes")

    idx = 0

    CLEAR_LINE = "\033[2K"
    def _render(current_idx):
        for i, opt in enumerate(options):
            prefix = f"{GREEN}❯{RESET} " if i == current_idx else "  "
            colour = GREEN if i == current_idx else RESET
            sys.stdout.write("\r" + CLEAR_LINE + "  " + prefix + colour + opt + RESET + "\r\n")
        sys.stdout.flush()

    fd  = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        _render(idx)
        while True:
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                sys.stdin.read(1)
                arrow = sys.stdin.read(1)
                if arrow == "A":
                    idx = max(0, idx - 1)
                elif arrow == "B":
                    idx = min(len(options) - 1, idx + 1)
            elif ch in ("\r", "\n"):
                break
            elif ch in ("q", "\x03"):
                idx = 1
                break
            sys.stdout.write(f"\033[{len(options)}A")
            _render(idx)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    print()
    return idx == 0


def ui_progress(current: int, total: int, title: str, created: int, failed: int):
    width  = 30
    pct    = current / total if total else 0
    filled = int(width * pct)
    bar    = f"{GREEN}{'█' * filled}{GREY}{'░' * (width - filled)}{RESET}"
    pct_str = f"{int(pct * 100):3d}%"
    status = f"  {GREY}[{bar}{GREY}]{RESET} {pct_str}  {CYAN}{current}/{total}{RESET}"
    counters = f"  created {GREEN}{created}{RESET}  failed {RED}{failed}{RESET}"
    label   = f"  {GREY}{title[:60]}{RESET}"
    sys.stdout.write(f"\r{status}  {label}    ")
    sys.stdout.flush()


# ─────────────────────────────────────────────────────────────
# GLOBAL CONFIG
# ─────────────────────────────────────────────────────────────
LINEAR_API_KEY = os.environ.get("LINEAR_API_KEY", "")

# Always resolve paths relative to where the script lives,
# regardless of which directory the user runs it from.
SCRIPT_DIR = Path(__file__).parent.resolve()

# Rate limiting — Linear allows 1,500 req/hour per API key (leaky bucket)
# That's ~0.41 req/s sustained. We start at 0.4 req/s and let the
# adaptive throttle push faster if headers say we have headroom.
# For temporarily higher limits contact Linear support before large imports.
REQUESTS_PER_SECOND = 0.4   # conservative default: ~1,440 req/hour
ATTACHMENT_RPS      = 0.2   # file uploads count extra, go half speed
MAX_RETRIES         = 6     # max retry attempts on rate limit / server error
RETRY_BASE_DELAY    = 2.0   # seconds for first retry (doubles each attempt)

# ─────────────────────────────────────────────────────────────
# MAPPINGS  (global — same for all teams)
# ─────────────────────────────────────────────────────────────
STATE_MAP = {
    "accepted":    "Done",
    "finished":    "In Review",
    "started":     "In Progress",
    "planned":     "Todo",
    "unstarted":   "Backlog",
    "unscheduled": "Icebox",
    "deleted":     "Cancelled",
    "":            "Backlog",
}

TYPE_LABEL_MAP = {
    "feature": "Feature",
    "bug":     "Bug",
    "chore":   "Chore",
    "release": "Release",
    "epic":    "Epic",
}

PRIORITY_MAP = {
    # Pivotal text → Linear int  (0=none, 1=urgent, 2=high, 3=medium, 4=low)
    "p0 - critical": 1,
    "p1 - high":     2,
    "p2 - medium":   3,
    "p3 - low":      4,
    "none":          0,
    "":              0,
}

# ─────────────────────────────────────────────────────────────
# TEAM CONFIG HELPERS
# ─────────────────────────────────────────────────────────────

def list_teams() -> list[str]:
    """Return all team slugs found under teams/."""
    teams_dir = SCRIPT_DIR / "teams"
    if not teams_dir.is_dir():
        return []
    return sorted(
        d.name for d in teams_dir.iterdir()
        if d.is_dir() and (d / "config.json").exists()
    )


def extract_zips(exports_dir: Path) -> list[str]:
    """
    Find any .zip files directly inside exports_dir and extract them in place.
    Skips ZIPs already extracted (tracked by a .extracted marker file).
    Returns list of extracted zip names for display.
    """
    import zipfile
    extracted = []
    for zip_path in sorted(exports_dir.glob("*.zip")):
        marker = zip_path.with_suffix(".extracted")
        if marker.exists():
            continue
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(exports_dir)
        marker.touch()
        extracted.append(zip_path.name)
    return extracted


def detect_csvs(exports_dir: Path) -> tuple[str, str]:
    """
    Auto-detect Pivotal and LiteTracker CSV files in exports_dir.

    Both exports share most columns — the only reliable distinction is:
      - Pivotal has 'Created at' (lowercase t)
      - LiteTracker has 'Created At' (uppercase A) AND 'Git Branch'
      - Both may have 'Git Branch' depending on export version

    Final fallback: among candidate CSVs, Pivotal is always the larger file
    (more columns: Comment x3, Task x6, Blocker x3, Pull Request x2).
    LiteTracker is the smaller one.
    """
    all_csvs = sorted(exports_dir.glob("*.csv"))
    if not all_csvs:
        raise FileNotFoundError(
            f"No CSV files found in {exports_dir}\n"
            f"Drop your Pivotal and LiteTracker CSV (or ZIP) files there."
        )

    # Filter out project history and other non-story files
    candidates = []
    for csv_path in all_csvs:
        name = csv_path.name.lower()
        if "project_history" in name or "history" in name:
            continue
        try:
            with open(csv_path, newline="", encoding="utf-8-sig") as f:
                header = f.readline()
        except Exception:
            continue
        # Must have 'Current State' to be a story export
        if "current state" in header.lower() or "Current State" in header:
            candidates.append(csv_path)

    if len(candidates) == 0:
        raise FileNotFoundError(
            f"No story CSV files found in {exports_dir}\n"
            f"Files scanned: {[c.name for c in all_csvs]}\n"
            f"Fix: add \'pivotal_csv\' and \'litetracker_csv\' to config.json"
        )

    if len(candidates) == 1:
        raise FileNotFoundError(
            f"Only one story CSV found in {exports_dir}: {candidates[0].name}\n"
            f"Need both a Pivotal and a LiteTracker export.\n"
            f"Fix: add \'pivotal_csv\' and \'litetracker_csv\' to config.json"
        )

    # Definitive detection: check date column capitalisation
    # Pivotal:     "Created at" / "Accepted at"  (lowercase t)
    # LiteTracker: "Created At" / "Accepted At"  (uppercase A)
    # This is reliable regardless of column count, file size, or Git Branch presence.
    import csv as _csv

    def is_pivotal(path):
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                headers = next(_csv.reader(f))
            return "Created at" in headers or "Accepted at" in headers
        except Exception:
            return False

    def is_litetracker(path):
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                headers = next(_csv.reader(f))
            return "Created At" in headers or "Accepted At" in headers
        except Exception:
            return False

    pivotal_candidates_final     = [c for c in candidates if is_pivotal(c)]
    litetracker_candidates_final = [c for c in candidates if is_litetracker(c)]

    if not pivotal_candidates_final:
        raise FileNotFoundError(
            f"Could not identify a Pivotal Tracker CSV in {exports_dir}\n"
            f"Files scanned: {[c.name for c in all_csvs]}\n"
            f"Fix: add \'pivotal_csv\': \'exports/{exports_dir.name}/yourfile.csv\' to config.json"
        )
    if not litetracker_candidates_final:
        raise FileNotFoundError(
            f"Could not identify a LiteTracker CSV in {exports_dir}\n"
            f"Files scanned: {[c.name for c in all_csvs]}\n"
            f"Fix: add \'litetracker_csv\': \'exports/{exports_dir.name}/yourfile.csv\' to config.json"
        )

    # Multiple candidates → pick largest as tiebreaker
    pivotal_csv     = max(pivotal_candidates_final,     key=lambda p: p.stat().st_size)
    litetracker_csv = max(litetracker_candidates_final, key=lambda p: p.stat().st_size)

    log.info(f"Auto-detected Pivotal CSV:     {pivotal_csv.name} ({pivotal_csv.stat().st_size:,} bytes)")
    log.info(f"Auto-detected LiteTracker CSV: {litetracker_csv.name} ({litetracker_csv.stat().st_size:,} bytes)")

    log.info(f"Auto-detected Pivotal CSV:     {pivotal_csv.name} ({pivotal_csv.stat().st_size:,} bytes)")
    log.info(f"Auto-detected LiteTracker CSV: {litetracker_csv.name} ({litetracker_csv.stat().st_size:,} bytes)")

    return str(pivotal_csv), str(litetracker_csv)


def load_team_config(team_slug: str) -> dict:
    """
    Load teams/<team_slug>/config.json.
    Auto-extracts ZIPs and auto-detects CSV files — no manual filename config needed.

    config.json fields (all optional if exports folder is standard):
      pivotal_csv      — override auto-detected Pivotal CSV path
      litetracker_csv  — override auto-detected LiteTracker CSV path
      pivotal_att_dir  — folder containing <story_id>/ attachment subdirs
                         defaults to exports/<slug>/
    """
    config_path = SCRIPT_DIR / "teams" / team_slug / "config.json"
    if not config_path.exists():
        raise FileNotFoundError(
            f"No config found at {config_path}\n"
            f"Run:  python3 linear_migrate.py --create-project {team_slug}  to scaffold it."
        )
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)

    # Default exports dir = exports/<slug>/, always relative to script location
    raw_att_dir = cfg.get("pivotal_att_dir", f"exports/{team_slug}")
    exports_dir = (SCRIPT_DIR / raw_att_dir).resolve()
    cfg["pivotal_att_dir"] = str(exports_dir)

    # Auto-extract ZIPs before scanning for CSVs
    cfg["_extracted_zips"] = extract_zips(exports_dir) if exports_dir.is_dir() else []

    # Auto-detect CSVs if not explicitly set in config
    if "pivotal_csv" not in cfg or "litetracker_csv" not in cfg:
        auto_pivotal, auto_lt = detect_csvs(exports_dir)
        cfg.setdefault("pivotal_csv",     auto_pivotal)
        cfg.setdefault("litetracker_csv", auto_lt)

    return cfg


def make_log_dir(team_slug: str) -> Path:
    log_dir = SCRIPT_DIR / "logs" / team_slug
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def scaffold_team(team_slug: str):
    """
    Create all folders and stub files for a new project:
      teams/<slug>/config.json
      exports/<slug>/
      exports/<slug>/PLACE_FILES_HERE.md
    """
    team_dir    = SCRIPT_DIR / "teams"   / team_slug
    exports_dir = SCRIPT_DIR / "exports" / team_slug
    team_dir.mkdir(parents=True,    exist_ok=True)
    exports_dir.mkdir(parents=True, exist_ok=True)

    config_path = team_dir / "config.json"
    placeholder = exports_dir / "PLACE_FILES_HERE.md"

    # ── config.json ───────────────────────────────────────────
    if not config_path.exists():
        stub = {
            "pivotal_att_dir": f"exports/{team_slug}",
            "_comment": (
                "CSV files are auto-detected from pivotal_att_dir — "
                "no need to set pivotal_csv or litetracker_csv unless filenames are ambiguous. "
                "Override by adding: \"pivotal_csv\": \"path/to/file.csv\""
            ),
        }
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(stub, f, indent=2)
        print(f"  created  {config_path}")
    else:
        print(f"  exists   {config_path}")

    # ── exports/<slug>/ placeholder ───────────────────────────
    if not placeholder.exists():
        placeholder.write_text(
            f"# Drop export files for '{team_slug}' here\n\n"
            "Supported formats: .csv or .zip (auto-extracted)\n\n"
            "Expected structure:\n\n"
            "```\n"
            f"exports/{team_slug}/\n"
            f"  pivotal_export.csv        ← or drop the Pivotal .zip here\n"
            f"  litetracker_export.csv    ← or drop the LiteTracker .zip here\n"
            f"  <story_id>/               ← Pivotal attachment folders (keep as-is)\n"
            f"    screenshot.png\n"
            f"    document.pdf\n"
            "```\n\n"
            f"Then run: python3 linear_migrate.py --dry-run\n",
            encoding="utf-8",
        )
        print(f"  created  {placeholder}")

    print(f"\nScaffolded '{team_slug}'. Next steps:\n")
    print(f"  1. Drop your CSV or ZIP files into:  exports/{team_slug}/")
    print(f"  2. python3 linear_migrate.py --dry-run")
    print(f"  3. python3 linear_migrate.py")
    print()


# ─────────────────────────────────────────────────────────────
# LOGGING  (set up per-team after log_dir is known)
# ─────────────────────────────────────────────────────────────
log = logging.getLogger("linear_migrate")

def setup_logging(log_dir: Path):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    # Remove existing handlers to prevent duplicate log lines
    # when setup_logging is called multiple times (e.g. --resume-all-and-sync)
    log.handlers.clear()

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    log.addHandler(ch)

    fh = logging.FileHandler(log_dir / "migration.log", encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


# ─────────────────────────────────────────────────────────────
# CSV READER — handles duplicate column names
# ─────────────────────────────────────────────────────────────
def read_csv_multi(path: str) -> list[dict]:
    """
    Read a Pivotal/LiteTracker CSV where columns like Comment/Task/Blocker repeat.
    Repeated columns are collected into lists under private keys:
      row["_comments"] = ["text1", "text2"]
      row["_tasks"]    = [("title", "status"), ...]
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        raw = list(csv.reader(f))

    if not raw:
        return []

    headers = raw[0]
    rows    = []

    for raw_row in raw[1:]:
        if not any(raw_row):
            continue
        row_vals       = raw_row + [""] * (len(headers) - len(raw_row))
        record:        dict        = {}
        comment_vals:  list[str]   = []
        task_pairs:    list[tuple] = []
        blocker_pairs: list[tuple] = []
        review_tuples: list[tuple] = []
        owned_vals:    list[str]   = []
        pr_vals:       list[str]   = []
        branch_vals:   list[str]   = []

        i = 0
        while i < len(headers):
            h = headers[i]
            v = row_vals[i] if i < len(row_vals) else ""

            if h == "Comment":
                if v.strip():
                    comment_vals.append(v.strip())
            elif h == "Task":
                status = row_vals[i + 1].strip() if (i + 1) < len(row_vals) else ""
                if v.strip():
                    task_pairs.append((v.strip(), status))
                i += 2
                continue
            elif h == "Task Status":
                i += 1
                continue
            elif h == "Blocker":
                status = row_vals[i + 1].strip() if (i + 1) < len(row_vals) else ""
                if v.strip():
                    blocker_pairs.append((v.strip(), status))
                i += 2
                continue
            elif h == "Blocker Status":
                i += 1
                continue
            elif h == "Review Type":
                r_type     = v.strip()
                r_reviewer = row_vals[i + 1].strip() if (i + 1) < len(row_vals) else ""
                r_status   = row_vals[i + 2].strip() if (i + 2) < len(row_vals) else ""
                if r_type or r_reviewer:
                    review_tuples.append((r_type, r_reviewer, r_status))
                i += 3
                continue
            elif h in ("Reviewer", "Review Status"):
                i += 1
                continue
            elif h == "Owned By":
                if v.strip():
                    owned_vals.append(v.strip())
            elif h == "Pull Request":
                if v.strip():
                    pr_vals.append(v.strip())
            elif h == "Git Branch":
                if v.strip():
                    branch_vals.append(v.strip())
            else:
                record[h] = v.strip()
            i += 1

        # Deduplicate while preserving order
        def dedup(lst):
            seen = set()
            out  = []
            for item in lst:
                key = item if isinstance(item, str) else tuple(item)
                if key not in seen:
                    seen.add(key)
                    out.append(item)
            return out

        record["_comments"]  = dedup(comment_vals)
        record["_tasks"]     = dedup(task_pairs)
        record["_blockers"]  = dedup(blocker_pairs)
        record["_reviews"]   = dedup(review_tuples)
        record["_owners"]    = dedup(owned_vals)
        record["_prs"]       = dedup(pr_vals)
        record["_branches"]  = dedup(branch_vals)
        rows.append(record)

    return rows


# ─────────────────────────────────────────────────────────────
# STORY MERGING
# ─────────────────────────────────────────────────────────────
def norm_title(t: str) -> str:
    return " ".join(t.lower().split())


def merge_stories(pivotal_rows: list[dict], lt_rows: list[dict]) -> list[dict]:
    """
    Merge strategy:
      - Story in BOTH exports         → use Pivotal data (authoritative) + attachments
      - Story ONLY in LiteTracker     → import from LiteTracker
      - Story ONLY in Pivotal         → SKIP (assumed deleted from LiteTracker)
      - Story marked deleted          → skipped later in migrate()

    Rationale: if a ticket existed in Pivotal but was removed from LiteTracker,
    it was intentionally deleted and should not be imported into Linear.
    """
    pivotal_by_title = {norm_title(r["Title"]): r for r in pivotal_rows}
    lt_by_title      = {norm_title(r["Title"]): r for r in lt_rows}
    merged   = []
    skipped_pivotal_only = []

    for title_norm, prow in pivotal_by_title.items():
        if title_norm not in lt_by_title:
            # Only in Pivotal — skip, assumed deleted from LiteTracker
            skipped_pivotal_only.append(prow.get("Title", title_norm))
            continue
        lrow = lt_by_title[title_norm]
        prow["_source"]         = "pivotal"
        prow["_pivotal_id"]     = prow.get("Id", "")
        prow["_litetracker_id"] = lrow.get("Id", "")

        # Merge comments, tasks, blockers and reviews from both exports
        # Pivotal data comes first; LiteTracker additions are appended, deduplicated

        def merge_field(pivotal_list, lt_list):
            """Append LiteTracker items not already in Pivotal list."""
            seen = {tuple(i) if isinstance(i, (list, tuple)) else i.strip()
                    for i in pivotal_list}
            return pivotal_list + [
                i for i in lt_list
                if (tuple(i) if isinstance(i, (list, tuple)) else i.strip()) not in seen
            ]

        prow["_comments"]  = merge_field(prow.get("_comments", []),  lrow.get("_comments", []))
        prow["_tasks"]     = merge_field(prow.get("_tasks", []),      lrow.get("_tasks", []))
        prow["_blockers"]  = merge_field(prow.get("_blockers", []),   lrow.get("_blockers", []))
        prow["_reviews"]   = merge_field(prow.get("_reviews", []),    lrow.get("_reviews", []))

        for field, label in [("_comments","comment"), ("_tasks","task"),
                              ("_blockers","blocker"), ("_reviews","review")]:
            added = len(prow[field]) - len(prow.get(field, []))
        log.debug(f"Merged LiteTracker data into '{prow.get('Title','')[:50]}'")

        merged.append(prow)

    for title_norm, lrow in lt_by_title.items():
        if title_norm not in pivotal_by_title:
            lrow["_source"]         = "litetracker"
            lrow["_pivotal_id"]     = ""
            lrow["_litetracker_id"] = lrow.get("Id", "")
            if "Created At" in lrow and "Created at" not in lrow:
                lrow["Created at"] = lrow["Created At"]
            if "Accepted At" in lrow and "Accepted at" not in lrow:
                lrow["Accepted at"] = lrow["Accepted At"]
            merged.append(lrow)

    lt_only = len(merged) - len([s for s in merged if s.get("_source") == "pivotal"])
    log.info(
        f"Merged: {len(pivotal_by_title)} Pivotal + {len(lt_by_title)} LiteTracker "
        f"→ {len(merged)} to import, {len(skipped_pivotal_only)} Pivotal-only skipped"
    )
    if skipped_pivotal_only:
        log.info(f"Skipped (Pivotal-only, assumed deleted):")
        for title in skipped_pivotal_only[:10]:
            log.info(f"  - {title[:80]}")
        if len(skipped_pivotal_only) > 10:
            log.info(f"  ... and {len(skipped_pivotal_only) - 10} more (see migration.log)")

    return merged, skipped_pivotal_only



# ─────────────────────────────────────────────────────────────
# INTERACTIVE PICKERS
# ─────────────────────────────────────────────────────────────

def ui_arrow_menu(options: list[str], title: str = "") -> int:
    """
    Generic arrow-key menu. Returns selected index.
    Falls back to numbered input when not a tty.
    """
    if title:
        print(f"  {GREEN}?{RESET} {BOLD}{title}{RESET}  {GREY}(↑↓ arrows, Enter to select){RESET}")
    else:
        print(f"  {GREY}Use ↑↓ arrows, Enter to select{RESET}")

    if not _supports_colour():
        for i, opt in enumerate(options):
            print(f"  {i + 1}. {opt}")
        while True:
            try:
                ans = int(input(f"  Enter number [1-{len(options)}]: "))
                if 1 <= ans <= len(options):
                    return ans - 1
            except ValueError:
                pass
        return 0

    try:
        import tty, termios
    except ImportError:
        for i, opt in enumerate(options):
            print(f"  {i + 1}. {opt}")
        ans = input(f"  Enter number [1-{len(options)}]: ")
        return max(0, int(ans) - 1) if ans.isdigit() else 0

    idx = 0
    visible = min(8, len(options))   # max rows shown at once
    offset  = 0                       # scroll offset

    CLEAR_LINE = "\033[2K"   # erase entire line

    def _render(idx, offset):
        lines_written = 0
        for i in range(visible):
            real_i = i + offset
            if real_i >= len(options):
                break
            prefix = f"{GREEN}❯{RESET} " if real_i == idx else "  "
            colour = GREEN if real_i == idx else RESET
            scroll = " ↑" if (i == 0 and offset > 0) else (
                     " ↓" if (i == visible - 1 and offset + visible < len(options)) else "")
            # CLEAR_LINE erases any leftover chars from previous longer lines
            sys.stdout.write("\r" + CLEAR_LINE + "  " + prefix + colour + options[real_i] + RESET + scroll + "\r\n")
            lines_written += 1
        sys.stdout.flush()
        return lines_written

    fd  = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        last_lines = _render(idx, offset)
        while True:
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                sys.stdin.read(1)
                arrow = sys.stdin.read(1)
                if arrow == "A" and idx > 0:
                    idx -= 1
                    if idx < offset:
                        offset -= 1
                elif arrow == "B" and idx < len(options) - 1:
                    idx += 1
                    if idx >= offset + visible:
                        offset += 1
            elif ch in ("\r", "\n"):
                break
            elif ch in ("q", "\x03"):
                idx = 0
                break
            sys.stdout.write(f"\033[{last_lines}A")
            last_lines = _render(idx, offset)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    print()
    return idx



def ui_pick_project(api_key: str) -> str:
    """
    Show all configured teams with their export file status.
    User picks one with arrow keys. Returns team_slug.
    """
    slugs = list_teams()
    if not slugs:
        print(f"  {RED}✗{RESET} No projects configured yet.")
        print(f"  Run: {CYAN}python3 linear_migrate.py --create-project <slug>{RESET}\n")
        sys.exit(1)

    # Build display labels with story counts or missing-file warning
    labels = []
    for slug in slugs:
        try:
            cfg = load_team_config(slug)   # auto-extracts ZIPs
            p_exists = Path(cfg["pivotal_csv"]).exists()
            l_exists = Path(cfg["litetracker_csv"]).exists()
            extracted = cfg.get("_extracted_zips", [])
            zip_note  = f" {GREY}[{len(extracted)} zip extracted]{RESET}" if extracted else ""
            if p_exists and l_exists:
                # Show merged count (what will actually be imported)
                # rather than raw row counts which are misleading
                try:
                    p_rows = read_csv_multi(cfg["pivotal_csv"])
                    l_rows = read_csv_multi(cfg["litetracker_csv"])
                    merged, skipped = merge_stories(p_rows, l_rows)
                    merged = [s for s in merged if s.get("Current State","").lower() != "deleted"]
                    skip_note = f" {YELLOW}·{RESET} {GREY}{len(skipped)} skipped{RESET}" if skipped else ""
                    labels.append(
                        f"{slug}  {GREY}({len(merged)} to import{skip_note}){RESET}{zip_note}"
                    )
                except Exception:
                    p_count = sum(1 for _ in open(cfg["pivotal_csv"], encoding="utf-8-sig")) - 1
                    l_count = sum(1 for _ in open(cfg["litetracker_csv"], encoding="utf-8-sig")) - 1
                    labels.append(
                        f"{slug}  {GREY}({p_count} Pivotal · {l_count} LiteTracker){RESET}{zip_note}"
                    )
            elif not p_exists and not l_exists:
                labels.append(f"{slug}  {YELLOW}⚠ export files not found{RESET}")
            else:
                missing = cfg["pivotal_csv"] if not p_exists else cfg["litetracker_csv"]
                labels.append(f"{slug}  {YELLOW}⚠ missing: {Path(missing).name}{RESET}")
        except Exception:
            labels.append(f"{slug}  {GREY}(config error){RESET}")

    chosen = ui_arrow_menu(labels, title="Select a project to import")
    slug   = slugs[chosen]
    ui_step("Project selected", slug)
    return slug

def fetch_linear_teams(api_key: str) -> list[dict]:
    """Fetch all teams from Linear workspace."""
    headers = {"Authorization": api_key, "Content-Type": "application/json"}
    q = {"query": "{ teams { nodes { id key name } } }"}
    resp = requests.post("https://api.linear.app/graphql", json=q, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        raise RuntimeError(f"Linear API error: {data['errors']}")
    return data["data"]["teams"]["nodes"]


def fetch_linear_members(api_key: str) -> list[dict]:
    """Fetch all active workspace members."""
    headers = {"Authorization": api_key, "Content-Type": "application/json"}
    q = {"query": "{ users(includeArchived: false) { nodes { id name email active } } }"}
    resp = requests.post("https://api.linear.app/graphql", json=q, headers=headers, timeout=15)
    resp.raise_for_status()
    return [m for m in resp.json()["data"]["users"]["nodes"] if m.get("active")]


def ui_pick_team(api_key: str) -> dict:
    """
    Fetch teams from Linear and let the user pick one interactively.
    Returns the chosen team dict {id, key, name}.
    """
    with Spinner("Fetching teams from Linear…"):
        teams = fetch_linear_teams(api_key)

    if not teams:
        print(f"  {RED}✗ No teams found in your Linear workspace.{RESET}")
        sys.exit(1)

    ui_blank()
    labels = [f"{t['name']}  ({t['key']})" for t in teams]
    chosen = ui_arrow_menu(labels, title="Select a Linear team to import into")
    team   = teams[chosen]
    ui_step("Team selected", f"{team['name']} ({team['key']})")
    return team


def ui_map_users(pivotal_names: list[str], api_key: str, log_dir: Path,
                 existing_map: dict) -> dict[str, Optional[str]]:
    """
    Interactive user mapping:
      - Shows each Pivotal/LiteTracker name
      - Offers a searchable list of Linear members + Skip option
      - Returns  { pivotal_name: linear_user_id | None }
    Also writes the audit file to logs/<team>/user_mapping.json.
    """
    with Spinner("Fetching Linear workspace members…"):
        members = fetch_linear_members(api_key)

    if not members:
        print(f"  {YELLOW}⚠ No active members found in Linear workspace.{RESET}")
        return {name: None for name in pivotal_names}

    ui_section("User Mapping")
    print(f"  {GREY}Match each Pivotal name to a Linear member, or skip.{RESET}")
    print(f"  {GREY}Skipped users will be kept as plain text in the issue description.{RESET}")
    ui_blank()

    skip_label    = f"{YELLOW}⊘  Skip (keep as plain text){RESET}"
    # Pad names so emails line up in a clean column
    max_name_len  = max((len(m["name"]) for m in members), default=0)
    member_labels = [
        f"{m['name']:<{max_name_len}}  {GREY}<{m['email']}>{RESET}"
        for m in members
    ]
    menu_options  = [skip_label] + member_labels

    result:      dict[str, Optional[str]] = {}
    mapping_log: dict = {}

    for pivotal_name in pivotal_names:
        # Pre-fill from existing map if already resolved
        if pivotal_name in existing_map and existing_map[pivotal_name] is not None:
            uid  = existing_map[pivotal_name]
            user = next((m for m in members if m["id"] == uid), None)
            if user:
                result[pivotal_name] = uid
                mapping_log[pivotal_name] = {
                    "linearId": uid, "linearName": user["name"],
                    "linearEmail": user["email"], "status": "pre-mapped",
                }
                ui_step(f"{pivotal_name}", f"→ {user['name']} (pre-mapped)")
                continue

        print(f"  {BOLD}{CYAN}{pivotal_name}{RESET}")

        # Try auto-suggesting: name fuzzy match
        suggestion = next(
            (i + 1 for i, m in enumerate(members)
             if pivotal_name.lower() in m["name"].lower()
             or m["name"].lower() in pivotal_name.lower()),
            0   # default to Skip
        )

        chosen = ui_arrow_menu(menu_options, title=f"Map '{pivotal_name}' to")

        if chosen == 0:
            result[pivotal_name] = None
            mapping_log[pivotal_name] = {
                "linearId": None, "linearName": None,
                "linearEmail": None, "note": "Manually skipped",
            }
            print(f"  {GREY}  → skipped{RESET}")
        else:
            member = members[chosen - 1]
            result[pivotal_name] = member["id"]
            mapping_log[pivotal_name] = {
                "linearId":    member["id"],
                "linearName":  member["name"],
                "linearEmail": member["email"],
                "status":      "manually mapped",
            }
            print(f"  {GREEN}  → {member['name']} <{member['email']}>{RESET}")

        ui_blank()

    # Write audit file
    audit_path = log_dir / "user_mapping.json"
    with open(audit_path, "w", encoding="utf-8") as f:
        json.dump({
            "generated":       datetime.datetime.utcnow().isoformat() + "Z",
            "workspace_total": len(members),
            "mapping":         mapping_log,
        }, f, indent=2, ensure_ascii=False)
    log.info(f"User mapping audit → {audit_path}")

    matched = sum(1 for v in result.values() if v)
    ui_step("Users mapped to Linear",      str(matched))
    ui_step("Users skipped (plain text)",  str(len(result) - matched),
            warn=(len(result) - matched) > 0)
    return result

# ─────────────────────────────────────────────────────────────
# LINEAR API CLIENT
# ─────────────────────────────────────────────────────────────
class LinearClient:
    ENDPOINT = "https://api.linear.app/graphql"

    def __init__(self, api_key: str, log_dir: Path, dry_run: bool = False,
                 user_id_map: dict = None):
        """
        user_id_map: pre-resolved { pivotal_name: linear_user_id | None }
                     from the interactive ui_map_users() flow.
        """
        self.api_key      = api_key
        self.log_dir      = log_dir
        self.dry_run      = dry_run
        self.session      = requests.Session()
        self.session.headers.update({
            "Authorization": api_key,
            "Content-Type":  "application/json",
        })
        self._team_id:     Optional[str]            = None
        self._state_map:   dict[str, str]           = {}
        self._label_map:   dict[str, str]           = {}
        self._user_id_map: dict[str, Optional[str]] = user_id_map or {}
        self._req_count    = 0
        self._window_start = time.time()

    # ── Rate limiting ──────────────────────────────────────────
    def _throttle(self, rps: float = REQUESTS_PER_SECOND):
        """Token-bucket throttle. Adjusts pace based on remaining quota headers."""
        self._req_count += 1
        elapsed  = time.time() - self._window_start
        expected = self._req_count / rps
        if expected > elapsed:
            time.sleep(expected - elapsed)

    def _ui_status(self, msg: str, colour: str = ""):
        """Write a status line to terminal — always visible, never hidden by progress bar."""
        colour = colour or YELLOW
        sys.stdout.write(f"\r\n  {colour}{msg}{RESET}\n")
        sys.stdout.flush()

    def _update_rps_from_headers(self, headers: dict):
        """
        Read Linear's rate limit headers and slow down if quota is running low.
        Headers: X-RateLimit-Requests-Remaining, X-RateLimit-Requests-Reset
        """
        remaining   = headers.get("X-RateLimit-Requests-Remaining")
        reset_after = headers.get("X-RateLimit-Requests-Reset")

        if remaining is None:
            return

        try:
            remaining   = int(remaining)
            reset_after = float(reset_after or 3600)
        except (ValueError, TypeError):
            return

        if remaining <= 0:
            wait = max(reset_after, 10)
            mins = int(wait // 60)
            secs = int(wait % 60)
            wait_str = f"{mins}m {secs}s" if mins else f"{secs}s"
            msg = f"⚠ Rate limit exhausted — pausing {wait_str} until quota resets…"
            log.warning(msg)
            self._ui_status(msg)
            # Countdown
            for remaining_s in range(int(wait), 0, -15):
                m, s = divmod(remaining_s, 60)
                sys.stdout.write(f"\r  {YELLOW}⏳ Resuming in {m}m {s:02d}s…{RESET}" + " " * 10)
                sys.stdout.flush()
                time.sleep(min(15, remaining_s))
            sys.stdout.write("\r" + " " * 50 + "\r")
            sys.stdout.flush()

        elif remaining < 50:
            safe_rps = max(remaining / reset_after * 0.8, 0.05)
            msg = f"⚠ Low quota ({remaining} requests left, reset in {int(reset_after)}s) — slowing down…"
            log.warning(msg)
            self._ui_status(msg)
            time.sleep(1.0 / safe_rps - 1.0 / REQUESTS_PER_SECOND)

        elif remaining < 200:
            log.debug(f"Quota low ({remaining} left) — slight slowdown")
            time.sleep(0.5)

    # ── GraphQL with retry ─────────────────────────────────────
    def gql(self, query: str, variables: dict = None,
            rps: float = REQUESTS_PER_SECOND) -> dict:
        self._throttle(rps)
        if self.dry_run and "mutation" in query.lower():
            return {"data": {}}

        last_err = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = self.session.post(
                    self.ENDPOINT,
                    json={"query": query, "variables": variables or {}},
                    timeout=30,
                )

                self._update_rps_from_headers(dict(resp.headers))

                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", RETRY_BASE_DELAY * (2 ** attempt)))
                    msg = f"⚠ Rate limited (429) — retry {attempt+1}/{MAX_RETRIES} in {retry_after:.0f}s…"
                    log.warning(msg)
                    self._ui_status(msg)
                    time.sleep(retry_after)
                    continue

                if resp.status_code >= 500:
                    delay = RETRY_BASE_DELAY * (2 ** attempt)
                    msg = f"⚠ Server error ({resp.status_code}) — retry {attempt+1}/{MAX_RETRIES} in {delay:.0f}s…"
                    log.warning(msg)
                    self._ui_status(msg, RED)
                    time.sleep(delay)
                    continue

                if not resp.ok:
                    try:
                        err_body = resp.json()
                    except Exception:
                        err_body = resp.text
                    raise RuntimeError(
                        f"HTTP {resp.status_code} from Linear:\n{json.dumps(err_body, indent=2)}"
                    )
                data = resp.json()

                errors = data.get("errors", [])
                if errors:
                    codes = [e.get("extensions", {}).get("code", "") for e in errors]
                    if "RATELIMITED" in codes:
                        delay = RETRY_BASE_DELAY * (2 ** attempt)
                        msg = f"⚠ GraphQL rate limited — retry {attempt+1}/{MAX_RETRIES} in {delay:.0f}s…"
                        log.warning(msg)
                        self._ui_status(msg)
                        time.sleep(delay)
                        continue
                    raise RuntimeError(f"GraphQL errors: {json.dumps(errors, indent=2)}")

                return data

            except requests.exceptions.Timeout:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                msg = f"⚠ Timeout — retry {attempt+1}/{MAX_RETRIES} in {delay:.0f}s…"
                log.warning(msg)
                self._ui_status(msg, RED)
                time.sleep(delay)
                last_err = "timeout"
            except requests.exceptions.ConnectionError as e:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                msg = f"⚠ Connection error — retry {attempt+1}/{MAX_RETRIES} in {delay:.0f}s…"
                log.warning(msg)
                self._ui_status(msg, RED)
                time.sleep(delay)
                last_err = str(e)

        raise RuntimeError(f"Failed after {MAX_RETRIES} retries. Last error: {last_err}")

    # ── Bootstrap ──────────────────────────────────────────────
    def bootstrap_by_id(self, team_id: str):
        """Bootstrap using a team ID (from interactive picker)."""
        log.info(f"Fetching Linear team states/labels for {team_id}…")
        q = """
        query($id: String!) {
          team(id: $id) {
            id name
            states { nodes { id name } }
            labels { nodes { id name } }
          }
        }"""
        data = self.gql(q, {"id": team_id})
        team = data["data"]["team"]
        self._team_id   = team["id"]
        self._state_map = {s["name"]: s["id"] for s in team["states"]["nodes"]}
        self._label_map = {l["name"]: l["id"] for l in team["labels"]["nodes"]}

        # Also fetch ALL labels for this team (paginated) —
        # team.labels only returns first page, so paginate to get all
        cursor = None
        while True:
            after_arg = f', after: "{cursor}"' if cursor else ""
            tid = self._team_id
            q2 = f"""
            query {{
              issueLabels(first: 100{after_arg}, filter: {{ team: {{ id: {{ eq: "{tid}" }} }} }}) {{
                nodes {{ id name }}
                pageInfo {{ hasNextPage endCursor }}
              }}
            }}"""
            try:
                data2 = self.gql(q2)
                page  = data2["data"]["issueLabels"]
                for lbl in page["nodes"]:
                    self._label_map[lbl["name"]] = lbl["id"]
                if page["pageInfo"]["hasNextPage"]:
                    cursor = page["pageInfo"]["endCursor"]
                else:
                    break
            except Exception as e:
                log.warning(f"Could not fetch team labels page: {e}")
                break

        log.info(f"Team: '{team['name']}' | States: {len(self._state_map)} | Labels: {len(self._label_map)}")

    # User mapping is handled interactively via ui_map_users() before bootstrap.

    def _resolve_assignee(self, owners: list[str]) -> Optional[str]:
        for name in owners:
            uid = self._user_id_map.get(name)
            if uid:
                return uid
        return None

    def _resolve_state(self, pivotal_state: str) -> Optional[str]:
        linear_name = STATE_MAP.get(pivotal_state.lower(), "Backlog")
        if linear_name in self._state_map:
            return self._state_map[linear_name]
        for name, sid in self._state_map.items():
            if linear_name.lower() in name.lower():
                return sid
        log.warning(f"State '{linear_name}' not found, using first available")
        return next(iter(self._state_map.values())) if self._state_map else None

    def _resolve_workspace_label(self, label_name: str) -> Optional[str]:
        """
        Find or create a WORKSPACE-level label (no team scope).
        Used for type labels: Feature, Bug, Chore, Release.
        Workspace labels can be used by any team without conflicts.
        """
        label_name = label_name.strip()
        if not label_name:
            return None

        if label_name in self._label_map:
            return self._label_map[label_name]

        # Search workspace-wide
        q_search = """
        query($name: String!) {
          issueLabels(filter: { name: { eq: $name } }) {
            nodes { id name team { id } }
          }
        }"""
        try:
            data  = self.gql(q_search, {"name": label_name})
            nodes = data["data"]["issueLabels"]["nodes"]
            if nodes:
                # Prefer workspace-level (no team), then any match
                chosen = next((n for n in nodes if not n.get("team")), nodes[0])
                self._label_map[label_name] = chosen["id"]
                log.debug(f"Found workspace label '{label_name}'")
                return chosen["id"]
        except Exception as e:
            log.warning(f"Workspace label search failed for '{label_name}': {e}")

        # Create as workspace label (omit teamId → workspace scope)
        q_create = """
        mutation($name: String!, $color: String!) {
          issueLabelCreate(input: { name: $name, color: $color }) {
            success issueLabel { id name }
          }
        }"""
        try:
            data  = self.gql(q_create, {"name": label_name, "color": "#6366f1"})
            label = data.get("data", {}).get("issueLabelCreate", {}).get("issueLabel")
            if label:
                self._label_map[label_name] = label["id"]
                log.info(f"Created workspace label '{label_name}'")
                return label["id"]
        except RuntimeError as e:
            log.warning(f"Could not create workspace label '{label_name}': {e}")

        return None

    def _resolve_or_create_label(self, label_name: str) -> Optional[str]:
        """
        Find or create a TEAM-level label for CSV labels (e.g. handover, bots).
        Scoped to the current team to avoid cross-team conflicts.
        """
        label_name = label_name.strip()
        if not label_name or len(label_name) < 2:
            return None

        if label_name in self._label_map:
            return self._label_map[label_name]

        # Search for label on this team
        tid = self._team_id
        q_search = f"""
        query($name: String!) {{
          issueLabels(filter: {{ name: {{ eq: $name }}, team: {{ id: {{ eq: "{tid}" }} }} }}) {{
            nodes {{ id name }}
          }}
        }}"""
        try:
            data  = self.gql(q_search, {"name": label_name})
            nodes = data["data"]["issueLabels"]["nodes"]
            if nodes:
                self._label_map[label_name] = nodes[0]["id"]
                log.debug(f"Found team label '{label_name}'")
                return nodes[0]["id"]
        except Exception as e:
            log.warning(f"Label search failed for '{label_name}': {e}")

        # Create team-level label
        q_create = """
        mutation($teamId: String!, $name: String!, $color: String!) {
          issueLabelCreate(input: { teamId: $teamId, name: $name, color: $color }) {
            success issueLabel { id name }
          }
        }"""
        try:
            data  = self.gql(q_create, {"teamId": self._team_id, "name": label_name, "color": "#6366f1"})
            label = data.get("data", {}).get("issueLabelCreate", {}).get("issueLabel")
            if label:
                self._label_map[label_name] = label["id"]
                log.info(f"Created team label '{label_name}'")
                return label["id"]
        except RuntimeError as e:
            if "duplicate label" in str(e).lower() or "already exists" in str(e).lower():
                return self._resolve_workspace_label(label_name)
            log.warning(f"Could not create label '{label_name}': {e}")

        return None

    # ── Issue creation ─────────────────────────────────────────
    def create_issue(self, story: dict) -> Optional[str]:
        title       = story.get("Title", "(no title)")
        description = self._build_description(story)
        state_id    = self._resolve_state(story.get("Current State", ""))
        priority    = PRIORITY_MAP.get(story.get("Priority", "").lower(), 0)
        estimate    = story.get("Estimate", "").strip()
        assignee_id = self._resolve_assignee(story.get("_owners", []))

        label_ids = []
        type_label = TYPE_LABEL_MAP.get(story.get("Type", "").lower())
        if type_label:
            lid = self._resolve_workspace_label(type_label)
            if lid:
                label_ids.append(lid)
        for lbl in story.get("Labels", "").split(","):
            lbl = lbl.strip()
            # Skip empty, whitespace-only, or suspiciously short labels
            if lbl and len(lbl) >= 2:
                lid = self._resolve_or_create_label(lbl)
                if lid:
                    label_ids.append(lid)

        variables: dict = {
            "teamId":      self._team_id,
            "title":       title,
            "description": description,
            "stateId":     state_id,
            "priority":    priority,
            "labelIds":    label_ids,
        }
        if estimate.isdigit():
            variables["estimate"] = int(estimate)
        if assignee_id:
            variables["assigneeId"] = assignee_id

        q = """
        mutation($teamId: String!, $title: String!, $description: String,
                 $stateId: String, $priority: Int, $labelIds: [String!],
                 $estimate: Int, $assigneeId: String) {
          issueCreate(input: {
            teamId: $teamId  title: $title  description: $description
            stateId: $stateId  priority: $priority  labelIds: $labelIds
            estimate: $estimate  assigneeId: $assigneeId
          }) {
            success
            issue { id identifier url }
          }
        }"""

        if self.dry_run:
            assignee_note = f" assignee={assignee_id}" if assignee_id else " no-assignee"
            log.info(f"[DRY-RUN] {title[:60]}{assignee_note}")
            return f"dry-run-{abs(hash(title))}"

        data  = self.gql(q, variables)
        issue = data.get("data", {}).get("issueCreate", {}).get("issue")
        if issue:
            log.info(f"Created {issue['identifier']}: {title[:55]}")
            return issue["id"]
        log.error(f"Failed: {title[:55]}")
        return None

    def _build_description(self, story: dict) -> str:
        parts    = []
        owners   = story.get("_owners", [])
        prs      = story.get("_prs", [])
        branches = story.get("_branches", [])

        meta = [f"*Imported from: {story.get('_source', 'unknown')}*"]
        if story.get("_pivotal_id"):     meta.append(f"Pivotal ID: `{story['_pivotal_id']}`")
        if story.get("_litetracker_id"): meta.append(f"LiteTracker ID: `{story['_litetracker_id']}`")
        if story.get("Iteration"):       meta.append(f"Iteration: {story['Iteration']}")
        created  = story.get("Created at",  story.get("Created At",  ""))
        accepted = story.get("Accepted at", story.get("Accepted At", ""))
        if created:                      meta.append(f"Created: {created}")
        if accepted:                     meta.append(f"Accepted: {accepted}")
        if story.get("Deadline"):        meta.append(f"Deadline: {story['Deadline']}")
        if story.get("Requested By"):    meta.append(f"Requested by: {story['Requested By']}")

        if owners:
            parts_owner = []
            for name in owners:
                tag = "*(assigned)*" if self._user_id_map.get(name) else "*(not in Linear)*"
                parts_owner.append(f"{name} {tag}")
            meta.append(f"Owned by: {', '.join(parts_owner)}")

        parts.append("\n".join(meta))

        desc = story.get("Description", "").strip()
        if desc:
            parts.append("---\n" + desc)

        tasks = story.get("_tasks", [])
        if tasks:
            lines = ["**Tasks:**"]
            for title, status in tasks:
                check = "x" if status.lower() in ("completed", "done", "true", "1") else " "
                lines.append(f"- [{check}] {title}")
            parts.append("\n".join(lines))

        blockers = story.get("_blockers", [])
        if blockers:
            lines = ["**Blockers:**"]
            for blocker, status in blockers:
                lines.append(f"- {blocker} *(status: {status or 'unknown'})*")
            parts.append("\n".join(lines))

        reviews = story.get("_reviews", [])
        if reviews:
            lines = ["**Reviews:**"]
            status_icon = {"pass": "✅", "in_review": "🔄", "revise": "🔁", "unstarted": "⬜"}
            for r_type, reviewer, r_status in reviews:
                icon = status_icon.get(r_status.lower(), "·")
                parts_r = [icon]
                if r_type:     parts_r.append(f"**{r_type}**")
                if reviewer:   parts_r.append(reviewer)
                if r_status:   parts_r.append(f"*({r_status})*")
                lines.append("- " + "  ".join(parts_r))
            parts.append("\n".join(lines))

        if prs:
            parts.append("**Pull Requests:**\n" + "\n".join(f"- {pr}" for pr in prs))
        if branches:
            parts.append("**Git Branches:**\n" + "\n".join(f"- `{b}`" for b in branches))

        return "\n\n".join(parts)

    # ── Comments ───────────────────────────────────────────────
    def add_comments(self, issue_id: str, comments: list[str]):
        q = """
        mutation($issueId: String!, $body: String!) {
          commentCreate(input: { issueId: $issueId, body: $body }) { success }
        }"""
        for comment in comments:
            if not comment.strip():
                continue
            if self.dry_run:
                log.info(f"[DRY-RUN] comment on {issue_id}: {comment[:40]}…")
                continue
            try:
                self.gql(q, {"issueId": issue_id, "body": comment})
            except RuntimeError as e:
                if "Entity not found" in str(e) or "not find referenced" in str(e):
                    log.warning(f"Issue {issue_id} not found in Linear — skipping comments (may have been deleted)")
                    return   # skip remaining comments for this issue
                raise

    # ── Attachments ────────────────────────────────────────────
    def upload_and_attach(self, issue_id: str, file_path: Path):
        if self.dry_run:
            log.info(f"[DRY-RUN] upload {file_path.name} → {issue_id}")
            return

        mime, _ = mimetypes.guess_type(str(file_path))
        mime     = mime or "application/octet-stream"
        size     = file_path.stat().st_size

        # Strip Pivotal attachment ID prefix from LiteTracker filenames
        # New LT format: "183981232-Screenshot 2022-12-07.png" → "Screenshot 2022-12-07.png"
        import re as _re
        display_name = _re.sub(r"^\d+-", "", file_path.name)

        q = """
        mutation($filename: String!, $contentType: String!, $size: Int!) {
          fileUpload(filename: $filename, contentType: $contentType, size: $size) {
            uploadFile { uploadUrl assetUrl headers { key value } }
          }
        }"""
        data = self.gql(
            q, {"filename": display_name, "contentType": mime, "size": size},
            rps=ATTACHMENT_RPS,
        )
        info = data.get("data", {}).get("fileUpload", {}).get("uploadFile", {})
        if not info:
            log.error(f"No upload URL for {file_path.name}")
            return

        # Build headers from Linear's response — always include Content-Type
        headers = {h["key"]: h["value"] for h in info.get("headers", [])}
        headers["Content-Type"] = mime

        self._throttle(ATTACHMENT_RPS)
        with open(file_path, "rb") as fh:
            file_data = fh.read()

        log.info(f"Uploading {display_name} ({len(file_data):,} bytes)…")
        try:
            put = requests.put(
                info["uploadUrl"],
                data=file_data,
                headers=headers,
                timeout=30,   # 30s is plenty — fail fast and log clearly
            )
        except requests.exceptions.Timeout:
            log.error(f"S3 upload timed out for {file_path.name} — skipping")
            return
        except requests.exceptions.ConnectionError as e:
            log.error(f"S3 connection error for {file_path.name}: {e} — skipping")
            return

        if put.status_code not in (200, 204):
            log.error(
                f"S3 upload failed ({put.status_code}) for {file_path.name}\n"
                f"  Response: {put.text[:300]}"
            )
            return

        q2 = """
        mutation($issueId: String!, $url: String!, $title: String!) {
          attachmentCreate(input: { issueId: $issueId, url: $url, title: $title }) {
            success attachment { id }
          }
        }"""
        self.gql(q2, {"issueId": issue_id, "url": info["assetUrl"],
                      "title": display_name}, rps=ATTACHMENT_RPS)
        log.info(f"Attached {display_name} → {issue_id}")


# ─────────────────────────────────────────────────────────────
# ATTACHMENT DISCOVERY
# ─────────────────────────────────────────────────────────────
def find_attachments(pivotal_id: str, att_dir: str,
                     litetracker_id: str = "") -> list[Path]:
    """
    Find attachment files for a story. Checks:
      - <att_dir>/<pivotal_id>/       — Pivotal export format
      - <att_dir>/<litetracker_id>/   — new LiteTracker export format
    Deduplicates by filename.
    """
    found = []
    base  = Path(att_dir)
    for folder_id in filter(None, [pivotal_id, litetracker_id]):
        folder = base / folder_id
        if folder.is_dir():
            found.extend(f for f in folder.rglob("*") if f.is_file())
    import re as _re
    seen = set()
    deduped = []
    for f in found:
        # Strip numeric prefix (LiteTracker format: "183981232-filename.png")
        # so we deduplicate "screenshot.png" and "183981232-screenshot.png" as the same file
        clean_name = _re.sub(r"^\d+-", "", f.name)
        if clean_name not in seen:
            seen.add(clean_name)
            deduped.append(f)
    return deduped



# ─────────────────────────────────────────────────────────────
# PROGRESS / RESUME  (scoped per team via log_dir)
# ─────────────────────────────────────────────────────────────
def load_progress(log_dir: Path) -> dict:
    p = log_dir / "progress.json"
    return json.load(open(p)) if p.exists() else {}

def save_progress(log_dir: Path, progress: dict):
    with open(log_dir / "progress.json", "w") as f:
        json.dump(progress, f, indent=2)


# ─────────────────────────────────────────────────────────────
# MAIN MIGRATION
# ─────────────────────────────────────────────────────────────
def migrate(api_key: str, dry_run: bool, resume: bool, _team_slug_override: str = "", _team_id_override: str = "", _user_id_map_override: dict = None, _auto_confirm: bool = False):
    # ── Header ────────────────────────────────────────────────
    ui_logo()

    if dry_run:
        ui_step("Mode", "DRY-RUN — nothing will be sent to Linear", warn=True)
    if resume:
        ui_step("Resume", "on — already-imported stories will be skipped")
    if dry_run or resume:
        ui_blank()

    # ── Step 1: Pick project (export folder) ──────────────────
    if _team_slug_override:
        team_slug = _team_slug_override
        ui_step("Project", team_slug)
        ui_blank()
    else:
        team_slug = ui_pick_project(api_key)
        ui_blank()

    # ── Load config for chosen project ────────────────────────
    cfg     = load_team_config(team_slug)
    log_dir = make_log_dir(team_slug)
    setup_logging(log_dir)

    for z in cfg.get("_extracted_zips", []):
        ui_step("Extracted", z)
    ui_step("Pivotal CSV",     Path(cfg["pivotal_csv"]).name)
    ui_step("LiteTracker CSV", Path(cfg["litetracker_csv"]).name)
    ui_step("Attachments dir", cfg["pivotal_att_dir"])
    ui_blank()

    # ── Step 2: Pick Linear team ───────────────────────────────
    if _team_id_override:
        chosen_team = {"id": _team_id_override, "key": "", "name": ""}
        ui_step("Linear team", "pre-configured")
        ui_blank()
    else:
        chosen_team = ui_pick_team(api_key)
        ui_blank()

    # ── Step 2: Load & merge stories ──────────────────────────
    with Spinner("Reading and merging export files…"):
        pivotal_rows  = read_csv_multi(cfg["pivotal_csv"])
        lt_rows       = read_csv_multi(cfg["litetracker_csv"])
        stories, skipped_pivotal_only = merge_stories(pivotal_rows, lt_rows)
        before        = len(stories)
        stories       = [s for s in stories if s.get("Current State","").lower() != "deleted"]
        deleted_count = before - len(stories)

    ui_step("Pivotal stories",      str(len(pivotal_rows)))
    ui_step("LiteTracker stories",  str(len(lt_rows)))
    ui_step("Merged total",         str(len(stories)))
    if skipped_pivotal_only:
        ui_step("Pivotal-only skipped (assumed deleted)", str(len(skipped_pivotal_only)), warn=True)
    if deleted_count:
        ui_step("Deleted (skipped)", str(deleted_count), warn=True)
    ui_blank()

    # ── Step 3: Interactive user mapping ──────────────────────
    # Collect owners from ALL stories (merged + LiteTracker-only)
    # Also pull directly from raw rows to catch any owners on skipped stories
    all_owners = sorted({
        name.strip()
        for source in [stories, pivotal_rows, lt_rows]
        for story in source
        for name in story.get("_owners", [])
        if name.strip()
    })

    # Load saved mapping from previous run (for --resume)
    existing_user_map: dict = {}
    audit_path = log_dir / "user_mapping.json"
    if resume and audit_path.exists():
        with open(audit_path) as f:
            saved = json.load(f)
        for name, info in saved.get("mapping", {}).items():
            existing_user_map[name] = info.get("linearId")

    if _user_id_map_override is not None:
        user_id_map = _user_id_map_override
        ui_step("User mapping", "pre-configured")
        ui_blank()
    elif all_owners:
        if existing_user_map and resume:
            ui_section("User Mapping")
            print(f"  {GREY}A user mapping already exists from a previous run.{RESET}")
            ui_blank()
            if ui_confirm("Re-map users? (No = reuse previous mapping)"):
                user_id_map = ui_map_users(all_owners, api_key, log_dir, {})
            else:
                user_id_map = existing_user_map
                ui_step("User mapping", "reusing previous mapping")
        else:
            user_id_map = ui_map_users(all_owners, api_key, log_dir, existing_user_map)
    else:
        user_id_map = {}
        ui_step("User mapping", "no assignees found in export")
    ui_blank()

    # ── Step 4: Bootstrap Linear client ───────────────────────
    client = LinearClient(
        api_key     = api_key,
        log_dir     = log_dir,
        dry_run     = dry_run,
        user_id_map = user_id_map,
    )

    with Spinner("Loading team states and labels from Linear…"):
        client.bootstrap_by_id(chosen_team["id"])

    ui_step("Linear connection", "OK")
    ui_step("States loaded",     str(len(client._state_map)))
    ui_step("Labels loaded",     str(len(client._label_map)))
    ui_blank()

    # ── Step 5: Import summary + confirm ──────────────────────
    progress = load_progress(log_dir) if resume else {}
    ui_summary_box(stories, progress, cfg["pivotal_att_dir"], dry_run)

    if not _auto_confirm:
        if not ui_confirm("Proceed with import?"):
            print(f"\n  {YELLOW}Import cancelled.{RESET}\n")
            sys.exit(0)
    else:
        print(f"  {GREY}Auto-confirmed — running unattended{RESET}\n")

    ui_blank()

    # ── Step 6: Import loop ───────────────────────────────────
    remaining = [s for s in stories if norm_title(s.get("Title","")) not in progress]
    total     = len(remaining)
    created = failed = 0

    # Heartbeat — prints every 30s so you always know the script is alive
    _current_activity = ["starting…"]
    _heartbeat_stop   = threading.Event()
    def _heartbeat():
        import time as _t
        last = _t.time()
        while not _heartbeat_stop.is_set():
            _t.sleep(1)
            if _t.time() - last >= 30:
                sys.stdout.write(
                    f"\r\n  {GREY}♥ still running — {_current_activity[0]}{RESET}\n"
                )
                sys.stdout.flush()
                last = _t.time()
    threading.Thread(target=_heartbeat, daemon=True).start()

    for i, story in enumerate(remaining, 1):
        title      = story.get("Title", "(no title)")
        title_norm = norm_title(title)
        _current_activity[0] = f"{i}/{total} {title[:50]}"

        ui_progress(i, total, title, created, failed)
        log.info(f"[{i}/{total}] Importing: {title[:70]}")

        issue_id = client.create_issue(story)
        if not issue_id:
            log.error(f"FAILED: {title[:70]}")
            failed += 1
            # Track failed titles so --retry-failed can find them
            progress.setdefault("_failed", [])
            if title_norm not in progress["_failed"]:
                progress["_failed"].append(title_norm)
            save_progress(log_dir, progress)
            continue

        client.add_comments(issue_id, story.get("_comments", []))

        pivotal_id = story.get("_pivotal_id", "")
        if pivotal_id:
            for att in find_attachments(pivotal_id, cfg["pivotal_att_dir"]):
                try:
                    client.upload_and_attach(issue_id, att)
                except Exception as e:
                    log.error(f"Attachment error {att.name}: {e}")

        progress[title_norm] = {
            "issue_id":       issue_id,
            "source":         story.get("_source"),
            "pivotal_id":     pivotal_id,
            "litetracker_id": story.get("_litetracker_id", ""),
        }
        save_progress(log_dir, progress)
        created += 1

    _heartbeat_stop.set()
    sys.stdout.write("\r" + " " * 80 + "\r")
    sys.stdout.flush()

    # ── Step 7: Final summary ─────────────────────────────────
    ui_section("Complete!")
    ui_blank()
    ui_step("Created", str(created))
    already_done = len(progress) - created
    if already_done > 0 and resume:
        ui_step("Skipped (already imported)", str(already_done))
    if failed:
        ui_error_line("Failed", str(failed))
    ui_step("Log", str(log_dir / "migration.log"))
    ui_blank()
    if dry_run:
        print(f"  {YELLOW}⚠ DRY-RUN — nothing was sent to Linear.{RESET}\n")
    else:
        print(f"  {GREEN}✓ Done!{RESET} Check Linear for your imported issues.\n")




def repair_progress(team_slug: str):
    """
    Fix progress.json where pivotal_id and litetracker_id were swapped
    due to incorrect CSV auto-detection. Swaps them back by checking
    which ID matches an attachment folder.
    """
    cfg     = load_team_config(team_slug)
    log_dir = make_log_dir(team_slug)
    progress = load_progress(log_dir)

    if not progress:
        print(f"  {YELLOW}No progress.json found for '{team_slug}'.{RESET}")
        return

    att_dir  = Path(cfg["pivotal_att_dir"])
    att_ids  = {d.name for d in att_dir.iterdir() if d.is_dir()} if att_dir.is_dir() else set()

    fixed = 0
    for title, info in progress.items():
        pid = info.get("pivotal_id", "")
        lid = info.get("litetracker_id", "")
        # If litetracker_id matches an attachment folder but pivotal_id doesn't
        # → they were swapped
        if lid and lid in att_ids and (not pid or pid not in att_ids):
            info["pivotal_id"]     = lid
            info["litetracker_id"] = pid
            fixed += 1

    if fixed:
        save_progress(log_dir, progress)
        print(f"  {GREEN}✓{RESET} Fixed {fixed} swapped IDs in progress.json")
    else:
        print(f"  {GREY}No swapped IDs found — progress.json looks correct.{RESET}")


# ─────────────────────────────────────────────────────────────
# SYNC MODE — update existing Linear issues from LiteTracker
# ─────────────────────────────────────────────────────────────
def migrate_sync(api_key: str, dry_run: bool, _team_slug_override: str = "", _team_id_override: str = "", _user_id_map_override: dict = None, _auto_confirm: bool = False):
    """
    Sync mode: update already-imported Linear issues from the latest LiteTracker export.
    Only touches tickets that have a litetracker_id — Pivotal-only tickets are never touched.

    What gets updated:
      - Current State
      - Priority
      - Description (rebuilt from latest LiteTracker data)
      - Labels (new labels added, existing kept)
      - Comments (new comments posted, existing not duplicated)
    """
    ui_logo()
    ui_step("Mode", "SYNC — update existing issues from LiteTracker")
    if dry_run:
        ui_step("Dry run", "on — nothing will be changed in Linear", warn=True)
    ui_blank()

    # ── Pick project ──────────────────────────────────────────
    if _team_slug_override:
        team_slug = _team_slug_override
        ui_step("Project", team_slug)
        ui_blank()
    else:
        team_slug = ui_pick_project(api_key)
        ui_blank()

    cfg     = load_team_config(team_slug)
    log_dir = make_log_dir(team_slug)
    setup_logging(log_dir)

    progress = load_progress(log_dir)
    if not progress:
        print(f"  {RED}✗{RESET} No progress.json found for '{team_slug}'.")
        print(f"  Run a full import first.\n")
        sys.exit(1)

    # ── Load fresh LiteTracker export ─────────────────────────
    with Spinner("Reading LiteTracker export…"):
        lt_rows = read_csv_multi(cfg["litetracker_csv"])

    lt_by_title = {norm_title(r["Title"]): r for r in lt_rows}
    ui_step("LiteTracker stories", str(len(lt_rows)))
    ui_blank()

    # ── Pick Linear team ──────────────────────────────────────
    if _team_id_override:
        chosen_team = {"id": _team_id_override, "key": "", "name": ""}
        ui_step("Linear team", "pre-configured")
        ui_blank()
    else:
        chosen_team = ui_pick_team(api_key)
        ui_blank()

    # ── Bootstrap ─────────────────────────────────────────────
    existing_user_map: dict = {}
    if _user_id_map_override is not None:
        existing_user_map = _user_id_map_override
    else:
        audit_path = log_dir / "user_mapping.json"
        if audit_path.exists():
            with open(audit_path) as f:
                saved = json.load(f)
            for name, info in saved.get("mapping", {}).items():
                existing_user_map[name] = info.get("linearId")

    client = LinearClient(
        api_key     = api_key,
        log_dir     = log_dir,
        dry_run     = dry_run,
        user_id_map = existing_user_map,
    )
    with Spinner("Loading team states and labels from Linear…"):
        client.bootstrap_by_id(chosen_team["id"])
    ui_step("States loaded", str(len(client._state_map)))
    ui_step("Labels loaded", str(len(client._label_map)))
    ui_blank()

    # ── Build sync candidates ─────────────────────────────────
    candidates = []
    for title_norm, info in progress.items():
        lt_id    = info.get("litetracker_id", "")
        issue_id = info.get("issue_id", "")
        if not lt_id or not issue_id or issue_id.startswith("dry-run-"):
            continue
        lt_row = lt_by_title.get(title_norm)
        if lt_row:
            candidates.append((title_norm, issue_id, lt_row, info))

    if not candidates:
        print(f"  {YELLOW}No LiteTracker stories found to sync.{RESET}\n")
        sys.exit(0)

    ui_step("Checking", f"{len(candidates)} LiteTracker tickets against Linear…")
    ui_blank()

    # ── Fetch current state of Linear issues ──────────────────
    with Spinner("Fetching current issue data from Linear…"):
        issue_ids = [issue_id for _, issue_id, _, _ in candidates]
        linear_current: dict[str, dict] = {}

        for i in range(0, len(issue_ids), 50):
            batch   = issue_ids[i:i+50]
            ids_str = '", "'.join(batch)
            q = f"""
            query {{
              issues(filter: {{ id: {{ in: ["{ids_str}"] }} }}) {{
                nodes {{
                  id
                  description
                  state {{ id name }}
                  priority
                  assignee {{ id }}
                  labels {{ nodes {{ id }} }}
                  comments {{ nodes {{ body }} }}
                }}
              }}
            }}"""
            try:
                data = client.gql(q)
                for node in data["data"]["issues"]["nodes"]:
                    linear_current[node["id"]] = {
                        "stateId":     node["state"]["id"] if node.get("state") else None,
                        "stateName":   node["state"]["name"] if node.get("state") else None,
                        "priority":    node.get("priority", 0),
                        "assigneeId":  node["assignee"]["id"] if node.get("assignee") else None,
                        "labelIds":    {l["id"] for l in node.get("labels", {}).get("nodes", [])},
                        "commentBodies": {c["body"] for c in node.get("comments", {}).get("nodes", [])},
                    }
            except Exception as e:
                log.warning(f"Could not fetch batch: {e}")

    ui_step("Fetched", f"{len(linear_current)} issues")

    # ── Pre-filter: skip tickets where nothing could have changed ──
    # If state, priority and labels all match → skip entirely
    # This drastically cuts API calls for large projects
    def needs_sync(title_norm, issue_id, lt_row, info) -> bool:
        current = linear_current.get(issue_id, {})
        if not current:
            return True  # unknown — check it

        # Skip if already Done in Linear
        if (current.get("stateName") or "").lower() == "done":
            # Could still have new comments
            existing_bodies = current.get("commentBodies", set())
            new_comments = [c for c in lt_row.get("_comments", [])
                           if c.strip() and c.strip() not in existing_bodies]
            return bool(new_comments)

        # Check state
        lt_state        = lt_row.get("Current State", "").lower()
        target_state_id = client._resolve_state(lt_state)
        if target_state_id and target_state_id != current.get("stateId"):
            return True

        # Check priority
        if PRIORITY_MAP.get(lt_row.get("Priority", "").lower(), 0) != current.get("priority", 0):
            return True

        # Check new comments
        existing_bodies = current.get("commentBodies", set())
        new_comments = [c for c in lt_row.get("_comments", [])
                       if c.strip() and c.strip() not in existing_bodies]
        if new_comments:
            return True

        return False

    candidates = [(t, i, r, info) for t, i, r, info in candidates
                  if needs_sync(t, i, r, info)]

    skipped_unchanged = len(linear_current) - len(candidates)

    ui_section("Sync Summary")
    print(f"    Checked:          {CYAN}{len(linear_current)}{RESET}")
    if skipped_unchanged:
        print(f"    No changes:       {GREY}{skipped_unchanged}{RESET}")
    print(f"    Will update:      {CYAN}{len(candidates)}{RESET}")
    if dry_run:
        print(f"\n    {YELLOW}DRY-RUN — nothing will be changed{RESET}")
    ui_blank()

    if not candidates:
        print(f"  {GREEN}✓ Everything is up to date — nothing to sync.{RESET}\n")
        sys.exit(0)

    if not _auto_confirm:
        if not ui_confirm("Proceed with sync?"):
            print(f"\n  {YELLOW}Cancelled.{RESET}\n")
            sys.exit(0)
    else:
        print(f"  {GREY}Auto-confirmed — running unattended{RESET}\n")

    ui_blank()

    # ── Sync loop ─────────────────────────────────────────────
    updated = unchanged = failed = 0
    total   = len(candidates)

    for i, (title_norm, issue_id, lt_row, info) in enumerate(candidates, 1):
        ui_progress(i, total, title_norm[:55], updated, failed)
        current  = linear_current.get(issue_id, {})
        updates: dict = {}
        changes: list[str] = []

        # Enrich lt_row with correct source metadata
        lt_row["_source"]         = "litetracker"
        lt_row["_litetracker_id"] = info.get("litetracker_id", "")
        lt_row["_pivotal_id"]     = info.get("pivotal_id", "")
        lt_row.setdefault("_comments", [])
        lt_row.setdefault("_tasks",    [])
        lt_row.setdefault("_blockers", [])
        lt_row.setdefault("_reviews",  [])
        lt_row.setdefault("_owners",   [])
        lt_row.setdefault("_prs",      [])
        lt_row.setdefault("_branches", [])

        # ── State ────────────────────────────────────────────
        # Only sync state if it moves forward in the workflow.
        # Never revert manual changes (triage, reordering, custom states).
        # State progression: Icebox < Backlog < Todo < In Progress < In Review < Done
        STATE_PRIORITY = {
            "icebox":      0,
            "backlog":     1,
            "todo":        2,
            "in progress": 3,
            "in review":   4,
            "done":        5,
            "cancelled":   5,
        }
        lt_state           = lt_row.get("Current State", "").lower()
        target_state_name  = STATE_MAP.get(lt_state, "").lower()
        target_state_id    = client._resolve_state(lt_state)
        current_state_name = (current.get("stateName") or "").lower()

        current_priority = STATE_PRIORITY.get(current_state_name, -1)
        target_priority  = STATE_PRIORITY.get(target_state_name, -1)

        # States we manage — any other state was set manually in Linear, don't touch
        our_state_names = {s.lower() for s in STATE_MAP.values() if s != "Cancelled"}

        if (target_state_id
                and target_state_id != current.get("stateId")
                and current_state_name in our_state_names   # we set this state, safe to update
                and target_priority > current_priority):     # only move forward
            updates["stateId"] = target_state_id
            changes.append(f"state → {STATE_MAP.get(lt_state, lt_state)}")

        # ── Priority ─────────────────────────────────────────
        target_priority = PRIORITY_MAP.get(lt_row.get("Priority", "").lower(), 0)
        if target_priority != current.get("priority", 0):
            updates["priority"] = target_priority
            changes.append(f"priority → {target_priority}")

        # ── Description ──────────────────────────────────────
        # Only update if tasks, blockers, reviews or description body changed.
        # Never touch the metadata header (Pivotal ID, dates, etc.) —
        # those are set at import time and rebuilding from LiteTracker alone
        # would lose Pivotal history.

        def extract_content_sections(desc: str) -> str:
            """Extract everything after the metadata header (after ---)."""
            if "---" in desc:
                return desc[desc.index("---") + 3:].strip()
            return desc.strip()

        new_desc             = client._build_description(lt_row)
        new_content          = extract_content_sections(new_desc)
        current_content      = extract_content_sections(current.get("description") or "")

        if new_content != current_content:
            # Preserve the original metadata header, update only content
            current_desc = current.get("description") or ""
            if "---" in current_desc:
                header = current_desc[:current_desc.index("---") + 3]
                updates["description"] = header + "\n" + new_content
            else:
                updates["description"] = new_desc
            changes.append("content updated (tasks/blockers/reviews)")

        # ── Labels ───────────────────────────────────────────
        # Resolve all type label IDs (Feature, Bug, Chore, Release, Epic)
        all_type_label_ids = set()
        for tl in TYPE_LABEL_MAP.values():
            lid = client._label_map.get(tl)
            if lid:
                all_type_label_ids.add(lid)

        new_label_ids = set()
        type_label = TYPE_LABEL_MAP.get(lt_row.get("Type", "").lower())
        new_type_lid = None
        if type_label:
            new_type_lid = client._resolve_workspace_label(type_label)
            if new_type_lid:
                new_label_ids.add(new_type_lid)

        for lbl in lt_row.get("Labels", "").split(","):
            lbl = lbl.strip()
            if lbl and len(lbl) >= 2:
                lid = client._resolve_or_create_label(lbl)
                if lid:
                    new_label_ids.add(lid)

        current_label_ids = current.get("labelIds", set())

        # Check if type label actually changed
        current_type_lids = current_label_ids & all_type_label_ids
        type_changed = new_type_lid and current_type_lids != {new_type_lid}

        # Check if any non-type labels are missing
        non_type_labels  = current_label_ids - all_type_label_ids
        csv_label_ids    = new_label_ids - ({new_type_lid} if new_type_lid else set())
        missing_csv      = csv_label_ids - non_type_labels

        if type_changed or missing_csv:
            # Only swap the type label; keep all other labels intact
            if type_changed:
                final_label_ids = (non_type_labels | csv_label_ids | {new_type_lid}
                                   if new_type_lid else non_type_labels | csv_label_ids)
            else:
                final_label_ids = current_label_ids | missing_csv
            updates["labelIds"] = list(final_label_ids)
            if type_changed:
                old_type = next((k for k, v in TYPE_LABEL_MAP.items()
                                 if client._label_map.get(v) in current_type_lids), "?")
                changes.append(f"type label {old_type} → {lt_row.get('Type', '?')}")
            if missing_csv:
                changes.append(f"{len(missing_csv)} label(s) added")

        # ── Apply issue updates ───────────────────────────────
        if updates:
            if dry_run:
                log.info(f"[DRY-RUN] {issue_id}: {changes}")
                updated += 1
            else:
                q_update = """
                mutation($id: String!, $stateId: String, $priority: Int,
                         $description: String, $labelIds: [String!]) {
                  issueUpdate(id: $id, input: {
                    stateId:     $stateId
                    priority:    $priority
                    description: $description
                    labelIds:    $labelIds
                  }) {
                    success issue { id identifier }
                  }
                }"""
                try:
                    vars = {"id": issue_id}
                    for key in ("stateId", "priority", "description", "labelIds"):
                        if key in updates:
                            vars[key] = updates[key]
                    data = client.gql(q_update, vars)
                    if data.get("data", {}).get("issueUpdate", {}).get("success"):
                        updated += 1
                        log.info(f"Updated {issue_id}: {changes}")
                    else:
                        failed += 1
                        log.error(f"Failed to update {issue_id}")
                except Exception as e:
                    if "Entity not found" in str(e) or "not find referenced" in str(e):
                        log.warning(f"Issue {issue_id} not found in Linear — skipping (may have been deleted)")
                        unchanged += 1
                    else:
                        failed += 1
                        log.error(f"Error updating {issue_id}: {e}")
        else:
            unchanged += 1

        # ── New comments ─────────────────────────────────────
        existing_bodies = current.get("commentBodies", set())
        new_comments = [
            c for c in lt_row.get("_comments", [])
            if c.strip() and c.strip() not in existing_bodies
        ]
        if new_comments and not dry_run:
            client.add_comments(issue_id, new_comments)
            log.info(f"Added {len(new_comments)} comment(s) to {issue_id}")
        elif new_comments and dry_run:
            log.info(f"[DRY-RUN] Would add {len(new_comments)} comment(s) to {issue_id}")

    sys.stdout.write("\r" + " " * 80 + "\r")
    sys.stdout.flush()

    ui_section("Sync Complete!")
    ui_blank()
    ui_step("Updated",   str(updated))
    ui_step("Unchanged", str(unchanged))
    if failed:
        ui_error_line("Failed", str(failed))
    ui_step("Log", str(log_dir / "migration.log"))
    ui_blank()
    if dry_run:
        print(f"  {YELLOW}⚠ DRY-RUN — nothing was changed in Linear.{RESET}\n")
    else:
        print(f"  {GREEN}✓ Done!{RESET}\n")



# ─────────────────────────────────────────────────────────────
# ATTACHMENTS-ONLY MODE
# ─────────────────────────────────────────────────────────────
def migrate_attachments_only(api_key: str, dry_run: bool):
    """
    Second-pass mode: upload attachments to already-imported Linear issues.

    Reads progress.json to find issue_id for each story, checks whether
    the story has a Pivotal attachment folder, and uploads any files found.
    Skips stories with no attachments, no pivotal_id, or no issue_id.

    Safe to re-run — Linear ignores duplicate attachment URLs.
    """
    ui_logo()
    ui_step("Mode", "ATTACHMENTS ONLY — no new issues will be created")
    if dry_run:
        ui_step("Dry run", "on — nothing will be uploaded", warn=True)
    ui_blank()

    # ── Pick project ──────────────────────────────────────────
    team_slug = ui_pick_project(api_key)
    ui_blank()

    cfg     = load_team_config(team_slug)
    log_dir = make_log_dir(team_slug)
    setup_logging(log_dir)

    ui_step("Attachments dir", cfg["pivotal_att_dir"])
    ui_blank()

    # ── Load progress ─────────────────────────────────────────
    progress = load_progress(log_dir)
    if not progress:
        print(f"  {RED}✗{RESET} No progress.json found for '{team_slug}'.")
        print(f"  Run a full import first before using --attachments-only.\n")
        sys.exit(1)

    # ── Find stories with attachments ─────────────────────────
    candidates = []
    for title_norm, info in progress.items():
        pivotal_id     = info.get("pivotal_id", "")
        litetracker_id = info.get("litetracker_id", "")
        issue_id       = info.get("issue_id", "")
        if not issue_id or issue_id.startswith("dry-run-"):
            continue
        atts = find_attachments(pivotal_id, cfg["pivotal_att_dir"], litetracker_id)
        if atts:
            candidates.append((title_norm, issue_id, pivotal_id, atts))

    total_files = sum(len(atts) for _, _, _, atts in candidates)

    ui_section("Attachment Summary")
    print(f"    Issues with attachments:  {CYAN}{len(candidates)}{RESET}")
    print(f"    Total files to upload:    {CYAN}{total_files}{RESET}")
    if dry_run:
        print(f"\n    {YELLOW}DRY-RUN — nothing will be uploaded{RESET}")
    ui_blank()

    if not candidates:
        print(f"  {YELLOW}No attachments found in {cfg['pivotal_att_dir']}{RESET}\n")
        sys.exit(0)

    if not ui_confirm("Proceed with attachment upload?"):
        print(f"\n  {YELLOW}Cancelled.{RESET}\n")
        sys.exit(0)

    ui_blank()

    # ── Bootstrap client (no team selection needed for uploads) ─
    client = LinearClient(api_key=api_key, log_dir=log_dir, dry_run=dry_run)
    # We only need the session — no team bootstrap required for attachments

    # ── Upload loop ───────────────────────────────────────────
    uploaded = failed = skipped = 0
    total    = len(candidates)

    for i, (title_norm, issue_id, pivotal_id, atts) in enumerate(candidates, 1):
        # Use original title from progress if available
        display = title_norm[:55]
        ui_progress(i, total, display, uploaded, failed)
        log.info(f"[{i}/{total}] Attaching {len(atts)} file(s) to {issue_id}")

        for att in atts:
            try:
                client.upload_and_attach(issue_id, att)
                uploaded += 1
            except Exception as e:
                log.error(f"Failed to attach {att.name} to {issue_id}: {e}")
                failed += 1

    sys.stdout.write("\r" + " " * 80 + "\r")
    sys.stdout.flush()

    ui_section("Complete!")
    ui_blank()
    ui_step("Files uploaded",  str(uploaded))
    ui_step("Issues processed", str(len(candidates)))
    if failed:
        ui_error_line("Failed", str(failed))
    ui_step("Log", str(log_dir / "migration.log"))
    ui_blank()
    if dry_run:
        print(f"  {YELLOW}⚠ DRY-RUN — nothing was uploaded.{RESET}\n")
    else:
        print(f"  {GREEN}✓ Done!{RESET} Attachments added to Linear issues.\n")



# ─────────────────────────────────────────────────────────────
# RESUME ALL — run --resume for every configured project
# ─────────────────────────────────────────────────────────────
def migrate_all(api_key: str, dry_run: bool, include_sync: bool = False):
    """
    Run resume (+ optional sync) for every configured project.
    Does a SETUP PHASE first — picks Linear team and user mapping for each
    project interactively, then runs the whole queue unattended.
    """
    ui_logo()
    mode_label = "RESUME ALL + SYNC" if include_sync else "RESUME ALL"
    ui_step("Mode", mode_label)
    if dry_run:
        ui_step("Dry run", "on — nothing will be sent to Linear", warn=True)
    ui_blank()

    slugs = list_teams()
    if not slugs:
        print(f"  {YELLOW}No projects configured.{RESET}\n")
        return

    # ── Filter to ready projects only ─────────────────────────
    ui_section("Project Queue")
    ready_slugs = []
    for i, slug in enumerate(slugs, 1):
        try:
            cfg      = load_team_config(slug)
            p_exists = Path(cfg["pivotal_csv"]).exists()
            l_exists = Path(cfg["litetracker_csv"]).exists()
            if p_exists and l_exists:
                status = f"{GREEN}ready{RESET}"
                ready_slugs.append(slug)
            else:
                status = f"{YELLOW}⚠ exports missing — will skip{RESET}"
        except Exception:
            status = f"{RED}config error — will skip{RESET}"
        print(f"  {GREY}{i}.{RESET} {CYAN}{slug:<28}{RESET}  {status}")
    ui_blank()

    if not ready_slugs:
        print(f"  {YELLOW}No projects ready to import.{RESET}\n")
        return

    if not ui_confirm(f"Configure and run {len(ready_slugs)} project(s)?"):
        print(f"\n  {YELLOW}Cancelled.{RESET}\n")
        sys.exit(0)

    ui_blank()

    # ── SETUP PHASE — configure all projects before running ───
    # Collect: Linear team + user mapping for each project
    # Then run everything unattended
    project_configs: dict[str, dict] = {}   # slug → {team_id, team_key, user_id_map, log_dir}

    ui_section("Setup Phase")
    print(f"  {GREY}Configure each project before the import starts.{RESET}")
    print(f"  {GREY}Once done, the queue runs unattended.{RESET}")
    ui_blank()

    for i, slug in enumerate(ready_slugs, 1):
        print(f"  {CYAN}{'─' * 48}{RESET}")
        print(f"  {BOLD}[{i}/{len(ready_slugs)}] {slug}{RESET}")
        print(f"  {CYAN}{'─' * 48}{RESET}\n")

        cfg     = load_team_config(slug)
        log_dir = make_log_dir(slug)
        setup_logging(log_dir)

        ui_step("Pivotal CSV",     Path(cfg["pivotal_csv"]).name)
        ui_step("LiteTracker CSV", Path(cfg["litetracker_csv"]).name)
        ui_blank()

        # Pick Linear team
        chosen_team = ui_pick_team(api_key)
        ui_blank()

        # User mapping — reuse previous or redo
        with Spinner("Reading exports for user names…"):
            try:
                pivotal_rows = read_csv_multi(cfg["pivotal_csv"])
                lt_rows      = read_csv_multi(cfg["litetracker_csv"])
                stories, _   = merge_stories(pivotal_rows, lt_rows)
                stories      = [s for s in stories if s.get("Current State","").lower() != "deleted"]
            except Exception as e:
                print(f"  {RED}✗ Could not read exports: {e}{RESET}\n")
                stories = []

        all_owners = sorted({
            name.strip()
            for source in [stories, pivotal_rows if stories else [], lt_rows if stories else []]
            for story in source
            for name in story.get("_owners", [])
            if name.strip()
        })

        # Load existing user mapping
        existing_user_map: dict = {}
        audit_path = log_dir / "user_mapping.json"
        if audit_path.exists():
            with open(audit_path) as f:
                saved = json.load(f)
            for name, info in saved.get("mapping", {}).items():
                existing_user_map[name] = info.get("linearId")

        if all_owners:
            if existing_user_map:
                ui_section("User Mapping")
                print(f"  {GREY}Previous mapping exists for {slug}.{RESET}")
                ui_blank()
                if ui_confirm("Re-map users? (No = reuse previous mapping)"):
                    user_id_map = ui_map_users(all_owners, api_key, log_dir, {})
                else:
                    user_id_map = existing_user_map
                    ui_step("User mapping", "reusing previous mapping")
            else:
                user_id_map = ui_map_users(all_owners, api_key, log_dir, {})
        else:
            user_id_map = {}
            ui_step("User mapping", "no assignees found")
        ui_blank()

        project_configs[slug] = {
            "team_id":    chosen_team["id"],
            "team_key":   chosen_team["key"],
            "team_name":  chosen_team["name"],
            "user_id_map": user_id_map,
            "log_dir":    log_dir,
            "cfg":        cfg,
        }

    # ── Confirm before running ─────────────────────────────────
    ui_section("Ready to Run")
    for slug, pc in project_configs.items():
        print(f"  {GREEN}✓{RESET}  {CYAN}{slug:<28}{RESET}  → {pc['team_name']} ({pc['team_key']})")
    ui_blank()

    if not ui_confirm(f"Start the queue? This will run unattended."):
        print(f"\n  {YELLOW}Cancelled.{RESET}\n")
        sys.exit(0)

    ui_blank()

    # ── RUN PHASE — fully unattended ──────────────────────────
    results = []

    for i, slug in enumerate(ready_slugs, 1):
        pc = project_configs.get(slug)
        if not pc:
            results.append((slug, "skipped — setup failed"))
            continue

        print(f"\n  {CYAN}{'═' * 50}{RESET}")
        print(f"  {BOLD}[{i}/{len(ready_slugs)}] {slug} → {pc['team_name']}{RESET}")
        print(f"  {CYAN}{'═' * 50}{RESET}\n")

        try:
            migrate(
                api_key               = api_key,
                dry_run               = dry_run,
                resume                = True,
                _team_slug_override   = slug,
                _team_id_override     = pc["team_id"],
                _user_id_map_override = pc["user_id_map"],
                _auto_confirm         = True,
            )

            if include_sync:
                print(f"\n  {CYAN}Syncing {slug}…{RESET}\n")
                try:
                    migrate_sync(
                        api_key               = api_key,
                        dry_run               = dry_run,
                        _team_slug_override   = slug,
                        _team_id_override     = pc["team_id"],
                        _user_id_map_override = pc["user_id_map"],
                        _auto_confirm         = True,
                    )
                except Exception as e:
                    log.error(f"Sync error on {slug}: {e}")
                    print(f"  {YELLOW}⚠ Sync failed for {slug} — continuing{RESET}\n")

            results.append((slug, "resumed + synced" if include_sync else "done"))
        except SystemExit:
            results.append((slug, "cancelled"))
            break
        except Exception as e:
            log.error(f"Error on {slug}: {e}")
            results.append((slug, f"error: {str(e)[:60]}"))
            print(f"  {RED}✗ Error on {slug} — continuing to next project{RESET}\n")

    # ── Final summary ─────────────────────────────────────────
    ui_section("All Projects Complete")
    ui_blank()
    for slug, result in results:
        ok = result in ("done", "resumed + synced")
        colour = GREEN if ok else (YELLOW if "skip" in result or "cancel" in result else RED)
        icon   = "✓" if ok else "⚠"
        print(f"  {colour}{icon}{RESET}  {slug:<28}  {GREY}{result}{RESET}")
    ui_blank()


# ─────────────────────────────────────────────────────────────
# REORDER — set sortOrder on backlog issues by LiteTracker ID
# ─────────────────────────────────────────────────────────────
def reorder_backlog(api_key: str, lt_ids: list[str], team_key: str, dry_run: bool):
    """
    Reorder Linear backlog issues by assigning sortOrder values based on
    a provided list of LiteTracker IDs.

    sortOrder strategy: position 0 → -1000, position 1 → -2000, …
    (lower value = higher in the list)

    Matches issues by finding "LiteTracker ID: `<id>`" in description.
    """
    ui_logo()
    ui_step("Mode",      "REORDER — set backlog sort order")
    ui_step("Team",      team_key)
    ui_step("Issues",    str(len(lt_ids)))
    if dry_run:
        ui_step("Dry run", "on — nothing will be changed", warn=True)
    ui_blank()

    session = requests.Session()
    session.headers.update({
        "Authorization": api_key,
        "Content-Type":  "application/json",
    })

    def gql(query: str, variables: dict = None) -> dict:
        resp = session.post(
            "https://api.linear.app/graphql",
            json={"query": query, "variables": variables or {}},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            raise RuntimeError(f"GraphQL errors: {json.dumps(data['errors'], indent=2)}")
        return data

    # ── Resolve team ID ───────────────────────────────────────
    with Spinner(f"Fetching team '{team_key}'…"):
        q_team = """
        query($key: String!) {
          teams(filter: { key: { eq: $key } }) {
            nodes { id name
              states { nodes { id name type } }
            }
          }
        }"""
        data  = gql(q_team, {"key": team_key})
        teams = data["data"]["teams"]["nodes"]

    if not teams:
        print(f"  {RED}✗ Team '{team_key}' not found.{RESET}\n")
        sys.exit(1)

    team      = teams[0]
    team_id   = team["id"]
    ui_step("Team found", team["name"])

    # Backlog/triage state IDs
    backlog_state_ids = {
        s["id"] for s in team["states"]["nodes"]
        if s["type"].lower() in ("backlog", "triage", "unstarted")
    }
    ui_step("Backlog states", str(len(backlog_state_ids)))
    ui_blank()

    # ── Fetch all backlog issues (paginated) ──────────────────
    with Spinner("Fetching backlog issues…"):
        all_issues = []
        cursor = None
        while True:
            after_arg = f', after: "{cursor}"' if cursor else ""
            tid = team_id
            q_issues = f"""
            query {{
              issues(
                first: 100{after_arg}
                filter: {{
                  team: {{ id: {{ eq: "{tid}" }} }}
                  state: {{ type: {{ in: ["backlog", "triage", "unstarted"] }} }}
                }}
              ) {{
                nodes {{
                  id
                  identifier
                  title
                  sortOrder
                  description
                }}
                pageInfo {{ hasNextPage endCursor }}
              }}
            }}"""
            data     = gql(q_issues)
            page     = data["data"]["issues"]
            all_issues.extend(page["nodes"])
            if page["pageInfo"]["hasNextPage"]:
                cursor = page["pageInfo"]["endCursor"]
            else:
                break

    ui_step("Backlog issues fetched", str(len(all_issues)))
    ui_blank()

    # ── Build LiteTracker ID → issue map ──────────────────────
    import re as _re
    lt_id_to_issue: dict[str, dict] = {}
    for issue in all_issues:
        desc = issue.get("description") or ""
        match = _re.search(r"LiteTracker ID: `(\d+)`", desc)
        if match:
            lt_id_to_issue[match.group(1)] = issue

    ui_step("Issues matched by LiteTracker ID", str(len(lt_id_to_issue)))
    ui_blank()

    # ── Build reorder plan ────────────────────────────────────
    STEP  = 1000
    total_ids = len(lt_ids)
    plan  = []
    skipped_not_found = []
    skipped_correct   = []

    for pos, lt_id in enumerate(lt_ids):
        # Position 0 (top) gets the most negative value
        # e.g. 10 items: pos 0 → -10000, pos 1 → -9000, … pos 9 → -1000
        target_sort = -(total_ids - pos) * STEP
        issue = lt_id_to_issue.get(lt_id)

        if not issue:
            skipped_not_found.append(lt_id)
            continue

        current_sort = issue.get("sortOrder")
        if current_sort == target_sort:
            skipped_correct.append(lt_id)
            continue

        plan.append({
            "lt_id":       lt_id,
            "issue_id":    issue["id"],
            "identifier":  issue["identifier"],
            "title":       issue["title"][:55],
            "old_sort":    current_sort,
            "new_sort":    target_sort,
        })

    # ── Summary ───────────────────────────────────────────────
    ui_section("Reorder Plan")
    print(f"    Will update:     {CYAN}{len(plan)}{RESET}")
    print(f"    Already correct: {GREY}{len(skipped_correct)}{RESET}")
    if skipped_not_found:
        print(f"    Not found:       {YELLOW}{len(skipped_not_found)}{RESET}")
        for lt_id in skipped_not_found[:5]:
            print(f"      {GREY}⚠ LiteTracker ID {lt_id} not in backlog{RESET}")
        if len(skipped_not_found) > 5:
            print(f"      {GREY}… and {len(skipped_not_found) - 5} more{RESET}")
    if dry_run:
        print(f"\n    {YELLOW}DRY-RUN — nothing will be changed{RESET}")
    ui_blank()

    if not plan:
        print(f"  {GREEN}✓ Nothing to reorder — all issues already in correct order.{RESET}\n")
        sys.exit(0)

    if not ui_confirm(f"Apply sort order to {len(plan)} issues?"):
        print(f"\n  {YELLOW}Cancelled.{RESET}\n")
        sys.exit(0)

    ui_blank()

    # ── Apply ─────────────────────────────────────────────────
    q_update = """
    mutation($id: String!, $sortOrder: Float!) {
      issueUpdate(id: $id, input: { sortOrder: $sortOrder }) {
        success
        issue { id identifier sortOrder }
      }
    }"""

    updated = failed = 0
    total   = len(plan)

    for i, item in enumerate(plan, 1):
        ui_progress(i, total, f"{item['identifier']} {item['title']}", updated, failed)

        if dry_run:
            log.info(f"[DRY-RUN] {item['identifier']}: sortOrder {item['old_sort']} → {item['new_sort']}")
            updated += 1
            time.sleep(0.05)
            continue

        try:
            data = gql(q_update, {"id": item["issue_id"], "sortOrder": float(item["new_sort"])})
            if data.get("data", {}).get("issueUpdate", {}).get("success"):
                log.info(f"{item['identifier']}: sortOrder {item['old_sort']} → {item['new_sort']}")
                updated += 1
            else:
                log.error(f"Failed to update {item['identifier']}")
                failed += 1
        except Exception as e:
            log.error(f"Error updating {item['identifier']}: {e}")
            failed += 1

        time.sleep(0.05)   # 50ms between mutations

    sys.stdout.write("\r" + " " * 80 + "\r")
    sys.stdout.flush()

    ui_section("Complete!")
    ui_blank()
    ui_step("Updated",  str(updated))
    if failed:
        ui_error_line("Failed", str(failed))
    if skipped_correct:
        ui_step("Already correct", str(len(skipped_correct)))
    ui_blank()
    if dry_run:
        print(f"  {YELLOW}⚠ DRY-RUN — nothing was changed.{RESET}\n")
    else:
        print(f"  {GREEN}✓ Done!{RESET} Remember: Linear must have Manual ordering enabled\n"
              f"    (Display → Ordering → Manual) for changes to be visible.\n")


# ─────────────────────────────────────────────────────────────
# RETRY FAILED — re-import tickets that failed in a previous run
# ─────────────────────────────────────────────────────────────
def retry_failed(api_key: str, dry_run: bool):
    """
    Find tickets that failed in a previous run (tracked in progress.json
    under the "_failed" key) and retry importing them by removing them
    from the progress checkpoint so --resume picks them up again.
    """
    ui_logo()
    ui_step("Mode", "RETRY FAILED — reimport failed tickets")
    if dry_run:
        ui_step("Dry run", "on — nothing will be changed", warn=True)
    ui_blank()

    team_slug = ui_pick_project(api_key)
    ui_blank()

    log_dir  = make_log_dir(team_slug)
    setup_logging(log_dir)
    progress = load_progress(log_dir)

    failed_titles = progress.get("_failed", [])

    if not failed_titles:
        print(f"  {GREEN}✓ No failed tickets found for {team_slug}.{RESET}\n")
        sys.exit(0)

    ui_section("Failed Tickets")
    print(f"    Found: {CYAN}{len(failed_titles)}{RESET}")
    ui_blank()
    for title in failed_titles[:10]:
        print(f"    {GREY}· {title[:70]}{RESET}")
    if len(failed_titles) > 10:
        print(f"    {GREY}… and {len(failed_titles) - 10} more{RESET}")
    ui_blank()

    if not ui_confirm(f"Remove {len(failed_titles)} ticket(s) from progress and retry?"):
        print(f"\n  {YELLOW}Cancelled.{RESET}\n")
        sys.exit(0)

    if not dry_run:
        # Remove failed titles from progress so --resume reimports them
        for title in failed_titles:
            progress.pop(title, None)
        progress.pop("_failed", None)
        save_progress(log_dir, progress)
        ui_step("Removed from progress", str(len(failed_titles)))
        ui_blank()
        print(f"  {GREEN}✓ Now run:{RESET}  python3 linear_migrate.py --resume\n")
    else:
        print(f"  {YELLOW}[DRY-RUN] Would remove {len(failed_titles)} ticket(s) from progress.json{RESET}\n")

# ─────────────────────────────────────────────────────────────
# CLEANUP — remove extracted ZIP files
# ─────────────────────────────────────────────────────────────
def cleanup_zips(team_slug: str = "", dry_run: bool = False):
    """
    Remove ZIP files that have already been extracted (.extracted marker exists).
    If team_slug is given, only cleans that project. Otherwise cleans all projects.
    """
    ui_logo()
    ui_step("Mode", "CLEANUP — remove extracted ZIP files")
    if dry_run:
        ui_step("Dry run", "on — nothing will be deleted", warn=True)
    ui_blank()

    slugs = [team_slug] if team_slug else list_teams()
    if not slugs:
        print(f"  {YELLOW}No projects configured.{RESET}\n")
        return

    total_removed = 0
    total_size    = 0

    for slug in slugs:
        try:
            cfg         = load_team_config(slug)
            exports_dir = Path(cfg["pivotal_att_dir"])
        except Exception:
            continue

        zips = sorted(exports_dir.glob("*.zip"))
        removable = [(z, z.with_suffix(".extracted"))
                     for z in zips if z.with_suffix(".extracted").exists()]

        if not removable:
            continue

        print(f"  {CYAN}{slug}{RESET}")
        for zip_path, marker in removable:
            size = zip_path.stat().st_size
            total_size += size
            if dry_run:
                print(f"    {GREY}would delete{RESET}  {zip_path.name}  {GREY}({size // 1024 // 1024:.1f} MB){RESET}")
            else:
                zip_path.unlink()
                marker.unlink()
                print(f"    {GREEN}deleted{RESET}  {zip_path.name}  {GREY}({size // 1024 // 1024:.1f} MB){RESET}")
            total_removed += 1
        ui_blank()

    if total_removed == 0:
        print(f"  {GREEN}✓{RESET} No extracted ZIPs to clean up.\n")
    else:
        mb = total_size // 1024 // 1024
        action = "Would free" if dry_run else "Freed"
        print(f"  {GREEN}✓{RESET} {action} {mb} MB across {total_removed} ZIP file(s).\n")

# ─────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Migrate Pivotal Tracker + LiteTracker exports to Linear",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Normal interactive run — pick project + Linear team in terminal
  python3 linear_migrate.py

  # Dry run — preview everything, nothing sent to Linear
  python3 linear_migrate.py --dry-run

  # Resume after interruption
  python3 linear_migrate.py --resume

  # Scaffold a new project config
  python3 linear_migrate.py --create-project my_project

  # List configured projects
  python3 linear_migrate.py --list-projects
        """,
    )
    parser.add_argument("--create-project",    metavar="SLUG", help="Scaffold a new project config folder")
    parser.add_argument("--list-projects",    action="store_true", help="List all configured projects and their export status")
    parser.add_argument("--dry-run",          action="store_true", help="Preview without touching Linear")
    parser.add_argument("--resume",           action="store_true", help="Skip already-imported stories, continue from last run")
    parser.add_argument("--attachments-only", action="store_true", help="Upload attachments to already-imported issues (second-pass mode)")
    parser.add_argument("--sync",             action="store_true", help="Sync state and priority from LiteTracker to existing Linear issues")
    parser.add_argument("--repair-progress",  action="store_true", help="Fix progress.json if Pivotal/LiteTracker IDs were swapped during import")
    parser.add_argument("--cleanup",          action="store_true", help="Remove ZIP files that have already been extracted")
    parser.add_argument("--retry-failed",     action="store_true", help="Retry tickets that failed in a previous import run")
    parser.add_argument("--resume-all",       action="store_true", help="Run --resume for all configured projects in sequence")
    parser.add_argument("--resume-all-and-sync", action="store_true", help="Run --resume then --sync for all configured projects in sequence")
    parser.add_argument("--reorder",         metavar="IDS",  help="Comma-separated LiteTracker IDs in desired backlog order")
    parser.add_argument("--team",            metavar="KEY",  help="Linear team key (required for --reorder, e.g. INFRA)")
    parser.add_argument("--api-key",          default=LINEAR_API_KEY, help="Linear API key (or set LINEAR_API_KEY env var)")
    args = parser.parse_args()

    if args.list_projects:
        ui_logo()
        slugs = list_teams()
        if not slugs:
            print(f"  {YELLOW}No projects configured yet.{RESET}")
            print(f"  Run: {CYAN}python3 linear_migrate.py --create-project <slug>{RESET}\n")
        else:
            ui_section("Configured Projects")
            for slug in slugs:
                try:
                    cfg = load_team_config(slug)
                    p_ok = Path(cfg["pivotal_csv"]).exists()
                    l_ok = Path(cfg["litetracker_csv"]).exists()
                    if p_ok and l_ok:
                        status = f"{GREEN}✓ exports ready{RESET}"
                    else:
                        status = f"{YELLOW}⚠ export files missing{RESET}"
                except Exception:
                    status = f"{RED}✗ config error{RESET}"
                print(f"  {CYAN}{slug:<30}{RESET}  {status}")
            ui_blank()
        sys.exit(0)

    if args.create_project:
        ui_logo()
        scaffold_team(args.create_project)
        sys.exit(0)

    if not args.api_key:
        print(f"\n  {RED}✗{RESET} LINEAR_API_KEY not set.")
        print(f"  Run: {CYAN}export LINEAR_API_KEY=lin_api_xxxx{RESET}  or pass {CYAN}--api-key{RESET}\n")
        sys.exit(1)

    if args.retry_failed:
        retry_failed(api_key=args.api_key, dry_run=args.dry_run)
        sys.exit(0)

    if args.cleanup:
        ui_logo()
        cleanup_zips(dry_run=args.dry_run)
        sys.exit(0)

    if args.resume_all:
        migrate_all(api_key=args.api_key, dry_run=args.dry_run, include_sync=False)
        sys.exit(0)

    if args.resume_all_and_sync:
        migrate_all(api_key=args.api_key, dry_run=args.dry_run, include_sync=True)
        sys.exit(0)

    if args.reorder:
        if not args.team:
            print(f"  {RED}✗ --reorder requires --team <key> (e.g. --team INFRA){RESET}\n")
            sys.exit(1)
        lt_ids = [x.strip() for x in args.reorder.split(",") if x.strip()]
        reorder_backlog(
            api_key  = args.api_key,
            lt_ids   = lt_ids,
            team_key = args.team,
            dry_run  = args.dry_run,
        )
        sys.exit(0)

    if args.repair_progress:
        ui_logo()
        team_slug = ui_pick_project(args.api_key)
        repair_progress(team_slug)
        sys.exit(0)

    if args.sync:
        migrate_sync(
            api_key = args.api_key,
            dry_run = args.dry_run,
        )
        sys.exit(0)

    if args.attachments_only:
        migrate_attachments_only(
            api_key = args.api_key,
            dry_run = args.dry_run,
        )
    else:
        migrate(
            api_key = args.api_key,
            dry_run = args.dry_run,
            resume  = args.resume,
        )