"""All runtime configuration comes from environment variables (12-factor).

Nothing in here is a secret default: credentials for the core system and any
LLM provider must be supplied by the deployment environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass
class Settings:
    # --- storage -----------------------------------------------------------
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("COPILOT_DATA_DIR", ROOT / "var")))
    policies_dir: Path = field(default_factory=lambda: Path(os.environ.get("COPILOT_POLICIES_DIR", ROOT / "data" / "policies")))
    # Optional overlay that carries change-request policy rules (see docs/CHANGE_REQUEST.md)
    policy_overlay: Path = field(default_factory=lambda: Path(os.environ.get("COPILOT_POLICY_OVERLAY", ROOT / "data" / "policy_overlay.json")))
    # Starr's provider-network list: how a workbench upload learns whether its hospital is in network (the eval hook says so itself)
    network_hospitals: Path = field(default_factory=lambda: Path(os.environ.get("COPILOT_NETWORK_HOSPITALS", ROOT / "data" / "network_hospitals.json")))

    # --- test hook ---------------------------------------------------------
    # The automated-test hook POST /api/eval/claims is only mounted when this is true.
    enable_eval_hook: bool = field(default_factory=lambda: _flag("ENABLE_EVAL_HOOK"))

    # --- core system (SOAP) --------------------------------------------------
    core_url: str = field(default_factory=lambda: os.environ.get("CORE_URL", "https://d1zpa9eaxy19y4.cloudfront.net/core"))
    core_user: str = field(default_factory=lambda: os.environ.get("CORE_USER", ""))
    core_password: str = field(default_factory=lambda: os.environ.get("CORE_PASSWORD", ""))
    core_timeout_s: float = field(default_factory=lambda: float(os.environ.get("CORE_TIMEOUT_S", "30")))
    # When true, decisions are pushed to the core automatically after adjudication.
    # Default off: officers (or the eval hook) trigger the push.
    core_auto_push: bool = field(default_factory=lambda: _flag("CORE_AUTO_PUSH"))

    # --- extraction -----------------------------------------------------------
    # ocr engine: "rapidocr" (local, no data leaves the box).
    ocr_engine: str = field(default_factory=lambda: os.environ.get("OCR_ENGINE", "rapidocr"))
    ocr_dpi: int = field(default_factory=lambda: int(os.environ.get("OCR_DPI", "170")))
    # Optional second reader for Hindi pages: "none" | "sarvam" (external service, advisory output only; see hindi.py)
    hindi_reader: str = field(default_factory=lambda: os.environ.get("HINDI_READER", "none"))
    sarvam_api_key: str = field(default_factory=lambda: os.environ.get("SARVAM_API_KEY", ""), repr=False)
    hindi_max_pages: int = field(default_factory=lambda: int(os.environ.get("HINDI_MAX_PAGES", "5")))      # per claim
    hindi_timeout_s: float = field(default_factory=lambda: float(os.environ.get("HINDI_TIMEOUT_S", "60")))  # per page
    hindi_inr_per_page: float = field(default_factory=lambda: float(os.environ.get("HINDI_INR_PER_PAGE", "0.5")))

    # --- LLM (optional) -------------------------------------------------------
    # provider: "none" | "bedrock" (ap-south-1 Mumbai for residency) | "sarvam" (clause suggestions only) | "anthropic"
    llm_provider: str = field(default_factory=lambda: os.environ.get("LLM_PROVIDER", "none"))
    llm_model: str = field(default_factory=lambda: os.environ.get("LLM_MODEL", "claude-sonnet-5-5"))
    llm_region: str = field(default_factory=lambda: os.environ.get("AWS_REGION", "ap-south-1"))

    # Hard cap on paid Sarvam calls (clause reading + Hindi pages), counted at twice the list price; see spend.py
    sarvam_daily_inr: float = field(default_factory=lambda: float(os.environ.get("SARVAM_DAILY_INR", "5")))
    sarvam_total_inr: float = field(default_factory=lambda: float(os.environ.get("SARVAM_TOTAL_INR", "50")))

    # --- pipeline -------------------------------------------------------------
    workers: int = field(default_factory=lambda: int(os.environ.get("COPILOT_WORKERS", "2")))
    max_attempts: int = field(default_factory=lambda: int(os.environ.get("COPILOT_MAX_ATTEMPTS", "3")))

    # --- adjudication tunables -------------------------------------------------
    # Deductions at or below this share of the billed amount (non-payables only) keep an "approve".
    approve_tolerance: float = field(default_factory=lambda: float(os.environ.get("APPROVE_TOLERANCE", "0.05")))

    # --- cost model (INR) ------------------------------------------------------
    inr_per_usd: float = field(default_factory=lambda: float(os.environ.get("INR_PER_USD", "88")))
    compute_inr_per_cpu_second: float = field(default_factory=lambda: float(os.environ.get("COMPUTE_INR_PER_CPU_S", "0.0012")))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "uploads").mkdir(exist_ok=True)
        (self.data_dir / "ocr_cache").mkdir(exist_ok=True)
        (self.data_dir / "pages").mkdir(exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
