"""Hourly market collector for WoW Forever via the Blizzard Game Data API.

Flow for one house (see README "How sales are estimated"):
  1. GET /data/wow/ruleset/{ruleset}/auctions/{house}  (namespace dynamic-forever-{region})
     plus .../{house}/commodities when the payload points to it.
  2. If Blizzard's Last-Modified (or the body hash) is unchanged since the last run: skip.
     The data refreshes about once an hour (Last-Modified around :22:50; readable from about :23).
  3. Save the raw payload as data/<region>-<house>/raw/<UTC time>.json.gz.
  4. Diff it against the previous raw snapshot and append one row per item to
     data/<region>-<house>/YYYY-MM-DD.csv with the CONTRACT.md section 3 columns.

The column definitions follow the public data repo the model was trained on
(github.com/sartison28-ctrl/gold-forever-daten, sammeln.py), so our own data stays comparable.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .config import HOUSE_FACTIONS, candidate_houses

CSV_COLUMNS = ["zeit_utc", "item_id", "stueck", "auktionen", "stueck_ohne_sofortkauf", "min", "p10",
               "p25", "median", "stueck_bis_5pct", "weg_lang", "weg_mittel", "weg_kurz", "teilverkauf",
               "verkauf_schaetzung", "neu_stueck", "umgestellt", "verkauf_preis_median",
               "verkauf_preis_min", "verkauf_umsatz", "zurueckgezogen"]
FLOW_COLUMNS = CSV_COLUMNS[10:]      # empty when there is no usable previous snapshot

TIME_LEFT = {"SHORT": "S", "MEDIUM": "M", "LONG": "L", "VERY_LONG": "V"}
LONG_BUCKETS = ("L", "V", "?")       # cannot expire within an hour, so gone = bought or cancelled

TOKEN_URL = "https://oauth.battle.net/token"
RETRY_STATUS = {429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    pass


# ====================================================================== API client

class BlizzardClient:
    def __init__(self, cfg, sleep=time.sleep, urlopen=urllib.request.urlopen, retries: int = 4):
        if not cfg.has_credentials:
            raise ApiError("No Blizzard API credentials. Create a client at https://develop.battle.net/access/clients "
                           "and put client_id/client_secret in companion/config.toml or set "
                           "BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET.")
        self.cfg, self.sleep, self.urlopen, self.retries = cfg, sleep, urlopen, retries
        self.base = f"https://{cfg.region.lower()}.api.blizzard.com"
        self._token, self._token_exp = None, 0.0

    # -------------------------------------------------------------- auth
    def token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        basic = base64.b64encode(f"{self.cfg.client_id}:{self.cfg.client_secret}".encode()).decode()
        req = urllib.request.Request(TOKEN_URL, data=b"grant_type=client_credentials", method="POST",
                                     headers={"Authorization": f"Basic {basic}",
                                              "Content-Type": "application/x-www-form-urlencoded"})
        try:
            body, _ = self._send(req)
        except ApiError as e:
            if "HTTP 401" in str(e) or "HTTP 400" in str(e):
                raise ApiError("Blizzard rejected the client id/secret (401). Check them at "
                               "https://develop.battle.net/access/clients.") from None
            raise
        data = json.loads(body)
        self._token, self._token_exp = data["access_token"], time.time() + float(data.get("expires_in", 3600))
        return self._token

    # -------------------------------------------------------------- transport
    def _send(self, req) -> tuple[bytes, dict]:
        delay = 2.0
        for attempt in range(self.retries + 1):
            try:
                with self.urlopen(req, timeout=90) as r:
                    body = r.read()
                    headers = {k.lower(): v for k, v in r.headers.items()}
                if headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                return body, headers
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return b"", {"status": "304"}
                if e.code in RETRY_STATUS and attempt < self.retries:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    self.sleep(float(ra) if ra and ra.isdigit() else delay)
                    delay *= 2
                    continue
                raise ApiError(f"HTTP {e.code} for {req.full_url.split('?')[0]}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < self.retries:
                    self.sleep(delay)
                    delay *= 2
                    continue
                raise ApiError(f"Network error for {req.full_url.split('?')[0]}: {e}") from None
        raise ApiError("unreachable")

    def get(self, path: str, namespace: str = "dynamic", if_modified_since: int | None = None) -> tuple[dict, dict]:
        """GET a Game Data API path. With if_modified_since, an unchanged resource returns
        ({}, {"status": "304"}) without downloading the payload."""
        q = urllib.parse.urlencode({"namespace": f"{namespace}-forever-{self.cfg.region.lower()}",
                                    "locale": self.cfg.locale})
        url = f"{self.base}{path}?{q}"
        for auth_try in range(2):
            hdrs = {"Authorization": f"Bearer {self.token()}", "Accept-Encoding": "gzip"}
            if if_modified_since:
                hdrs["If-Modified-Since"] = formatdate(if_modified_since, usegmt=True)
            req = urllib.request.Request(url, headers=hdrs)
            try:
                body, headers = self._send(req)
                if headers.get("status") == "304":
                    return {}, headers
                headers["x-body-sha1"] = hashlib.sha1(body).hexdigest()
                return json.loads(body), headers
            except ApiError as e:
                msg = str(e)
                if "HTTP 401" in msg and auth_try == 0:
                    self._token = None          # token expired or revoked: get a new one once
                    continue
                if "HTTP 401" in msg:
                    raise ApiError(f"401 Unauthorized for {path}. The client credentials work for the token "
                                   "but not for this API; check the client at develop.battle.net.") from None
                if "HTTP 404" in msg:
                    raise ApiError(f"404 Not Found for {path} (namespace {namespace}-forever-{self.cfg.region}). "
                                   "Check ruleset_id/house_id with 'python -m companion houses'. The house list "
                                   "needs the trailing slash: /data/wow/ruleset/{id}/auctions/") from None
                raise
        raise ApiError("unreachable")

    # -------------------------------------------------------------- endpoints
    def rulesets(self) -> list[dict]:
        data, _ = self.get("/data/wow/ruleset/index")
        items = data.get("rulesets") or data.get("ruleset") or []
        out = []
        for r in items:
            name = _name(r.get("name"))
            if not name and r.get("id") is not None:       # the index has ids only; names need a 2nd call
                try:
                    name = _name(self.get(f"/data/wow/ruleset/{r['id']}")[0].get("name"))
                except ApiError:
                    name = None
            out.append({"id": r.get("id"), "name": name})
        return out

    def houses(self, ruleset_id: int) -> list[dict]:
        data, _ = self.get(f"/data/wow/ruleset/{ruleset_id}/auctions/")   # trailing slash required
        return [{"id": h.get("id"), "name": _name(h.get("name"))} for h in data.get("auctions", [])]

    def auctions(self, ruleset_id: int, house_id: int, if_modified_since: int | None = None) -> tuple[dict, dict]:
        return self.get(f"/data/wow/ruleset/{ruleset_id}/auctions/{house_id}",
                        if_modified_since=if_modified_since)

    def commodities(self, ruleset_id: int, house_id: int) -> list:
        try:
            data, _ = self.get(f"/data/wow/ruleset/{ruleset_id}/auctions/{house_id}/commodities")
        except ApiError as e:
            if "404" in str(e):
                return []
            raise
        return data.get("auctions", [])

    def item_name(self, item_id: int) -> str | None:
        try:
            data, _ = self.get(f"/data/wow/item/{int(item_id)}", namespace="static")
        except ApiError as e:
            if "404" in str(e):
                return None
            raise
        return _name(data.get("name"))


def _name(n):
    if isinstance(n, dict):                       # locale=None style payloads
        return n.get("en_GB") or n.get("en_US") or next(iter(n.values()), None)
    return n


# Verified live on EU, 23 Nov 2026. House ids are global: every ruleset path returns the same
# auctions for a given house id, so the collector always uses one ruleset id in the URL.
KNOWN_FACTIONS = HOUSE_FACTIONS


def list_houses(cfg, client: BlizzardClient | None = None) -> dict:
    client = client or BlizzardClient(cfg)
    rulesets = client.rulesets()
    houses = client.houses(cfg.ruleset_id)
    for h in houses:
        h["faction"] = KNOWN_FACTIONS.get(h["id"])
    return {"rulesets": rulesets, "houses": houses, "ruleset_used": cfg.ruleset_id,
            "note": "House ids are global; the ruleset in the URL does not change the auctions."}


# ====================================================================== house auto-detect

def _post_key_match(post: dict, auctions: list["Auction"]) -> bool:
    q, u = post["qty"], post["unit"]
    for a in auctions:
        if a.qty == q and a.unit is not None and abs(a.unit - u) <= 1:
            return True
    return False


def detect_house(posts: list[dict], snapshots: dict[int, tuple[int, list["Auction"]]]) -> list[dict]:
    """Score houses by how many of the player's logged posts appear as auctions in them.

    posts: [{t, item_id, qty, unit}] from the addon log. snapshots: {house: (snapshot_time, auctions)}.
    A post counts for a house when a snapshot taken after the post contains an auction with the
    same item, quantity and per-unit buyout (+-1 copper for rounding). Posts that match several
    houses (a common price) are worth 1/n each, so a unique price is strong evidence."""
    posts = [p for p in posts if p.get("unit")]
    by_house_item = {}
    for h, (_, aucs) in snapshots.items():
        d = defaultdict(list)
        for a in aucs:
            d[a.item].append(a)
        by_house_item[h] = d
    score = defaultdict(float)
    hits = defaultdict(int)
    usable = 0
    for p in posts:
        matched = [h for h, (st, _) in snapshots.items()
                   if st >= p["t"] and _post_key_match(p, by_house_item[h].get(p["item_id"], []))]
        if any(st >= p["t"] for st, _ in snapshots.values()):
            usable += 1
        for h in matched:
            score[h] += 1 / len(matched)
            hits[h] += 1
    ranked = sorted(({"house": h, "score": round(score[h], 2), "matched_posts": hits[h],
                      "faction": KNOWN_FACTIONS.get(h)} for h in snapshots), key=lambda r: -r["score"])
    return {"usable_posts": usable, "ranking": ranked,
            "best": ranked[0]["house"] if ranked and ranked[0]["score"] >= 1 and
            (len(ranked) == 1 or ranked[0]["score"] >= 2 * ranked[1]["score"]) else None}


def detect_house_live(cfg, posts: list[dict], max_age_h: int = 48, client: BlizzardClient | None = None,
                      log=print) -> dict:
    """Fetch the current snapshot of each candidate house and run detect_house on recent posts.
    Candidates: houses of the factions seen in the log, plus Blackwater (all houses if unknown)."""
    cutoff = time.time() - max_age_h * 3600
    posts = [p for p in posts if p["t"] >= cutoff and p.get("unit")]
    if not posts:
        return {"usable_posts": 0, "ranking": [], "best": None,
                "message": f"No 'post' entries with a price in the last {max_age_h}h. Post something in game, "
                           "/reload, then run Import log and Detect house."}
    client = client or BlizzardClient(cfg)
    factions = {p.get("faction") for p in posts if p.get("faction")} or {cfg.house_faction}
    cands = [h for h in candidate_houses() if KNOWN_FACTIONS[h] in factions or KNOWN_FACTIONS[h] == "Blackwater"]
    items = {p["item_id"] for p in posts}
    snaps = {}
    for h in cands:
        try:
            data, headers = client.auctions(cfg.ruleset_id, h)
        except ApiError as e:
            log(f"house {h}: {e}")
            continue
        aucs = [a for a in normalize(data.get("auctions") or []) if a.item in items]
        com = data.get("commodities")
        if com and not isinstance(com, list):
            com = client.commodities(cfg.ruleset_id, h)
        aucs += [a for a in normalize(com or [], commodity=True) if a.item in items]
        snaps[h] = (_http_time(headers) or int(time.time()), aucs)
        log(f"house {h}: {len(aucs)} auctions of your posted items")
    res = detect_house(posts, snaps)
    res["checked_at"] = int(time.time())
    res["posts_considered"] = len(posts)
    return res


# ====================================================================== snapshots

@dataclass(frozen=True)
class Auction:
    id: int
    item: int
    qty: int
    unit: int | None     # copper per unit; None = bid-only (no buyout)
    tl: str              # S/M/L/V/?
    commodity: bool = False


def normalize(raw_auctions: list, commodity: bool = False) -> list[Auction]:
    out = []
    for a in raw_auctions or []:
        try:
            item = a["item"]["id"] if isinstance(a.get("item"), dict) else a["item"]
            qty = int(a.get("quantity") or 1)
            if a.get("unit_price"):
                unit, com = int(a["unit_price"]), True
            elif a.get("buyout"):
                unit, com = int(a["buyout"]) // max(qty, 1), commodity
            else:
                unit, com = None, commodity
            out.append(Auction(int(a["id"]), int(item), qty, unit, TIME_LEFT.get(a.get("time_left"), "?"), com))
        except (KeyError, TypeError, ValueError):
            continue
    return out


FRAME_COLS = ["id", "item", "qty", "unit", "tl", "com"]
_TL_CODE = {"SHORT": "S", "MEDIUM": "M", "LONG": "L", "VERY_LONG": "V"}


def snapshot_frame(payload: dict) -> pd.DataFrame:
    """Raw payload ({auctions, commodities}) -> one row per auction:
    id, item, qty, unit (float copper per unit, NaN = bid-only), tl (S/M/L/V/?), com (commodity).
    Items: unit = buyout / quantity (integer division). Commodities: unit = unit_price."""
    parts = []
    for key, is_com in (("auctions", False), ("commodities", True)):
        raw = payload.get(key) or []
        if not raw:
            continue
        ids = [a.get("id") for a in raw]
        items = [(a.get("item") or {}).get("id") if isinstance(a.get("item"), dict) else a.get("item")
                 for a in raw]
        qty = [a.get("quantity") or 1 for a in raw]
        up = [a.get("unit_price") for a in raw]
        bo = [a.get("buyout") for a in raw]
        tl = [_TL_CODE.get(a.get("time_left"), "?") for a in raw]
        df = pd.DataFrame({"id": ids, "item": items, "qty": qty, "up": up, "bo": bo, "tl": tl})
        df = df.dropna(subset=["id", "item"])
        q = df["qty"].astype("int64").clip(lower=1)
        upf = pd.to_numeric(df["up"], errors="coerce")
        bof = pd.to_numeric(df["bo"], errors="coerce")
        unit = upf.where(upf > 0, np.floor(bof.where(bof > 0) / q))
        parts.append(pd.DataFrame({"id": df["id"].astype("int64"), "item": df["item"].astype("int64"),
                                   "qty": q, "unit": unit.astype(float), "tl": df["tl"],
                                   "com": is_com | (upf > 0)}))
    if not parts:
        return pd.DataFrame({c: pd.Series(dtype=t) for c, t in
                             zip(FRAME_COLS, ["int64", "int64", "int64", "float64", "object", "bool"])})
    return pd.concat(parts, ignore_index=True).drop_duplicates("id", keep="last")


def frame_from_auctions(auctions: list["Auction"]) -> pd.DataFrame:
    """Test helper: list of Auction -> snapshot frame."""
    return pd.DataFrame({"id": [a.id for a in auctions], "item": [a.item for a in auctions],
                         "qty": [a.qty for a in auctions],
                         "unit": [np.nan if a.unit is None else float(a.unit) for a in auctions],
                         "tl": [a.tl for a in auctions], "com": [a.commodity for a in auctions]}).astype(
        {"id": "int64", "item": "int64", "qty": "int64", "unit": "float64", "com": "bool"})


def snapshot_auctions(payload: dict) -> list[Auction]:
    """Auctions from a raw payload as Auction objects (used by house detection on filtered items)."""
    return normalize(payload.get("auctions")) + normalize(payload.get("commodities") or [], commodity=True)


def _wq_by_item(df: pd.DataFrame, p: float, price="unit", qty="qty", key="item") -> pd.Series:
    """Quantity-weighted percentile per item: first price where cumulative qty reaches p * total.
    df must be sorted by (key, price)."""
    cum = df.groupby(key, sort=False)[qty].cumsum()
    tot = df.groupby(key, sort=False)[qty].transform("sum")
    return df.loc[cum >= p * tot - 1e-9].groupby(key)[price].first()


def derive_rows(prev: pd.DataFrame | None, cur: pd.DataFrame, zeit: str) -> pd.DataFrame:
    """One CSV row per item: order-book stats from `cur`, flow columns from the prev -> cur diff.
    Pass prev=None when there is no usable previous snapshot (first run or gap too long).
    Items that sold out (in prev, gone from cur) get a row with stueck=0 so their sales count."""
    g = cur.groupby("item")
    out = pd.DataFrame({"stueck": g["qty"].sum(), "auktionen": g.size()})
    out["stueck_ohne_sofortkauf"] = cur[cur["unit"].isna()].groupby("item")["qty"].sum()
    pr = cur[cur["unit"].notna()].sort_values(["item", "unit"], kind="stable")
    mn = pr.groupby("item")["unit"].min()
    out["min"] = mn
    out["p10"], out["p25"], out["median"] = (_wq_by_item(pr, p) for p in (0.10, 0.25, 0.50))
    pr_min = pr["item"].map(mn)
    out["stueck_bis_5pct"] = pr[pr["unit"] <= pr_min * 1.05].groupby("item")["qty"].sum()
    if prev is not None:
        flow = _flow_frame(prev, cur)
        out = out.join(flow, how="outer")
    out = out.sort_index()
    for c in ("stueck", "auktionen", "stueck_ohne_sofortkauf", "stueck_bis_5pct"):
        out[c] = out[c].fillna(0)
    out.index.name = "item_id"
    out = out.reset_index()
    out.insert(0, "zeit_utc", zeit)
    for c in CSV_COLUMNS:
        if c not in out:
            out[c] = np.nan
        if c != "zeit_utc":
            out[c] = out[c].round().astype("Int64")
    return out[CSV_COLUMNS]


def _flow_frame(prev: pd.DataFrame, cur: pd.DataFrame) -> pd.DataFrame:
    m = prev.merge(cur[["id", "qty", "unit"]], on="id", how="left", suffixes=("_p", "_c"), indicator=True)
    new = cur[~cur["id"].isin(prev["id"])]
    stayed = m[m["_merge"] == "both"]
    gone = m[m["_merge"] == "left_only"].copy()
    items = pd.Index(sorted(set(prev["item"]) | set(cur["item"])), name="item")
    f = pd.DataFrame(index=items)

    # partial buys: a listing still there with fewer units
    d = (stayed["qty_p"] - stayed["qty_c"]).clip(lower=0)
    part = stayed.assign(d=d)[d > 0]
    f["teilverkauf"] = part.groupby("item")["d"].sum()
    f["neu_stueck"] = new.groupby("item")["qty"].sum()

    # withdrawn first (as the public repo's sammeln.py does): a long commodity listing priced above the
    # cheapest one that stayed was cancelled, not bought, and is never a relist candidate
    stayed_min = stayed[stayed["unit_c"].notna()].groupby("item")["unit_c"].min()
    longg = gone["tl"].isin(LONG_BUCKETS)
    sm = gone["item"].map(stayed_min)
    wd = longg & gone["com"].astype(bool) & gone["unit_p"].notna() & sm.notna() & (gone["unit_p"] > sm)
    f["zurueckgezogen"] = gone[wd].groupby("item")["qty_p"].sum()
    gone = gone[~wd].copy()

    # relisted: gone listing matched by a new one with the same item + quantity, long buckets first
    gone["order"] = gone["tl"].map({"L": 0, "V": 0, "?": 0, "M": 1, "S": 2}).fillna(0)
    gone = gone.sort_values(["item", "qty_p", "order"], kind="stable")
    gone["rank"] = gone.groupby(["item", "qty_p"]).cumcount()
    pool = new.groupby(["item", "qty"]).size().rename("pool")
    gone = gone.join(pool, on=["item", "qty_p"])
    gone["relisted"] = gone["rank"] < gone["pool"].fillna(0)
    f["umgestellt"] = gone[gone["relisted"]].groupby("item")["qty_p"].sum()
    um = gone[~gone["relisted"]]
    longb = um["tl"].isin(LONG_BUCKETS)
    lang = um[longb]
    f["weg_lang"] = lang.groupby("item")["qty_p"].sum()
    f["weg_mittel"] = um[um["tl"] == "M"].groupby("item")["qty_p"].sum()
    f["weg_kurz"] = um[um["tl"] == "S"].groupby("item")["qty_p"].sum()
    for c in ("teilverkauf", "neu_stueck", "umgestellt", "zurueckgezogen", "weg_lang", "weg_mittel", "weg_kurz"):
        f[c] = f[c].fillna(0)
    f["verkauf_schaetzung"] = f["weg_lang"] + f["teilverkauf"]

    # prices of the estimated sales (previous per-unit price)
    sales = pd.concat([part[part["unit_p"].notna()][["item", "unit_p", "d"]].rename(columns={"d": "q"}),
                       lang[lang["unit_p"].notna()][["item", "unit_p", "qty_p"]].rename(columns={"qty_p": "q"})])
    sales = sales.sort_values(["item", "unit_p"], kind="stable")
    f["verkauf_preis_median"] = _wq_by_item(sales, 0.5, price="unit_p", qty="q")
    f["verkauf_preis_min"] = sales.groupby("item")["unit_p"].min()
    f["verkauf_umsatz"] = (sales["unit_p"] * sales["q"]).groupby(sales["item"]).sum()
    return f


def append_csv(folder: Path, rows: pd.DataFrame) -> Path | None:
    if rows is None or len(rows) == 0:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{rows['zeit_utc'].iloc[0][:10]}.csv"
    new = not path.exists() or path.stat().st_size == 0
    rows.to_csv(path, mode="a", header=new, index=False, lineterminator="\n")
    return path


# ====================================================================== collect

def _state_path(folder: Path) -> Path:
    return folder / "_collector_state.json"


def load_state(folder: Path) -> dict:
    try:
        return json.loads(_state_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(folder: Path, state: dict):
    tmp = _state_path(folder).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, _state_path(folder))


def _http_time(headers: dict) -> int | None:
    v = headers.get("last-modified")
    if not v:
        return None
    try:
        return int(parsedate_to_datetime(v).timestamp())
    except (TypeError, ValueError):
        return None


def process_snapshot(folder: Path, payload: dict, snap_time: int, fetched: int, max_gap_min: int,
                     body_hash: str = "") -> dict:
    """Store a raw payload, diff it against the previous one and append CSV rows.
    Separate from the HTTP part so it can be tested with synthetic snapshots."""
    folder.mkdir(parents=True, exist_ok=True)
    state = load_state(folder)
    if (state.get("last_modified") and state["last_modified"] == snap_time) or \
            (body_hash and state.get("hash") == body_hash):
        return {"status": "unchanged", "snapshot": snap_time}

    raw_dir = folder / "raw"
    raw_dir.mkdir(exist_ok=True)
    raw_file = raw_dir / (datetime.fromtimestamp(snap_time, timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".json.gz")
    tmp = raw_file.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump({**payload, "last_modified": snap_time, "fetched": fetched}, f)
    os.replace(tmp, raw_file)

    prev, gap_min = None, None
    prev_file = state.get("raw_file")
    if prev_file and (raw_dir / prev_file).exists() and state.get("last_modified"):
        gap_min = (snap_time - state["last_modified"]) / 60
        if 0 < gap_min <= max_gap_min:
            with gzip.open(raw_dir / prev_file, "rt", encoding="utf-8") as f:
                prev = snapshot_frame(json.load(f))
    cur = snapshot_frame(payload)
    zeit = datetime.fromtimestamp(fetched, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    rows = derive_rows(prev, cur, zeit)
    csv_path = append_csv(folder, rows)
    result = {"status": "ok", "snapshot": snap_time, "fetched": fetched, "auctions": len(cur),
              "items": len(rows), "csv": str(csv_path), "with_sales": prev is not None,
              "gap_min": round(gap_min, 1) if gap_min is not None else None,
              "est_sold_units": int(rows["verkauf_schaetzung"].sum()) if prev is not None else None}
    save_state(folder, {"last_modified": snap_time, "hash": body_hash, "raw_file": raw_file.name,
                        "last_run": fetched, "last_result": result})
    return result


def prune_raw(folder: Path, keep_hours: int):
    """Raw snapshots are only needed for the next diff (and debugging); the CSVs are what's kept."""
    cutoff = time.time() - keep_hours * 3600
    state = load_state(folder)
    for f in (folder / "raw").glob("*.json.gz"):
        if f.stat().st_mtime < cutoff and f.name != state.get("raw_file"):
            f.unlink(missing_ok=True)


def fetch_house(cfg, client: BlizzardClient, house_id: int, if_modified_since: int | None = None):
    """-> (payload {auctions, commodities}, snapshot_time, body_hash), or (None, None, None) on 304."""
    data, headers = client.auctions(cfg.ruleset_id, house_id, if_modified_since)
    if headers.get("status") == "304":
        return None, None, None
    com = data.get("commodities")
    if com and not isinstance(com, list):          # an href: the commodities live at /commodities
        com = client.commodities(cfg.ruleset_id, house_id)
    payload = {"auctions": data.get("auctions") or [], "commodities": com or []}
    return payload, _http_time(headers) or int(time.time()), headers.get("x-body-sha1", "")


def collect_house(cfg, house_id: int, client: BlizzardClient | None = None, log=print) -> dict:
    client = client or BlizzardClient(cfg)
    folder = cfg.market_dir(house_id)
    st = load_state(folder)
    payload, snap_time, body_hash = fetch_house(cfg, client, house_id, st.get("last_modified"))
    fetched = int(time.time())
    if payload is None or st.get("last_modified") == snap_time or (body_hash and st.get("hash") == body_hash):
        if st:
            st["last_check"] = fetched
            save_state(folder, st)
        lm = st.get("last_modified") or snap_time
        log(f"house {house_id}: unchanged since {datetime.fromtimestamp(lm, timezone.utc):%H:%M} UTC, skipped")
        return {"status": "unchanged", "house": house_id, "snapshot": lm}
    res = process_snapshot(folder, payload, snap_time, fetched, cfg.max_gap_min, body_hash)
    prune_raw(folder, cfg.keep_raw_hours)
    log(f"house {house_id}: {res.get('auctions', 0):,} auctions, {res.get('items', 0):,} items -> {res.get('csv')}"
        + ("" if res.get("with_sales") else " (no usable previous snapshot: sales columns empty this hour)"))
    return {**res, "house": house_id}


