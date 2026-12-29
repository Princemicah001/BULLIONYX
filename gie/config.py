from enum import Enum
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Load process-level feature flags from the repository's private .env file.
# Pydantic reads .env values for Settings, but os.getenv() in guarded execution
# paths does not. Keep real shell variables higher priority than .env values.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ENV_FILE = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=PROJECT_ENV_FILE, override=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    database_url: str = "postgresql://gie:gie_local_password_change_me@localhost:5434/gie"
    data_dir: Path = Path("./data")
    max_download_mb: int = 60
    max_documents_per_run: int = 250
    acquisition_concurrency: int = 4
    extraction_concurrency: int = 4
    request_timeout_seconds: int = 35
    per_domain_delay_seconds: float = 2.0
    user_agent: str = "GoldIntelligenceResearchBot/0.1 (+mailto:research-contact@example.com)"
    playwright_headless: bool = True
    respect_robots_txt: bool = True
    allow_unverified_license_downloads: bool = False
    ocr_enabled: bool = True
    ocr_languages: str = "eng"
    ocr_dpi: int = 200
    ocr_max_pages: int = 500
    ocr_min_page_chars: int = 30
    openalex_api_key: str = ""
    openalex_content_api_enabled: bool = False
    openalex_mailto: str = ""
    crossref_mailto: str = ""
    fred_api_key: str = ""
    bls_api_key: str = ""  # BLS Public Data API v2 key is free; v1 works without it at lower limits
    bea_api_key: str = ""  # BEA Data API UserID is free; no paid subscription required
    twelve_data_api_key: str = ""
    embedding_dimension: int = 384
    embedding_api_key: str = ""
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_model: str = "text-embedding-3-small"
    embedding_batch_size: int = 64
    embedding_timeout_seconds: int = 45
    llm_provider: str = "groq"
    groq_api_key: str = Field(default="", validation_alias=AliasChoices("GROQ_API_KEY"))
    llm_api_key: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "openai/gpt-oss-20b"
    # Retained only to detect/reject unsafe multi-account pooling. Configure
    # exactly one active Groq account key for this BULLIONYX deployment.
    groq_api_keys: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("GROQ_API_KEYS", "LLM_API_KEYS"),
    )
    groq_api_key_1: str = Field(
        default="", validation_alias=AliasChoices("GROQ_API_KEY_1", "LLM_API_KEY_1")
    )
    groq_api_key_2: str = Field(
        default="", validation_alias=AliasChoices("GROQ_API_KEY_2", "LLM_API_KEY_2")
    )
    groq_api_key_3: str = Field(
        default="", validation_alias=AliasChoices("GROQ_API_KEY_3", "LLM_API_KEY_3")
    )
    groq_api_key_4: str = Field(
        default="", validation_alias=AliasChoices("GROQ_API_KEY_4", "LLM_API_KEY_4")
    )
    rag_top_k: int = 8
    rag_min_score: float = 0.15
    rag_fusion_k: int = 60
    rag_vector_weight: float = 1.0
    rag_text_weight: float = 1.0
    rag_max_per_document: int = 2
    rag_max_per_domain: int = 3
    rag_context_char_limit: int = 14000
    rag_llm_timeout_seconds: int = 60

    # Groq-powered XAUUSD trader and account-owner console
    ai_trader_enabled: bool = True
    ai_min_confidence: float = 0.70
    ai_max_stop_atr: float = 3.5
    ai_analysis_interval_seconds: int = 900
    ai_news_refresh_seconds: int = 1800
    ai_news_poll_seconds: int = 300
    ai_llm_timeout_seconds: int = 45
    ai_min_review_interval_seconds: int = 300
    ai_position_review_interval_seconds: int = 1800
    ai_exit_min_confidence: float = 0.80
    ai_event_atr_fraction: float = 0.35
    # Leave a deliberate 10–20% reserve under the published GPT-OSS 20B
    # baseline. Operators can override these with verified organization
    # limits from the Groq console; do not configure above that entitlement.
    ai_org_max_rpm: int = 8
    ai_org_max_rpd: int = 90
    ai_org_max_tpm: int = 7200
    ai_org_max_tpd: int = 180000
    ai_max_concurrent_groq_requests: int = 2

    # --- BULLIONYX trading system settings (Stages 3-7) ---
    broker_type: str = "mock"  # mock | mt5_demo | mt5_live
    mt5_path: str | None = None
    mt5_login: int | str | None = None
    mt5_password: str | None = None
    mt5_server: str | None = None  # exact MT5 demo server name from the active account
    mt5_symbol: str = "XAUUSD"
    mt5_symbols: list[str] = ["XAUUSD"]

    # mt5linux (Wine + RPyC bridge on Linux) connection settings
    mt5linux_host: str = Field(
        default="localhost",
        validation_alias=AliasChoices("MT5_LINUX_HOST", "MT5LINUX_HOST", "mt5linux_host"),
    )
    mt5linux_port: int = Field(
        default=18812,
        validation_alias=AliasChoices("MT5_LINUX_PORT", "MT5LINUX_PORT", "mt5linux_port"),
    )
    mt5_request_timeout_seconds: float = 10.0
    mt5_connect_timeout_seconds: float = 30.0
    mt5_initialize_timeout_ms: int = 20000
    mt5_heartbeat_timeout_seconds: float = 5.0
    mt5_order_tick_max_age_seconds: float = 3.0
    mt5_history_lookback_days: int = 365
    mt5_sync_interval_seconds: float = 15.0
    mt5_process_isolation: bool = True
    # MT5 data timestamps may use broker server wall time rather than UTC.
    # Subtract this offset from raw MT5 timestamps to normalize them to UTC.
    mt5_server_utc_offset_hours: float = 0.0

    # Remote control-plane access. Blank token permits loopback-only access.
    api_auth_token: str = ""       # owner/admin token: read + control
    api_read_token: str = ""       # optional read-only token: GET + WebSocket
    api_auth_allow_loopback: bool = True

    # Common Exness demo server names (optional convenience; not required for other brokers)
    exness_demo_servers: list[str] = [
        "Exness-MT5Demo7",
        "Exness-MT5Demo8",
        "Exness-MT5Demo9",
    ]

    # Risk management limits
    max_risk_per_trade_pct: float = 1.0          # % of risk capital per trade (live balance for autonomous demo)
    max_daily_loss_pct: float = 5.0              # % of equity per day
    max_drawdown_pct: float = 10.0               # % peak-to-trough equity drawdown halt
    max_simultaneous_positions: int = 3          # max open positions across all symbols
    max_positions_per_symbol: int = 2            # max open positions per symbol (enables setup + scalp)
    max_total_exposure_pct: float = 20.0         # legacy aggregate cap outside autonomous demo profile
    daily_profit_target_pct: float = 0.0          # 0 disables; autonomous demo profile sets 50%
    require_strategy_confirmation: bool = False  # autonomous demo profile requires a fresh aligned radar trigger
    autonomous_strategy_radar_execution: bool = False  # direct, deterministic candidate-to-order path
    autonomous_demo_risk_profile: str = "standard"
    autonomous_demo_max_free_margin_utilization_pct: float = 80.0  # retain at least 20% free margin
    autonomous_demo_preferred_min_lot: float = 0.10  # preferred minimum only when risk, margin, and broker limits permit it
    autonomous_demo_target_rr_m5: float = 1.50
    autonomous_demo_target_rr_m15: float = 1.75
    autonomous_demo_target_rr_h1: float = 2.00
    autonomous_demo_target_rr_h4: float = 2.50
    autonomous_demo_take_profit_capture_enabled: bool = True
    autonomous_demo_tp_near_target_r: float = 0.10
    autonomous_demo_tp_reversal_r: float = 0.15
    autonomous_demo_max_hold_minutes_m5: float = 90.0
    autonomous_demo_max_hold_minutes_m15: float = 240.0
    autonomous_demo_max_hold_minutes_h1: float = 720.0
    autonomous_demo_max_hold_minutes_h4: float = 2160.0
    exposure_mode: str = "margin"                # "margin" | "notional"
    min_risk_reward_ratio: float = 1.5           # minimum RR to accept
    max_spread_points: float = 50.0              # max spread in MT5 points (point=0.01 -> $0.50)
    max_scalp_spread_points: float = 35.0        # tighter max spread for scalping
    max_slippage_points: float = 10.0            # max slippage / deviation in MT5 points
    max_tick_age_seconds: float = 30.0           # reject stale quotes older than this
    mandatory_stop_loss: bool = True             # every trade must have SL
    require_human_approval: bool = False         # autonomous demo execution still requires both explicit demo flags
    emergency_shutdown: bool = False             # kill switch
    allow_live_trading: bool = False             # explicit gate before mt5_live is ever permitted
    news_blackout_minutes_before: int = 30       # minutes before high-impact news
    news_blackout_minutes_after: int = 30        # minutes after high-impact news

    # Strategy & autonomous execution (setups + scalping)
    trade_mode: str = "both"                     # "setup" | "scalp" | "both"
    setup_entry_timeframe: str = "M15"
    setup_trend_timeframes: list[str] = ["H1", "H4"]
    scalp_entry_timeframe: str = "M5"
    scalp_trend_timeframes: list[str] = ["M15"]
    scalp_cooldown_seconds: int = 60
    scalp_max_hold_minutes: int = 30
    setup_cooldown_seconds: int = 300
    breakeven_trigger_r: float = 1.0             # move SL to BE once profit reaches +1.0R
    trailing_stop_atr_multiplier: float = 1.5    # trailing stop distance in ATR
    enable_trailing_stop: bool = True
    autonomous_poll_seconds: float = 10.0

    # Journal persistence backend
    journal_backend: str = "auto"                # "auto" | "postgres" | "sqlite"
    journal_sqlite_path: Path = Path("./data/trading_journal.db")

    # Backtesting / forward testing
    backtest_initial_equity: float = 10000.0
    backtest_commission_per_lot: float = 7.0     # USD per lot round turn
    backtest_slippage_points: float = 1.0
    backtest_spread_points: float = 20.0         # realistic XAUUSD spread in points ($0.20)

    @model_validator(mode="after")
    def enforce_xauusd_only(self):
        """This BULLIONYX trading build is exclusively dedicated to XAUUSD."""
        self.mt5_symbol = "XAUUSD"
        self.mt5_symbols = ["XAUUSD"]
        # Keep the existing RAG/research service on the same selected account
        # when deployments use the newer GROQ_API_KEY environment variable.
        if self.groq_api_key and not self.llm_api_key:
            self.llm_api_key = self.groq_api_key
        return self

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def extracted_dir(self) -> Path:
        return self.data_dir / "extracted"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.raw_dir, self.extracted_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)


