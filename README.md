# Pivotal Tracker + LiteTracker → Linear Migration

A command-line tool for migrating stories from Pivotal Tracker and LiteTracker into Linear, with ongoing sync support. Built for large-scale imports (10k+ tickets) with full data fidelity.

---

## How it works

You have two exports — one from **Pivotal Tracker** (original tool) and one from **LiteTracker** (where you migrated afterwards). The script merges them:

| Situation | Result |
|-----------|--------|
| Story in both exports | Pivotal data wins; comments, tasks, blockers, reviews merged from LiteTracker |
| Only in LiteTracker | Imported from LiteTracker |
| Only in Pivotal | Skipped — assumed intentionally deleted in LiteTracker |
| Marked `deleted` | Skipped |

After the initial import, run `--resume-all-and-sync` weekly to import new tickets and sync changes.

---

## Requirements

- Python 3.10+ (check with `python3 --version`)
- `requests` — auto-installed on first run
- macOS: `brew install python@3.12` if `python3` is missing or below 3.10

---

## Quick start

```bash
# Set your API key once
echo 'export LINEAR_API_KEY="lin_api_xxxxxxxxxxxx"' >> ~/.zshrc
source ~/.zshrc

# 1. Scaffold a project config
python3 linear_migrate.py --create-project project_a

# 2. Drop your Pivotal and LiteTracker exports into exports/project_a/

# 3. Preview first — nothing is sent to Linear
python3 linear_migrate.py --dry-run

# 4. Import
python3 linear_migrate.py
```

---

## All commands

### Import

| Command | What it does |
|---------|-------------|
| `python3 linear_migrate.py` | Interactive import — pick project and Linear team in terminal, map users, confirm, import |
| `python3 linear_migrate.py --dry-run` | Full interactive preview without touching Linear |
| `python3 linear_migrate.py --resume` | Skip already-imported tickets, continue from where it left off |
| `python3 linear_migrate.py --resume-all` | Run `--resume` for every configured project in sequence |
| `python3 linear_migrate.py --resume-all-and-sync` | **Weekly workflow** — setup all projects upfront, then resume + sync each unattended |

### Sync

| Command | What it does |
|---------|-------------|
| `python3 linear_migrate.py --sync` | Update existing Linear issues from fresh LiteTracker export (single project) |
| `python3 linear_migrate.py --sync --dry-run` | Preview sync changes without applying |

### Attachments

| Command | What it does |
|---------|-------------|
| `python3 linear_migrate.py --attachments-only` | Upload attachments to already-imported issues |
| `python3 linear_migrate.py --attachments-only --dry-run` | Preview what would be uploaded |

### Backlog ordering

| Command | What it does |
|---------|-------------|
| `python3 linear_migrate.py --reorder 123456,234567,345678 --team TEAM` | Set backlog order by LiteTracker IDs (first = top) |
| `python3 linear_migrate.py --reorder 123456,234567,345678 --team TEAM --dry-run` | Preview reorder |

### Recovery and maintenance

| Command | What it does |
|---------|-------------|
| `python3 linear_migrate.py --retry-failed` | Clear failed tickets from progress and retry on next `--resume` |
| `python3 linear_migrate.py --retry-failed --dry-run` | Preview which tickets would be retried |
| `python3 linear_migrate.py --repair-progress` | Fix swapped Pivotal/LiteTracker IDs in progress.json |
| `python3 linear_migrate.py --cleanup` | Delete extracted ZIP files to free disk space |
| `python3 linear_migrate.py --cleanup --dry-run` | Preview space that would be freed |
| `python3 linear_migrate.py --create-project <slug>` | Scaffold a new project config folder |
| `python3 linear_migrate.py --list-projects` | List all configured projects and their export status |
| `python3 linear_migrate.py --api-key lin_api_xxx` | Pass API key directly instead of env var |

---

## Weekly workflow

```bash
# 1. Drop fresh LiteTracker exports into exports/<project>/ for each project
# 2. Run
python3 linear_migrate.py --resume-all-and-sync --dry-run  # preview first
python3 linear_migrate.py --resume-all-and-sync
```

