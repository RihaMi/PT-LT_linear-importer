# Drop export files for 'example_project' here

Supported formats: .csv or .zip (auto-extracted)

Expected structure:

```
exports/example_project/
  pivotal_export.csv        ← or drop the Pivotal .zip here
  litetracker_export.csv    ← or drop the LiteTracker .zip here
  <story_id>/               ← Pivotal attachment folders (keep as-is)
    screenshot.png
    document.pdf
```

Then run: python3 linear_migrate.py --dry-run
