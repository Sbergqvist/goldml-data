"""Companion settings: defaults, then companion/config.toml, then environment variables.

Environment overrides (handy for tests and for keeping secrets out of files):
  BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET   OAuth client from develop.battle.net
  GOLDML_CONFIG       path to an alternative config.toml
  GOLDML_WOW_DIR      WoW Forever install folder (the _forever_ folder)
  GOLDML_ADDON_DIR    where Recs.lua goes (default <wow_dir>/Interface/AddOns/ForeverGoldML)
  GOLDML_OUT_DIR      companion output folder (default companion/out)
  GOLDML_DB           SQLite path (default companion/goldml.db)
  GOLDML_PORT         dashboard port (default 8643)
"""
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

COMPANION_DIR = Path(__file__).resolve().parent
PROJECT_DIR = COMPANION_DIR.parent


@dataclass
class Config:
    # --- Blizzard API (create the client yourself at https://develop.battle.net/access/clients)
    client_id: str = ""
    client_secret: str = ""
    region: str = "eu"                 # eu | us | kr | tw
    locale: str = "en_GB"
    ruleset_id: int = 1                # only used in the URL; house ids are global (verified live)
    # Who you are: ruleset + faction pick the house (one AH per region x ruleset x faction).
    ruleset: str = "normal"            # pvp | normal | roleplay | roleplay_pvp
    faction: str = "Alliance"          # Alliance | Horde | Blackwater
    # House override. 0 = derive from ruleset + faction (normal + Alliance = 111).
    # Verify any time with "python -m companion find-house".
    house_id: int = 0
    house_confirmed: bool = True
    house_note: str = "confirmed by user (ruleset mapping inferred)"
    # Until your house has min_own_hours of collected snapshots, picks are made on this house's
    # data as a proxy (113 = PvP Horde, the public repo history in data/).
    proxy_house: int = 113
    # Below 72h the picks are labelled "early" (dev_72 / level use the hours available). Walk-forward
    # check on house 113's unseen half (24 Nov), gbm + dip filter, profit per 300g round:
    # full week 58.2g | 48h 50.5g | 24h 37.0g | 12h 33.0g (+26.6%, 15/20 rounds) | 6h 12.5g (10/20).
    # 12h is the first point where own-house picks are reliably profitable.
    min_own_hours: int = 12
    # Extra houses to collect besides your own (each into data/<region>-<house>/). Big houses are
    # ~350k auctions per snapshot, so keep this short.
    houses: list = field(default_factory=list)
    max_gap_min: int = 75              # snapshots further apart than this give no sales estimate
    keep_raw_hours: int = 48           # raw .json.gz snapshots older than this are deleted (CSVs are kept)

    # --- paths
    wow_dir: str = r"C:\Program Files (x86)\World of Warcraft\_forever_"
    addon_dir: str = ""                # default: <wow_dir>/Interface/AddOns/ForeverGoldML
    data_root: str = ""                # default: <project>/data ; collector writes <data_root>/<region>-<house>/
    # Extra CSV folders per house, merged with the collector output (relative to the project).
    # <data_root>/repo/<house>/ (the public repo's hourly data, companion/reposync.py) is always merged
    # in too; it fills the hours our own collection misses while the PC is off.
    seed_data: dict = field(default_factory=dict)
    # Houses synced from the public repo each hourly run (it started collecting 111 on 2026-12-01).
    repo_houses: list = field(default_factory=lambda: [111, 113])
    # Your own cloud collector (the cloud/ folder as a public GitHub repo, "user/name"; empty = none).
    cloud_repo: str = ""
    cloud_houses: list = field(default_factory=lambda: [111])
    # Houses whose history is pooled into the gradient-boosting training set besides the picks house.
    train_houses: list = field(default_factory=lambda: [113])
    out_dir: str = ""                  # default: companion/out
    db_path: str = ""                  # default: companion/goldml.db

    # --- model / picks
    forecaster: str = "gbm"            # gbm | timesfm | ensemble  (gbm won the 23 Nov backtest)
    rule: str = "ml_dip_filter"        # ml_dip_filter | ml_expected | ml_cautious
    budget_g: float = 300
    horizon: int = 12
    max_history_days: int = 21         # panel length used for picks (features need 72h, more = better training)
    # Buy picks only for stackable items (commodities: mats, potions, food, ...). Gear, recipes and other
    # one-off items have per-listing prices (random suffixes share an item id), so a "dip" in their
    # min price is often a cheaper variant rather than a bargain; on 24 Nov they took ~205g of 300g in
    # 1-9 unit buys. The backtest scored them well, but it can't see variants.
    commodities_only: bool = True
    # ml_dip_filter: keep a dip (>= 15% under its 72h average) when the model's expected net after
    # the AH cut is at least this. 24 Nov, house 113, stackable items, 110 decision hours; chosen on
    # the first half, unseen second half per 300g round: >= 0% 27.5g | plain dip rule 34.1g |
    # >= -5% 41.8g (+15.7% on gold spent, t=+2.9 vs dip) | >= -10% 40.3g.
    dip_filter_min_net: float = -0.05
    # Expected profit shown for a pick = gold spent x (a + b x the model's expected net). The model's
    # q50 is a median, and dip outcomes are right-skewed, so the median net (+1-3%) far undershoots the
    # mean realized return (+12-16%). Fitted 24 Nov on the first half of 110 backtest hours (house 113,
    # stackable items, this rule): realized = 0.1108 + 0.891 x predicted. On the unseen half it
    # predicted 1,970g vs 2,297g realized (raw model: 392g); per-round error 25g vs 41g raw.
    # Realized here means the backtest's sell model (30% of sales captured, rest dumped 10% under).
    profit_calib_a: float = 0.1108
    profit_calib_b: float = 0.891
    dip_filter_rank: str = "dip"      # fill the budget deepest dip first (as in that test); "model" = expected net
    sell_now_drop: float = 0.08       # "sell now" if the forecast says the price falls at least this much
    sell_now_top: int = 25
    ah_cut: float = 0.05

    # --- dashboard
    port: int = 8643
    auto_mode: bool = False            # collect hourly at auto_minute, then make picks
    auto_minute: int = 30              # snapshots are published around :23 (Last-Modified ~:22:50)

    # ------------------------------------------------------------------ derived paths
    def __post_init__(self):
        self.resolve_house()

    def resolve_house(self):
        if not int(self.house_id or 0):
            self.house_id = derive_house(self.ruleset, self.faction)

    @property
    def house_faction(self) -> str:
        return HOUSE_FACTIONS.get(int(self.house_id)) or self.faction or "Unknown"

    def house_name(self, house_id: int | None = None) -> str:
        h = int(house_id or self.house_id)
        return f"{self.region.upper()}-{h}-{HOUSE_FACTIONS.get(h) or self.faction}"

    @property
    def house_label(self) -> str:
        s = self.house_name()
        return s if self.house_confirmed else s + " (unconfirmed)"

    @property
    def collect_list(self) -> list[int]:
        hs = [int(h) for h in self.houses]
        return hs if int(self.house_id) in hs else [int(self.house_id)] + hs

    def house_dirs(self, house_id: int | None = None) -> list[Path]:
        """CSV folders for one house: collector output first, then the cloud copies (reposync), then seeds."""
        h = int(house_id or self.house_id)
        dirs = [self.market_dir(h), self.data_root_path / "cloud" / str(h), self.data_root_path / "repo" / str(h)] \
            + [_abs(d) for d in self.seed_data.get(str(h), [])]
        seen, out = set(), []
        for d in dirs:
            if d.resolve() not in seen:
                seen.add(d.resolve())
                out.append(d)
        return out

    @property
    def addon_path(self) -> Path:
        if self.addon_dir:
            return Path(self.addon_dir)
        return Path(self.wow_dir) / "Interface" / "AddOns" / "ForeverGoldML"

    @property
    def data_root_path(self) -> Path:
        return _abs(self.data_root) if self.data_root else PROJECT_DIR / "data"

    def market_dir(self, house_id: int | None = None) -> Path:
        return self.data_root_path / f"{self.region.lower()}-{house_id or self.house_id}"

    @property
    def data_dirs(self) -> list[Path]:
        return self.house_dirs()

    @property
    def out_path(self) -> Path:
        return _abs(self.out_dir) if self.out_dir else COMPANION_DIR / "out"

    @property
    def db_file(self) -> Path:
        return _abs(self.db_path) if self.db_path else COMPANION_DIR / "goldml.db"

    @property
    def has_credentials(self) -> bool:
        return bool(self.client_id and self.client_secret)


HOUSE_FACTIONS = {**{h: "Alliance" for h in (110, 111, 112, 119, 123)},
                  **{h: "Horde" for h in (113, 114, 115, 120, 124)},
                  **{h: "Blackwater" for h in (116, 117, 118, 121, 125)}}
# Live counts on EU, 23 Nov 2026: houses come in (Alliance, Horde, Blackwater) groups per ruleset.
# 113 = PvP Horde was matched against TSM by the data repo; the PvP/Normal labels follow the
# auction volumes, and which of the two small groups is Roleplay vs Roleplay PvP is not known yet.
RULESET_GROUPS = {"pvp": (110, 113, 116), "normal": (111, 114, 117)}
RP_GROUPS = ((119, 120, 121), (123, 124, 125))         # roleplay / roleplay_pvp, order unconfirmed
EMPTY_HOUSES = {112, 115, 118}                         # 0 auctions
_FI = {"Alliance": 0, "Horde": 1, "Blackwater": 2}


def derive_house(ruleset: str, faction: str) -> int:
    """House id for a ruleset + faction. For the two roleplay rulesets the mapping is not known yet,
    so this returns the first candidate (left unconfirmed; verify with find-house)."""
    fi = _FI.get(str(faction).capitalize(), 0)
    rs = str(ruleset).lower().replace(" ", "_").replace("-", "_")
    if rs in RULESET_GROUPS:
        return RULESET_GROUPS[rs][fi]
    if rs in ("roleplay", "rp", "roleplay_pvp", "rp_pvp", "rppvp"):
        return RP_GROUPS[0][fi]
    return RULESET_GROUPS["pvp"][fi]


def candidate_houses(faction: str | None = None) -> list[int]:
    """Non-empty houses of a faction (all non-empty houses if faction is None)."""
    return [h for h, f in sorted(HOUSE_FACTIONS.items())
            if h not in EMPTY_HOUSES and (faction is None or f == faction)]


def _abs(p: str) -> Path:
    p = Path(p)
    return p if p.is_absolute() else PROJECT_DIR / p


_ENV = {"BLIZZARD_CLIENT_ID": "client_id", "BLIZZARD_CLIENT_SECRET": "client_secret",
        "GOLDML_WOW_DIR": "wow_dir", "GOLDML_ADDON_DIR": "addon_dir", "GOLDML_OUT_DIR": "out_dir",
        "GOLDML_DB": "db_path", "GOLDML_PORT": "port", "GOLDML_DATA_ROOT": "data_root",
        "GOLDML_HOUSE": "house_id"}
_INT = {"port", "house_id"}


def config_file() -> Path:
    return Path(os.environ.get("GOLDML_CONFIG") or COMPANION_DIR / "config.toml")


def load_config(path: str | Path | None = None) -> Config:
    cfg = Config()
    data = {}
    p = Path(path) if path else config_file()
    if p.exists():
        with open(p, "rb") as f:
            data = tomllib.load(f)
        valid = {f.name: f for f in fields(Config)}
        for k, v in data.items():
            if k not in valid:
                raise ValueError(f"Unknown setting in {p}: {k}")
            setattr(cfg, k, v)
    for env, attr in _ENV.items():
        v = os.environ.get(env)
        if not v and env.startswith("BLIZZARD_") and not getattr(cfg, attr):
            v = _user_env_registry(env)       # set with setx after this process started
        if v:
            setattr(cfg, attr, int(v) if attr in _INT else v)
    explicit = (p.exists() and "house_id" in data) or bool(os.environ.get("GOLDML_HOUSE"))
    cfg.house_id = int(cfg.house_id or 0) if explicit else 0
    cfg.resolve_house()
    # pasted credentials often carry whitespace, which makes the token call fail with 401
    cfg.client_id, cfg.client_secret = (cfg.client_id or "").strip(), (cfg.client_secret or "").strip()
    return cfg


def _user_env_registry(name: str) -> str | None:
    """Read a user environment variable from HKCU\\Environment (Windows only)."""
    if os.name != "nt" or os.environ.get("GOLDML_NO_REGISTRY"):
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return None