The script asks you questions **upfront for all projects** (pick Linear team, confirm user mapping), then runs the entire queue unattended:

1. For each project: import new tickets (`--resume`)
2. For each project: sync changes to existing tickets (`--sync`)

After it finishes, optionally:
```bash
python3 linear_migrate.py --retry-failed   # if any tickets failed
python3 linear_migrate.py --cleanup        # free up ZIP disk space
```

---

## Setting up a project

### 1. Scaffold

```bash
python3 linear_migrate.py --create-project project_a
```

Creates:
```
teams/project_a/config.json     ← file paths (auto-configured)
exports/project_a/              ← drop your files here
```

### 2. Drop exports in

```
exports/project_a/
  pivotal_export.csv            ← Pivotal CSV (any filename, or .zip)
  litetracker_export.csv        ← LiteTracker CSV (any filename, or .zip)
  123456789/                    ← Pivotal attachment folders (keep numeric names)
  987654321/                    ← LiteTracker attachment folders (new format)
```

**ZIP files** are auto-extracted on first run, skipped on subsequent runs.

**Filenames don't matter** — detected by date column capitalisation:
- `Created at` (lowercase `t`) = Pivotal Tracker
- `Created At` (uppercase `A`) = LiteTracker

If auto-detection fails, set paths explicitly in `teams/project_a/config.json`:
```json
{
  "pivotal_att_dir":  "exports/project_a",
  "pivotal_csv":      "exports/project_a/my_pivotal.csv",
  "litetracker_csv":  "exports/project_a/my_litetracker.csv"
}
```

### 3. Check Linear workflow states

Make sure these states exist before importing (Linear → Settings → Teams → Workflow):

| Pivotal / LiteTracker | Linear state |
|-----------------------|-------------|
| `accepted` | Done |
| `finished` | In Review |
| `started` | In Progress |
| `planned` | Todo |
| `unstarted` | Backlog |
| `unscheduled` | Icebox |
| `deleted` | skipped |

To customise, edit `STATE_MAP` near the top of `linear_migrate.py`.

---

## What gets imported and synced

| Field | Imported | Synced |
|-------|:-------:|:------:|
| Title | ✓ | — |
| Description body | ✓ | ✓ if changed |
| Tasks | ✓ | ✓ if changed |
| Blockers | ✓ | ✓ if changed |
| Reviews | ✓ | ✓ if changed |
| Pull requests / Git branches | ✓ | ✓ if changed |
| State | ✓ | ✓ forward only |
| Priority | ✓ | ✓ if changed |
| Type label (Bug / Feature / Chore / Release / Epic) | ✓ | ✓ if changed |
| CSV labels | ✓ | ✓ new ones added |
| Comments | ✓ | ✓ new ones only |
| Attachments | ✓ | via `--attachments-only` |
| Metadata (IDs, dates, owners) | ✓ | never updated |

---

## Sync behaviour

**State** — only moves forward. Rules:
- Ticket already in `Done` → state locked, never changed
- Ticket in a custom/manual state (e.g. `Triage`) → untouched
- Only advances: Backlog → In Progress is fine, In Progress → Backlog is not

**Description** — only the content section (below `---`) is compared and updated. The metadata header (Pivotal ID, LiteTracker ID, dates, owners) is never overwritten.

**Labels** — type label (Bug/Feature/etc.) swaps correctly. Custom labels only added, never removed.

**Comments** — new ones posted, never duplicated (compared by body text).

**New tickets** — sync never creates issues. Use `--resume` for that.

---

## Priority mapping

| Pivotal / LiteTracker | Linear |
|-----------------------|--------|
| p0 - Critical | Urgent |
| p1 - High | High |
| p2 - Medium | Medium |
| p3 - Low | Low |
| empty | No priority |

---

## Attachments

Two folder formats supported:

| Format | Path |
|--------|------|
| Pivotal (original) | `exports/<project>/<pivotal_story_id>/filename.png` |
| LiteTracker (new) | `exports/<project>/<litetracker_story_id>/183981232-filename.png` |

The numeric prefix on LiteTracker files is stripped before uploading. If the same file exists in both formats, it's uploaded once.

Second-pass upload when attachments weren't available at import time:
```bash
python3 linear_migrate.py --repair-progress     # fix IDs if needed
python3 linear_migrate.py --attachments-only --dry-run
python3 linear_migrate.py --attachments-only
```

---

## Reordering the backlog

```bash
python3 linear_migrate.py --reorder 123456,234567,345678 --team TEAM --dry-run
python3 linear_migrate.py --reorder 123456,234567,345678 --team TEAM
```

- `--reorder` — comma-separated LiteTracker IDs, first = top of backlog
- `--team` — Linear team key (e.g. `ENG`, `INF`, `DES`)
- Matches issues by `LiteTracker ID: \`<id>\`` in the description
- Skips issues already at the correct position

> Linear must have **Manual ordering** enabled: Display → Ordering → Manual

---

## User mapping

During import, each "Owned By" name is shown with your full Linear member list. Arrow keys to pick or skip.

- **Mapped** → set as Linear assignee
- **Skipped** → plain text in description, annotated `(not in Linear)`
- **Reporters** (`Requested By`) → always plain text; Linear can't set the creator

Mapping is saved to `logs/<project>/user_mapping.json`. On `--resume`, the script asks to reuse or redo it.

---

## Handling failures

Failed tickets are tracked automatically in `progress.json` under a `_failed` key.

```bash
# See what failed and retry
python3 linear_migrate.py --retry-failed --dry-run   # preview
python3 linear_migrate.py --retry-failed             # remove from progress
python3 linear_migrate.py --resume                   # reimport
```

For failures that occurred **before** `--retry-failed` was available, find them in the log:
```bash
grep "FAILED\|ERROR.*Failed" logs/<project>/migration.log
```
Then either delete `progress.json` to start fresh, or manually remove the failed entries from it.

---

## Rate limiting

Linear allows **1,500 requests/hour**. The script:
- Runs at 0.4 req/s by default
- Reads quota headers and slows down automatically
- Shows a countdown when paused for quota reset
- Prints a heartbeat every 30s
- Retries on 429 / 5xx / timeouts with exponential backoff (up to 6 retries)

For large imports, contact Linear support to temporarily raise your limit.

---

## Folder structure

```
linear_migrate.py

teams/
  <project>/
    config.json               ← CSV paths (auto-detected if not set)

exports/
  <project>/
    pivotal_export.csv        ← Pivotal CSV or .zip
    litetracker_export.csv    ← LiteTracker CSV or .zip
    <pivotal_story_id>/       ← Pivotal attachment folders
    <litetracker_story_id>/   ← LiteTracker attachment folders

logs/                         ← auto-created
  <project>/
    migration.log             ← full timestamped log
    progress.json             ← resume checkpoint (delete to start fresh)
    user_mapping.json         ← who was mapped / skipped
```

---

## Troubleshooting

**`command not found: python3`**
```bash
brew install python
```

**State not found warning**
Add the missing state in Linear → Settings → Teams → Workflow, or edit `STATE_MAP` in the script.

**Wrong CSV detected**
Set explicit paths in `config.json` (see Setup step 2).

**Crashed mid-import**
```bash
python3 linear_migrate.py --resume
```

**Some tickets failed**
```bash
python3 linear_migrate.py --retry-failed
python3 linear_migrate.py --resume
```

**Attachments missing**
```bash
python3 linear_migrate.py --repair-progress
python3 linear_migrate.py --attachments-only
```

**Disk full during extraction**
Free space, delete partial files (keep `.zip`), rerun.

**Stuck for minutes**
Check terminal for rate limit countdown. Check `migration.log` for details.

**Sync updating too many tickets**
```bash
python3 linear_migrate.py --sync --dry-run
```

**Reorder not visible**
Enable Manual ordering: Display → Ordering → Manual.

**Duplicate log lines in terminal**
Update to the latest script — `setup_logging` now clears handlers between projects.