def apply_autonomous_demo_profile(settings: Settings) -> Settings:
    """Configure continuous deterministic Strategy Brain execution for MT5 DEMO only.

    The live MT5 balance is the capital basis for per-trade sizing and exposure.
    The historical peak-equity drawdown pause is disabled for this profile;
    fresh quote, stop-loss, spread, slippage, exposure and broker execution
    checks remain independently enforced for every order.
    """
    if str(settings.broker_type).strip().lower() != "mt5_demo":
        return settings

    settings.autonomous_demo_risk_profile = "deterministic_strategy_radar_1_to_3_multi"
    settings.autonomous_strategy_radar_execution = True
    settings.max_risk_per_trade_pct = 3.0
    settings.max_daily_loss_pct = 0.0
    settings.max_drawdown_pct = 0.0
    # Zero means no concurrent-position count ceiling in autonomous demo mode.
    # Per-trade risk, live free margin, broker volume rules, and duplicate-event
    # reservations still govern whether each additional XAUUSD order can be placed.
    settings.max_simultaneous_positions = 0
    settings.max_positions_per_symbol = 0
    settings.autonomous_demo_preferred_min_lot = 0.10
    settings.autonomous_demo_take_profit_capture_enabled = True
    # Position volume is recalculated from current balance risk and live free margin for every order.
    settings.autonomous_demo_max_free_margin_utilization_pct = min(
        max(0.0, float(settings.autonomous_demo_max_free_margin_utilization_pct)),
        80.0,
    )
    settings.max_total_exposure_pct = min(max(0.0, float(settings.max_total_exposure_pct)), 10.0)
    # Use realistic timeframe-based target horizons; the radar will never
    # extend a strategy's own target to force a larger reward multiple.
    settings.min_risk_reward_ratio = 1.50
    settings.daily_profit_target_pct = 0.0
    settings.require_strategy_confirmation = True
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings