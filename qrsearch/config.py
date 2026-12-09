"""Configuration loading (TOML) with sensible defaults."""

from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import airports

CABINS = ("economy", "premium", "business", "first")
EXAMPLE_CONFIG = Path(__file__).with_name("config.example.toml")


@dataclass
class BrowserConfig:
    channel: str = "chrome"  # installed Google Chrome; "" = Playwright's bundled Chromium
    executable_path: str = ""
    headless: bool = False
    profile_dir: str = "browser-profile"
    locale: str = "en-US"
    slow_mo_ms: int = 0


@dataclass
class SiteConfig:
    base_url: str = "https://www.qatarairways.com"
    login_url: str = "{base}/en/Privilege-Club/loginpage.html"
    member_check_url: str = "{base}/en-us/Privilege-Club/postLogin/dashboardqrpcuser.html"
    award_calendar_url: str = "{base}/en-us/Privilege-Club/postLogin/dashboardqrpcuser/award-flight-finder.html"
    search_url: str = (
        "{base}/app/booking/flight-selection?widget=QR&searchType=F&addTaxToFare=Y&minPurTime=0"
        "&upsellCallId=&allowRedemption=Y&flexibleDate=off&bookingClass={booking_class}&tripType=O"
        "&selLang=en&fromStation={origin}&toStation={destination}&departing={date}"
        "&adults={adults}&children=0&infants=0&ofw=0&teenager=0"
    )
    cabin_codes: dict[str, str] = field(
        default_factory=lambda: {"economy": "E", "premium": "E", "business": "B", "first": "F"}
    )
    # Responses worth recording (besides any JSON fetch/XHR) and how to tell them apart.
    capture_pattern: str = r"/dapi/|/bff/"
    offers_pattern: str = r"flight-offers|air-bounds|flight-search/(?:search|offers)"
    calendar_pattern: str = r"calendar"
    login_markers: list[str] = field(default_factory=lambda: ["loginpage", "/login", "signin", "sign-in"])
    logged_in_texts: list[str] = field(default_factory=lambda: ["Log out", "Logout", "Sign out"])
    blocked_markers: list[str] = field(
        default_factory=lambda: [
            "Access Denied",
            "You don't have permission to access",
            "Request unsuccessful",
            "Pardon Our Interruption",
        ]
    )


@dataclass
class SearchConfig:
    mode: str = "auto"  # auto | ui | api
    adults: int = 1
    page_timeout_s: float = 60
    settle_s: float = 2.5
    api_timeout_s: float = 45
    ui_every: int = 40  # in auto mode, load the real booking page every N searches (refreshes the learned request)


@dataclass
class RateConfig:
    min_delay_s: float = 8.0
    jitter_s: float = 7.0
    max_per_hour: int = 240
    max_per_day: int = 1500
    long_pause_every: int = 40
    long_pause_s: float = 120.0
    error_backoff_s: float = 60.0
    max_backoff_s: float = 1800.0
    max_consecutive_errors: int = 6


@dataclass
class IndexConfig:
    booking_window_days: int = 355
    near_term_days: int = 21
    near_term_ttl_hours: float = 24
    offers_ttl_hours: float = 168
    calendar_ttl_hours: float = 72
    use_calendar: bool = True
    verify_per_day: int = 200  # end-to-end confirmations of stitched connections (legs groups with verify)
    order: str = "date"  # date | route
    replan_every: int = 25
    min_connection_minutes: int = 60
    max_connection_minutes: int = 1440
    keep_raw: str = "latest"  # latest | all | none
    keep_history: bool = False


@dataclass
class ClassifyConfig:
    saver_patterns: list[str] = field(
        default_factory=lambda: [r"off[-_ ]?peak", r"peak", r"saver", r"classic", r"privilege[-_ ]?deal", r"\bq1\b"]
    )
    flexi_patterns: list[str] = field(default_factory=lambda: [r"flexi", r"\bq2\b", r"standard", r"flexible"])
    saver_max_ratio: float = 1.6
    flexi_min_ratio: float = 1.8


@dataclass
class GroupConfig:
    name: str
    origins: list[str]
    destinations: list[str]
    mode: str = "od"  # od | legs
    hub: str = airports.HUB
    cabins: list[str] = field(default_factory=lambda: ["business"])
    directions: str = "outbound"  # outbound | inbound | both
    verify: bool = False
    start: str = ""
    end: str = ""
    enabled: bool = True
    priority: int = 0


@dataclass
class NotifyConfig:
    webhook_url: str = ""
    kind: str = "ntfy"  # ntfy | discord | slack | json
    cabins: list[str] = field(default_factory=lambda: ["business"])
    min_seats: int = 1
    origins: list[str] = field(default_factory=list)
    destinations: list[str] = field(default_factory=list)


@dataclass
class Config:
    root: Path
    path: Path | None = None
    data_dir: Path = Path("data")
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    site: SiteConfig = field(default_factory=SiteConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    rate: RateConfig = field(default_factory=RateConfig)
    index: IndexConfig = field(default_factory=IndexConfig)
    classify: ClassifyConfig = field(default_factory=ClassifyConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    regions: dict[str, list[str]] = field(default_factory=dict)
    groups: list[GroupConfig] = field(default_factory=list)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "qrsearch.db"

    @property
    def profile_path(self) -> Path:
        p = Path(self.browser.profile_dir).expanduser()
        return p if p.is_absolute() else self.data_dir / p

    def url(self, name: str, **params: Any) -> str:
        template = getattr(self.site, name)
        return template.format(base=self.site.base_url.rstrip("/"), **params)

    def expand(self, tokens: Any) -> list[str]:
        return airports.expand(tokens, self.regions)

    def group(self, name: str) -> GroupConfig:
        for g in self.groups:
            if g.name == name:
                return g
        raise KeyError(f"No group named {name!r} (have: {', '.join(g.name for g in self.groups) or 'none'})")


def _build(cls: type, data: dict[str, Any], section: str) -> Any:
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown setting(s) in [{section}]: {', '.join(sorted(unknown))}")
    return cls(**data)


def _validate(cfg: Config) -> None:
    if cfg.search.mode not in ("auto", "ui", "api"):
        raise ValueError("search.mode must be auto, ui or api")
    if cfg.index.order not in ("date", "route"):
        raise ValueError("index.order must be date or route")
    if cfg.index.keep_raw not in ("latest", "all", "none"):
        raise ValueError("index.keep_raw must be latest, all or none")
    names = set()
    for g in cfg.groups:
        if g.name in names:
            raise ValueError(f"Duplicate group name {g.name!r}")
        names.add(g.name)
        if g.mode not in ("od", "legs"):
            raise ValueError(f"group {g.name}: mode must be 'od' or 'legs'")
        if g.directions not in ("outbound", "inbound", "both"):
            raise ValueError(f"group {g.name}: directions must be outbound, inbound or both")
        for c in g.cabins:
            if c not in CABINS:
                raise ValueError(f"group {g.name}: unknown cabin {c!r} (use {', '.join(CABINS)})")
        if not g.cabins:
            raise ValueError(f"group {g.name}: needs at least one cabin")
        # Fail early on typos in region names / codes.
        cfg.expand(g.origins)
        cfg.expand(g.destinations)
        g.hub = g.hub.upper()


def load_config(path: str | Path | None = None) -> Config:
    """Load ``config.toml`` (or the given path). Missing file => defaults."""
    if path is None:
        env_path = os.environ.get("QRSEARCH_CONFIG")
        path = Path(env_path) if env_path else Path("config.toml")
    path = Path(path).expanduser()
    data: dict[str, Any] = {}
    if path.exists():
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        root = path.resolve().parent
    else:
        root = Path.cwd()
        path = None

    cfg = Config(root=root, path=path)
    data_dir = Path(str(data.pop("data_dir", "data"))).expanduser()
    cfg.data_dir = data_dir if data_dir.is_absolute() else root / data_dir
    sections = {
        "browser": BrowserConfig,
        "site": SiteConfig,
        "search": SearchConfig,
        "rate_limit": RateConfig,
        "index": IndexConfig,
        "classify": ClassifyConfig,
        "notify": NotifyConfig,
    }
    attr = {"rate_limit": "rate"}
    for section, cls in sections.items():
        if section in data:
            setattr(cfg, attr.get(section, section), _build(cls, data.pop(section), section))
    cfg.regions = {k.upper(): [str(c).upper() for c in v] for k, v in data.pop("regions", {}).items()}
    cfg.groups = [_build(GroupConfig, g, "groups") for g in data.pop("groups", [])]
    if data:
        raise ValueError(f"Unknown top-level setting(s): {', '.join(sorted(data))}")
    if path is None and not cfg.groups:
        cfg.groups = default_groups()
    _validate(cfg)
    return cfg


def default_groups() -> list[GroupConfig]:
    return [
        GroupConfig(
            name="na-asia",
            origins=["NORTH_AMERICA"],
            destinations=["ASIA"],
            mode="legs",
            verify=True,
        )
    ]


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip().removeprefix("export ").strip()] = value
    return values


def credentials(cfg: Config) -> tuple[str, str] | None:
    """Privilege Club credentials from the environment or a .env file next to the config."""
    env = {**_read_dotenv(cfg.root / ".env"), **os.environ}
    user, password = env.get("QR_USERNAME", "").strip(), env.get("QR_PASSWORD", "")
    if user and password:
        return user, password
    return None
