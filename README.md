# ForeverGoldML cloud collector

Collects your WoW Forever auction house every hour with GitHub Actions, free, so there are no gaps
while your PC is off. Same collector as the companion on your PC (`companion/collector.py`, copied here).

- `data/eu-<house>/<YYYY-MM-DD>.csv`: one row per item per hour (same columns as the public
  gold-forever-daten repo). The companion downloads these and merges them with its own.
- The previous raw snapshot, needed to estimate each hour's sales, is kept in the Actions cache, not in git.
- Houses: `HOUSES` in `.github/workflows/collect.yml` (`"111"`; add more as `"111,113"`, about
  1 MB per house per day in git).

## Setup

1. Create a **public** repository (public: unlimited free Actions minutes and no token is needed to read
   it; the data is public auction data). Upload everything in this folder, including `.github`.
2. Settings → Secrets and variables → Actions → New repository secret: `BLIZZARD_CLIENT_ID` and
   `BLIZZARD_CLIENT_SECRET`. Secrets are never shown in logs and are not given to forks.
3. Actions tab → "Collect auction house" → Run workflow, once, to check it works.
4. In the companion's `config.toml`: `cloud_repo = "<your user>/<this repo>"`.

The first hour after a gap of over 75 minutes has no sales estimate (same as on the PC). GitHub starts
scheduled runs late at busy times; the second schedule at :55 catches most of those hours. A workflow
with no commits for 60 days is paused by GitHub; this one commits every hour.

When `companion/collector.py` changes, copy it (and `config.py`) here again.
