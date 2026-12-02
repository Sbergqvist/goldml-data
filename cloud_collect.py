"""Hourly collection in GitHub Actions: the same collector the companion runs on your PC.

Writes data/eu-<house>/<YYYY-MM-DD>.csv (one row per item per hour) and keeps the previous raw snapshot
in the Actions cache so each hour's sales can be estimated. The companion downloads the CSVs
(companion/reposync.py, setting cloud_repo) and merges them with what your PC collects.

Environment: BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET (repository secrets), HOUSES (e.g. "111" or
"111,113"; the first is the main house).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("GOLDML_DATA_ROOT", str(ROOT / "data"))
os.environ.setdefault("GOLDML_CONFIG", str(ROOT / "no-config.toml"))
os.environ.setdefault("GOLDML_NO_REGISTRY", "1")
sys.path.insert(0, str(ROOT))

from companion import collector  # noqa: E402
from companion.config import load_config  # noqa: E402


def main() -> int:
    houses = [int(h) for h in os.environ.get("HOUSES", "111").replace(" ", "").split(",") if h]
    os.environ["GOLDML_HOUSE"] = str(houses[0])
    cfg = load_config()
    cfg.houses = houses[1:]
    cfg.keep_raw_hours = 3                      # only the newest snapshot is needed for the next diff
    if not cfg.has_credentials:
        print("BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET are not set (add them as repository secrets)")
        return 2
    res = collector.collect(cfg)
    # the cache restores files with a fresh mtime, so the collector's age-based pruning never fires
    # here: keep only the snapshot the next run diffs against
    for h in cfg.collect_list:
        folder = cfg.market_dir(h)
        keep = collector.load_state(folder).get("raw_file")
        for f in (folder / "raw").glob("*.json.gz"):
            if f.name != keep:
                f.unlink()
    for r in res:
        print(r.get("house"), r.get("status"), r.get("items", ""), r.get("csv", ""), r.get("error", ""))
    return 1 if all(r.get("status") == "error" for r in res) else 0


if __name__ == "__main__":
    sys.exit(main())