def collect(cfg, log=print) -> list[dict]:
    client = BlizzardClient(cfg)
    out = []
    for h in cfg.collect_list:
        try:
            out.append(collect_house(cfg, int(h), client, log))
        except ApiError as e:
            log(f"house {h}: {e}")
            out.append({"status": "error", "house": h, "error": str(e)})
    return out


def find_house(cfg, item_id: int, unit: int, qty: int | None = None, tol: int = 3,
               houses: list[int] | None = None, client: BlizzardClient | None = None, log=print) -> dict:
    """Which house has an auction of item_id at this per-unit price (+-tol copper, optional qty)?
    For confirming the player's house: post one distinctive auction by hand, wait for the next
    hourly update (around minute 23), then run this."""
    client = client or BlizzardClient(cfg)
    houses = houses or candidate_houses(cfg.house_faction)
    found = []
    for h in houses:
        try:
            payload, snap_time, _ = fetch_house(cfg, client, int(h))
        except ApiError as e:
            log(f"house {h}: {e}")
            continue
        hits = [a for a in snapshot_auctions(payload) if a.item == item_id and a.unit is not None
                and abs(a.unit - unit) <= tol and (qty is None or a.qty == qty)]
        when = datetime.fromtimestamp(snap_time, timezone.utc).strftime("%H:%M UTC")
        log(f"house {h} ({HOUSE_FACTIONS.get(int(h), '?')}, data from {when}): "
            + (f"{len(hits)} matching auction(s): " + ", ".join(f"{a.qty}x @ {a.unit}c" for a in hits[:5])
               if hits else "no match"))
        found.append({"house": int(h), "faction": HOUSE_FACTIONS.get(int(h)), "snapshot": snap_time,
                      "matches": [{"id": a.id, "qty": a.qty, "unit": a.unit, "time_left": a.tl} for a in hits]})
    match = [f["house"] for f in found if f["matches"]]
    return {"item_id": item_id, "unit": unit, "qty": qty, "tol": tol, "houses": found,
            "result": match[0] if len(match) == 1 else None, "matching_houses": match}
