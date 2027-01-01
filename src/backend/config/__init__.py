from __future__ import annotations

"""Backend settings loader from environment variables."""

from dataclasses import dataclass
from pathlib import Path
import os

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _env_int(name: str, default: int) -> int:
    """Read an int env var with a default."""
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return int(value)


def _mcp_cpu_workers() -> int:
    """Read MCP_CPU_WORKERS: at least 1."""
    value = _env_int("MCP_CPU_WORKERS", 1)
    if value < 1:
        raise ValueError("MCP_CPU_WORKERS must be at least 1.")
    return value


def _mcp_gpu_workers() -> int:
    """Read MCP_GPU_WORKERS: at least 1."""
    value = _env_int("MCP_GPU_WORKERS", 1)
    if value < 1:
        raise ValueError("MCP_GPU_WORKERS must be at least 1.")
    return value


def _env_float(name: str, default: float) -> float:
    """Read a float env var with a default."""
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return float(value)


def _dispatch_route_env(prefix: str) -> tuple[str, str, str, str]:
    """Read and check one job kind's dispatch settings: mode, worker URL, queue, audience."""
    mode = os.getenv(f"{prefix}_DISPATCH_MODE", "inline").strip().lower() or "inline"
    if mode not in {"inline", "http", "cloud_tasks"}:
        raise ValueError(f"{prefix}_DISPATCH_MODE must be one of inline, http, cloud_tasks.")
    worker_url = os.getenv(f"{prefix}_WORKER_URL", "").strip().rstrip("/")
    if mode != "inline" and not worker_url:
        raise ValueError(
            f"{prefix}_WORKER_URL is required when {prefix}_DISPATCH_MODE is {mode}."
        )
    tasks_queue = os.getenv(f"{prefix}_TASKS_QUEUE", "").strip()
    if mode == "cloud_tasks" and not tasks_queue:
        raise ValueError(
            f"{prefix}_TASKS_QUEUE is required when {prefix}_DISPATCH_MODE is cloud_tasks."
        )
    audience = os.getenv(f"{prefix}_WORKER_AUDIENCE", "").strip() or worker_url
    return mode, worker_url, tasks_queue, audience


def _premium_synthesis_route_env(synthesis_mode: str) -> tuple[str, str, str, str]:
    """Read and check the premium synthesis route: routing, worker URL, queue, audience."""
    routing = os.getenv("SYNTHESIS_PREMIUM_ROUTING", "off").strip().lower() or "off"
    if routing not in {"off", "allowlist", "sing_all"}:
        raise ValueError("SYNTHESIS_PREMIUM_ROUTING must be one of off, allowlist, sing_all.")
    worker_url = os.getenv("SYNTHESIS_PREMIUM_WORKER_URL", "").strip().rstrip("/")
    tasks_queue = os.getenv("SYNTHESIS_PREMIUM_TASKS_QUEUE", "").strip()
    audience = os.getenv("SYNTHESIS_PREMIUM_WORKER_AUDIENCE", "").strip() or worker_url
    if routing != "off":
        if synthesis_mode == "inline":
            raise ValueError(
                "SYNTHESIS_PREMIUM_ROUTING needs SYNTHESIS_DISPATCH_MODE http or cloud_tasks."
            )
        if not worker_url:
            raise ValueError(
                "SYNTHESIS_PREMIUM_WORKER_URL is required when SYNTHESIS_PREMIUM_ROUTING is on."
            )
        if synthesis_mode == "cloud_tasks" and not tasks_queue:
            raise ValueError(
                "SYNTHESIS_PREMIUM_TASKS_QUEUE is required with SYNTHESIS_DISPATCH_MODE=cloud_tasks."
            )
    return routing, worker_url, tasks_queue, audience


def _share_links_env() -> str:
    value = os.getenv("SHARE_LINKS", "off").strip().lower() or "off"
    if value not in {"off", "allowlist", "on"}:
        raise ValueError("SHARE_LINKS must be one of off, allowlist, on.")
    return value


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var with a default."""
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.lower() in {"1", "true", "yes"}


def _project_id() -> str | None:
    """Return the active GCP project ID if set."""
    for key in ("GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "PROJECT_ID"):
        value = os.getenv(key)
        if value:
            return value
    return None


def _app_env() -> str:
    """Return the application environment name."""
    return os.getenv("APP_ENV") or os.getenv("ENV") or "dev"


@dataclass(frozen=True)
class GeminiModelRoleConfig:
    """Gemini model settings for one logical LLM role."""

    model: str
    thinking_level: str
    timeout_seconds: float


@dataclass(frozen=True)
class OpenAIModelRoleConfig:
    """OpenAI model settings for one logical LLM role."""

    model: str
    reasoning_effort: str
    timeout_seconds: float


@dataclass(frozen=True)
class Settings:
    """Configuration values parsed from the environment."""
    project_root: Path
    data_dir: Path
    sessions_dir: Path
    max_upload_bytes: int
    max_mxl_uncompressed_bytes: int
    session_ttl_seconds: int
    max_sessions: int
    default_voicebank: str
    default_voice_id: str | None
    audio_format: str
    audio_mp3_bitrate: str
    synthesis_max_duration_seconds: float
    backend_debug: bool
    llm_provider: str
    gemini_api_key: str
    gemini_api_key_secret: str
    gemini_api_key_secret_version: str
    gemini_base_url: str
    gemini_model: str
    gemini_timeout_seconds: float
    gemini_thinking_level: str
    gemini_default: GeminiModelRoleConfig
    gemini_preprocess: GeminiModelRoleConfig
    gemini_preprocess_chooser: GeminiModelRoleConfig
    gemini_sing_all_quote: GeminiModelRoleConfig
    gemini_include_thought_summary: bool
    openai_api_key: str
    openai_api_key_secret: str
    openai_api_key_secret_version: str
    openai_base_url: str
    openai_model: str
    openai_timeout_seconds: float
    openai_reasoning_effort: str
    openai_default: OpenAIModelRoleConfig
    openai_preprocess: OpenAIModelRoleConfig
    openai_prompt_cache_enabled: bool
    openai_prompt_cache_key_prefix: str
    openai_prompt_cache_retention: str
    inject_full_parsed_score_json: bool
    llm_max_message_chars: int
    llm_max_tool_code_chars: int
    llm_max_history_items: int
    preprocess_max_attempts: int
    preprocess_initial_plan_llm_max_responses: int
    preprocess_planner: str
    preprocess_chooser_max_slots_per_request: int
    preprocess_chooser_evidence_max_chars: int
    mcp_cpu_device: str
    mcp_gpu_device: str
    mcp_timeout_seconds: float
    mcp_gpu_timeout_seconds: float
    mcp_startup_timeout_seconds: float
    mcp_startup_blocking: bool
    backend_ready_timeout_seconds: float
    backend_shutdown_total_seconds: float
    backend_shutdown_request_seconds: float
    backend_shutdown_worker_seconds: float
    mcp_debug: bool
    backend_auth_disabled: bool
    dev_user_id: str
    dev_user_email: str
    backend_use_storage: bool
    # "memory" keeps sessions in this process; "firestore" lets any instance,
    # or the same backend after a restart, load them.
    session_store: str
    storage_bucket: str
    app_env: str
    project_id: str | None
    backend_require_app_check: bool
    playback_token_secret_name: str
    playback_token_secret_version: str
    playback_token_ttl_seconds: int
    brevo_waitlist_list_id: int
    brevo_doi_template_id: int
    brevo_doi_redirect_url: str
    brevo_waitlist_timeout_seconds: float
    brevo_waitlist_max_attempts: int
    brevo_waitlist_retry_base_delay_seconds: float
    brevo_waitlist_retry_jitter_seconds: float
    brevo_waitlist_api_key_secret: str
    brevo_waitlist_api_key_secret_version: str
    marketing_doi_reconcile_enabled: bool
    marketing_doi_reconcile_mode: str
    marketing_doi_reminder_delay_days: int
    marketing_doi_expiry_days: int
    marketing_doi_max_active_users: int
    marketing_doi_scheduler_service_account: str
    marketing_doi_scheduler_audience: str
    credit_retry_max_attempts: int
    credit_retry_base_delay_seconds: float
    credit_retry_test_settle_fail_count: int
    credit_retry_test_release_fail_count: int
    llm_retry_max_attempts: int
    llm_retry_base_delay_seconds: float
    llm_retry_max_delay_seconds: float
    backend_build_id: str
    gemini_prompt_cache_enabled: bool
    gemini_prompt_cache_ttl_days: int
    gemini_prompt_cache_ttl_minutes: int | None
    gemini_prompt_cache_delete_stale: bool
    feedback_prompt_cooldown_days: int
    feedback_prompt_min_successful_generations: int
    turnstile_secret_key_secret: str
    turnstile_secret_key_secret_version: str
    turnstile_timeout_seconds: float
    # The billable server-side export mix is retired from the product: the
    # browser renders the mix in real time with the instrumental tracks, which
    # the server mix never had. Its code stays, reachable only when enabled.
    export_mix_enabled: bool = False
    # Rooms for the mix (Studio, Concert hall, Church, Cathedral). Off keeps each
    # Song's saved choice, and everything plays and downloads dry.
    reverb_enabled: bool = False
    # Line-preparation (preprocess) jobs. "inline" runs the job as a task in
    # the process that started it; "http" posts it to a worker URL (the local
    # stand-in for Cloud Tasks); "cloud_tasks" enqueues it on a Cloud Tasks
    # queue that calls the worker.
    preprocess_dispatch_mode: str = "inline"
    preprocess_worker_url: str = ""
    # Serve POST /internal/preprocess-jobs/{job_id} (the worker service only).
    preprocess_worker_enabled: bool = False
    # Shared secret for the worker endpoint when Cloud Tasks OIDC is not used.
    preprocess_worker_token: str = ""
    # Cloud Tasks signs its requests as this service account, for this audience.
    preprocess_worker_invoker_service_account: str = ""
    preprocess_worker_audience: str = ""
    # projects/<project>/locations/<location>/queues/<queue>
    preprocess_tasks_queue: str = ""
    preprocess_job_max_dispatch_attempts: int = 3
    preprocess_job_lease_seconds: float = 90.0
    # Synthesis jobs: the same modes and worker contract as line preparation,
    # served by the GPU worker at POST /internal/synthesis-jobs/{job_id}.
    synthesis_dispatch_mode: str = "inline"
    synthesis_worker_role: str = ""
    chimera_worker_url: str = ""
    chimera_worker_audience: str = ""
    chimera_tasks_queue: str = ""
    synthesis_worker_url: str = ""
    synthesis_worker_enabled: bool = False
    synthesis_worker_token: str = ""
    synthesis_worker_invoker_service_account: str = ""
    synthesis_worker_audience: str = ""
    synthesis_tasks_queue: str = ""
    synthesis_job_max_dispatch_attempts: int = 3
    synthesis_job_lease_seconds: float = 90.0
    # A repeatable parent-job reconcile request. Inline mode is for local runs.
    sing_all_reconcile_dispatch_mode: str = "inline"
    sing_all_reconcile_url: str = ""
    sing_all_reconcile_tasks_queue: str = ""
    sing_all_reconcile_worker_token: str = ""
    sing_all_reconcile_invoker_service_account: str = ""
    sing_all_reconcile_audience: str = ""
    # Who may call /internal/pdf-imports: the repair job and the scheduled clean-up.
    # The URL is this API's own, as they reach it. The token is for local dev.
    pdf_import_api_url: str = ""
    pdf_import_job_token: str = ""
    pdf_import_job_service_account: str = ""
    sing_all_singing_transport: str = "dispatch"
    max_render_slots: int = 1
    sing_all_render_concurrency: int = 4
    sing_all_render_job: str = ""
    sing_all_package_transport: str = "inline"
    sing_all_package_job: str = ""
    sing_all_soundfont_path: Path = PROJECT_ROOT / "ui/public/soundfonts/FluidR3_GM.sf2"
    # The email sent when a Sing All ends, through Brevo with the marketing key.
    sing_all_emails: str = "off"
    sing_all_email_from: str = ""
    sing_all_email_reply_to: str = ""
    # Brevo's send address; a test run points it elsewhere so nothing reaches Brevo.
    sing_all_email_api_url: str = "https://api.brevo.com/v3/smtp/email"
    # A second synthesis worker (the RTX PRO 6000 one) for some users' jobs,
    # dispatched the same way as SYNTHESIS_DISPATCH_MODE with its own URL,
    # audience and queue. "off" sends every job to the standard worker;
    # "allowlist" sends jobs of users on app_config/maintenance's allowedUids
    # or allowedEmails to it, whether or not maintenance is on.
    synthesis_premium_routing: str = "off"
    synthesis_premium_worker_url: str = ""
    synthesis_premium_worker_audience: str = ""
    synthesis_premium_tasks_queue: str = ""
    share_links: str = "off"
    share_base_url: str = "https://sightsinger.app"
    # The app's live page that GET /s/{token} adds link preview tags to. Empty: SHARE_BASE_URL + /app.
    app_shell_url: str = ""
    share_page_limit_per_minute: int = 240
    share_audio_limit_per_minute: int = 1200
    # The worker service has no GPU, so it starts only the CPU MCP worker.
    mcp_gpu_enabled: bool = True
    # Start MCP on the first tool call rather than at boot: for request-billed
    # services, whose CPU is throttled outside requests.
    mcp_start_on_first_call: bool = False
    # CPU MCP processes per instance. Each serves one call at a time, so more
    # than one lets a busy API run several users' score tools at once.
    mcp_cpu_workers: int = 1
    # GPU MCP processes per instance, and so renders at once on its GPU. Each
    # process loads its own models; more than one suits a GPU with memory to
    # spare (the RTX PRO 6000 worker), not the L4.
    mcp_gpu_workers: int = 1

    @classmethod
    def from_env(cls) -> "Settings":
        """Construct settings from environment variables."""
        data_dir_name = os.getenv("BACKEND_DATA_DIR", "data")
        data_dir = (PROJECT_ROOT / data_dir_name).resolve()
        if data_dir != PROJECT_ROOT and PROJECT_ROOT not in data_dir.parents:
            raise ValueError("BACKEND_DATA_DIR must stay within the project root.")
        sessions_dir = data_dir / "sessions"
        max_upload_mb = _env_int("BACKEND_MAX_UPLOAD_MB", 20)
        max_upload_bytes = max_upload_mb * 1024 * 1024
        max_mxl_uncompressed_mb = _env_int("BACKEND_MAX_MXL_UNCOMPRESSED_MB", 20)
        max_mxl_uncompressed_bytes = max_mxl_uncompressed_mb * 1024 * 1024
        session_ttl_seconds = _env_int("BACKEND_SESSION_TTL_SECONDS", 5 * 24 * 60 * 60)
        max_sessions = _env_int("BACKEND_MAX_SESSIONS", 200)
        default_voicebank = os.getenv(
            "BACKEND_DEFAULT_VOICEBANK", "Qixuan_v2.7.0_DiffSinger_OpenUtau"
        )
        default_voice_id = os.getenv("BACKEND_DEFAULT_VOICE_ID")
        audio_format = os.getenv("BACKEND_AUDIO_FORMAT", "mp3").strip().lower()
        audio_mp3_bitrate = os.getenv("BACKEND_AUDIO_MP3_BITRATE", "256k").strip()
        synthesis_max_duration_seconds = _env_float(
            "SYNTHESIS_MAX_DURATION_SECONDS",
            300.0,
        )
        if synthesis_max_duration_seconds <= 0:
            raise ValueError("SYNTHESIS_MAX_DURATION_SECONDS must be greater than zero.")
        backend_debug = os.getenv("BACKEND_DEBUG", "").lower() in {"1", "true", "yes"}
        llm_provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        gemini_api_key = os.getenv("GEMINI_API_KEY", "")
        gemini_api_key_secret = os.getenv("GEMINI_API_KEY_SECRET", "GEMINI_API_KEY")
        gemini_api_key_secret_version = os.getenv("GEMINI_API_KEY_SECRET_VERSION", "latest")
        gemini_base_url = os.getenv(
            "GEMINI_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta",
        )
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-3-flash-preview")
        gemini_timeout_seconds = _env_float("GEMINI_TIMEOUT_SECONDS", 30.0)
        gemini_thinking_level = os.getenv("GEMINI_THINKING_LEVEL", "").strip()
        gemini_default = GeminiModelRoleConfig(
            model=os.getenv("GEMINI_DEFAULT_MODEL", gemini_model).strip() or gemini_model,
            thinking_level=os.getenv(
                "GEMINI_DEFAULT_THINKING_LEVEL",
                gemini_thinking_level,
            ).strip(),
            timeout_seconds=_env_float(
                "GEMINI_DEFAULT_TIMEOUT_SECONDS",
                gemini_timeout_seconds,
            ),
        )
        gemini_preprocess = GeminiModelRoleConfig(
            model=os.getenv("GEMINI_PREPROCESS_MODEL", gemini_model).strip() or gemini_model,
            thinking_level=os.getenv(
                "GEMINI_PREPROCESS_THINKING_LEVEL",
                gemini_thinking_level,
            ).strip(),
            timeout_seconds=_env_float(
                "GEMINI_PREPROCESS_TIMEOUT_SECONDS",
                gemini_timeout_seconds,
            ),
        )
        gemini_preprocess_chooser = GeminiModelRoleConfig(
            model=os.getenv("GEMINI_PREPROCESS_CHOOSER_MODEL", gemini_preprocess.model).strip()
            or gemini_preprocess.model,
            thinking_level=os.getenv("GEMINI_PREPROCESS_CHOOSER_THINKING_LEVEL", "medium").strip(),
            timeout_seconds=_env_float("GEMINI_PREPROCESS_CHOOSER_TIMEOUT_SECONDS", 120.0),
        )
        gemini_sing_all_quote = GeminiModelRoleConfig(
            model=os.getenv("GEMINI_SING_ALL_QUOTE_MODEL", gemini_default.model).strip()
            or gemini_default.model,
            thinking_level=os.getenv(
                "GEMINI_SING_ALL_QUOTE_THINKING_LEVEL", gemini_default.thinking_level,
            ).strip(),
            timeout_seconds=_env_float(
                "GEMINI_SING_ALL_QUOTE_TIMEOUT_SECONDS", gemini_default.timeout_seconds,
            ),
        )
        gemini_include_thought_summary = _env_bool("GEMINI_INCLUDE_THOUGHT_SUMMARY", False)
        openai_api_key = os.getenv("OPENAI_API_KEY", "")
        openai_api_key_secret = os.getenv("OPENAI_API_KEY_SECRET", "OPENAI_API_KEY")
        openai_api_key_secret_version = os.getenv(
            "OPENAI_API_KEY_SECRET_VERSION",
            "latest",
        )
        openai_base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        openai_model = os.getenv("OPENAI_MODEL", "gpt-5.5").strip()
        openai_timeout_seconds = _env_float("OPENAI_TIMEOUT_SECONDS", 180.0)
        openai_reasoning_effort = os.getenv("OPENAI_REASONING_EFFORT", "").strip().lower()
        _validate_openai_reasoning_effort(openai_reasoning_effort)
        openai_default = OpenAIModelRoleConfig(
            model=os.getenv("OPENAI_DEFAULT_MODEL", openai_model).strip() or openai_model,
            reasoning_effort=os.getenv(
                "OPENAI_DEFAULT_REASONING_EFFORT",
                openai_reasoning_effort,
            ).strip().lower(),
            timeout_seconds=_env_float(
                "OPENAI_DEFAULT_TIMEOUT_SECONDS",
                openai_timeout_seconds,
            ),
        )
        _validate_openai_reasoning_effort(openai_default.reasoning_effort)
        openai_preprocess = OpenAIModelRoleConfig(
            model=os.getenv("OPENAI_PREPROCESS_MODEL", openai_model).strip() or openai_model,
            reasoning_effort=os.getenv(
                "OPENAI_PREPROCESS_REASONING_EFFORT",
                openai_reasoning_effort,
            ).strip().lower(),
            timeout_seconds=_env_float(
                "OPENAI_PREPROCESS_TIMEOUT_SECONDS",
                openai_timeout_seconds,
            ),
        )
        _validate_openai_reasoning_effort(openai_preprocess.reasoning_effort)
        openai_prompt_cache_key_prefix = os.getenv(
            "OPENAI_PROMPT_CACHE_KEY_PREFIX",
            "sightsinger",
        ).strip()
        openai_prompt_cache_retention = _normalize_openai_prompt_cache_retention(
            os.getenv("OPENAI_PROMPT_CACHE_RETENTION", "").strip()
        )
        inject_full_parsed_score_json = _env_bool(
            "INJECT_FULL_PARSED_SCORE_JSON",
            False,
        )
        llm_max_message_chars = _env_int("LLM_MAX_MESSAGE_CHARS", 2000)
        llm_max_tool_code_chars = _env_int("LLM_MAX_TOOL_CODE_CHARS", 4000)
        llm_max_history_items = _env_int("LLM_MAX_HISTORY_ITEMS", 12)
        preprocess_max_attempts = _env_int("PREPROCESS_MAX_ATTEMPTS", 3)
        preprocess_initial_plan_llm_max_responses = max(
            1,
            _env_int("PREPROCESS_INITIAL_PLAN_LLM_MAX_RESPONSES", 3),
        )
        preprocess_planner = os.getenv("PREPROCESS_PLANNER", "v1").strip().lower() or "v1"
        if preprocess_planner not in {"v1", "v2"}:
            raise ValueError("PREPROCESS_PLANNER must be either 'v1' or 'v2'.")
        # Gemini rejects a response schema of about 150-176 enum questions with a 400.
        preprocess_chooser_max_slots_per_request = _env_int(
            "PREPROCESS_CHOOSER_MAX_SLOTS_PER_REQUEST", 120
        )
        if preprocess_chooser_max_slots_per_request < 1:
            raise ValueError("PREPROCESS_CHOOSER_MAX_SLOTS_PER_REQUEST must be at least 1.")
        preprocess_chooser_evidence_max_chars = _env_int(
            "PREPROCESS_CHOOSER_EVIDENCE_MAX_CHARS", 400000
        )
        if preprocess_chooser_evidence_max_chars < 1:
            raise ValueError("PREPROCESS_CHOOSER_EVIDENCE_MAX_CHARS must be at least 1.")
        app_env = _app_env()
        app_env_lower = app_env.lower()
        mcp_cpu_device = os.getenv("MCP_CPU_DEVICE", "cpu")
        mcp_gpu_device = os.getenv("MCP_GPU_DEVICE", "cpu")
        mcp_timeout_seconds = _env_float("MCP_TIMEOUT_SECONDS", 60.0)
        mcp_gpu_timeout_seconds = _env_float("MCP_GPU_TIMEOUT_SECONDS", 300.0)
        mcp_gpu_enabled = os.getenv("SYNTHESIS_WORKER_ROLE") != "chimera" and _env_bool("MCP_GPU_ENABLED", True)
        (
            preprocess_dispatch_mode,
            preprocess_worker_url,
            preprocess_tasks_queue,
            preprocess_worker_audience,
        ) = _dispatch_route_env("PREPROCESS")
        (
            synthesis_dispatch_mode,
            synthesis_worker_url,
            synthesis_tasks_queue,
            synthesis_worker_audience,
        ) = _dispatch_route_env("SYNTHESIS")
        (
            synthesis_premium_routing,
            synthesis_premium_worker_url,
            synthesis_premium_tasks_queue,
            synthesis_premium_worker_audience,
        ) = _premium_synthesis_route_env(synthesis_dispatch_mode)
        preprocess_worker_enabled = _env_bool("PREPROCESS_WORKER_ENABLED", False)
        synthesis_worker_enabled = _env_bool("SYNTHESIS_WORKER_ENABLED", False)
        sing_all_reconcile_dispatch_mode = (
            os.getenv("SING_ALL_RECONCILE_DISPATCH_MODE", "inline").strip().lower() or "inline"
        )
        if sing_all_reconcile_dispatch_mode not in {"inline", "http", "cloud_tasks"}:
            raise ValueError("SING_ALL_RECONCILE_DISPATCH_MODE must be inline, http, or cloud_tasks.")
        sing_all_reconcile_url = os.getenv("SING_ALL_RECONCILE_URL", "").strip().rstrip("/")
        sing_all_reconcile_tasks_queue = os.getenv("SING_ALL_RECONCILE_TASKS_QUEUE", "").strip()
        # Checked at start-up, like the premium route: a missing value would otherwise surface only
        # when the first wake fails to dispatch, leaving a Sing All job stuck.
        if sing_all_reconcile_dispatch_mode != "inline" and not sing_all_reconcile_url:
            raise ValueError("SING_ALL_RECONCILE_URL is required when SING_ALL_RECONCILE_DISPATCH_MODE is not inline.")
        if sing_all_reconcile_dispatch_mode == "cloud_tasks":
            if not sing_all_reconcile_tasks_queue:
                raise ValueError(
                    "SING_ALL_RECONCILE_TASKS_QUEUE is required with SING_ALL_RECONCILE_DISPATCH_MODE=cloud_tasks.")
            if not os.getenv("SING_ALL_RECONCILE_INVOKER_SERVICE_ACCOUNT", "").strip():
                raise ValueError(
                    "SING_ALL_RECONCILE_INVOKER_SERVICE_ACCOUNT is required with "
                    "SING_ALL_RECONCILE_DISPATCH_MODE=cloud_tasks.")
        sing_all_singing_transport = os.getenv("SING_ALL_SINGING_TRANSPORT", "dispatch").strip().lower()
        if sing_all_singing_transport not in {"dispatch", "render_job"}:
            raise ValueError("SING_ALL_SINGING_TRANSPORT must be dispatch or render_job.")
        max_render_slots = _env_int("MAX_RENDER_SLOTS", 1)
        sing_all_render_concurrency = _env_int("SING_ALL_RENDER_CONCURRENCY", 4)
        if max_render_slots < 1 or sing_all_render_concurrency < 1:
            raise ValueError("Render slots and concurrency must be positive.")
        sing_all_render_job = os.getenv("SING_ALL_RENDER_JOB", "").strip()
        if sing_all_singing_transport == "render_job" and not sing_all_render_job:
            raise ValueError("SING_ALL_RENDER_JOB is required for render_job transport.")
        sing_all_package_transport = os.getenv("SING_ALL_PACKAGE_TRANSPORT", "inline").strip().lower()
        if sing_all_package_transport not in {"inline", "job"}:
            raise ValueError("SING_ALL_PACKAGE_TRANSPORT must be inline or job.")
        sing_all_package_job = os.getenv("SING_ALL_PACKAGE_JOB", "").strip()
        if sing_all_package_transport == "job" and not sing_all_package_job:
            raise ValueError("SING_ALL_PACKAGE_JOB is required for job transport.")
        sing_all_soundfont_path = Path(os.getenv(
            "SING_ALL_SOUNDFONT_PATH", str(PROJECT_ROOT / "ui/public/soundfonts/FluidR3_GM.sf2")
        ))
        sing_all_emails = os.getenv("SING_ALL_EMAILS", "off").strip().lower()
        if sing_all_emails not in {"off", "on"}:
            raise ValueError("SING_ALL_EMAILS must be off or on.")
        sing_all_email_from = os.getenv("SING_ALL_EMAIL_FROM", "").strip()
        sing_all_email_reply_to = os.getenv("SING_ALL_EMAIL_REPLY_TO", "").strip()
        if sing_all_emails == "on" and not sing_all_email_from:
            raise ValueError("SING_ALL_EMAIL_FROM is required when SING_ALL_EMAILS is on.")
        if sing_all_emails == "on" and not sing_all_email_reply_to:
            raise ValueError("SING_ALL_EMAIL_REPLY_TO is required when SING_ALL_EMAILS is on.")
        sing_all_email_api_url = os.getenv(
            "SING_ALL_EMAIL_API_URL", "https://api.brevo.com/v3/smtp/email").strip()
        if sing_all_reconcile_dispatch_mode != "inline" and not sing_all_reconcile_url:
            raise ValueError("SING_ALL_RECONCILE_URL is required for remote dispatch.")
        if sing_all_reconcile_dispatch_mode == "cloud_tasks" and not sing_all_reconcile_tasks_queue:
            raise ValueError("SING_ALL_RECONCILE_TASKS_QUEUE is required for Cloud Tasks.")
        mcp_startup_timeout_seconds = _env_float("MCP_STARTUP_TIMEOUT_SECONDS", 30.0)
        backend_ready_timeout_seconds = _env_float("BACKEND_READY_TIMEOUT_SECONDS", 240.0)
        backend_shutdown_total_seconds = _env_float(
            "BACKEND_SHUTDOWN_TOTAL_SECONDS",
            9.0,
        )
        backend_shutdown_request_seconds = _env_float(
            "BACKEND_SHUTDOWN_REQUEST_SECONDS",
            3.0,
        )
        backend_shutdown_worker_seconds = _env_float(
            "BACKEND_SHUTDOWN_WORKER_SECONDS",
            4.0,
        )
        for name, value in (
            ("BACKEND_SHUTDOWN_TOTAL_SECONDS", backend_shutdown_total_seconds),
            ("BACKEND_SHUTDOWN_REQUEST_SECONDS", backend_shutdown_request_seconds),
            ("BACKEND_SHUTDOWN_WORKER_SECONDS", backend_shutdown_worker_seconds),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be greater than zero.")
        if backend_shutdown_request_seconds >= backend_shutdown_total_seconds:
            raise ValueError(
                "BACKEND_SHUTDOWN_REQUEST_SECONDS must be less than "
                "BACKEND_SHUTDOWN_TOTAL_SECONDS."
            )
        mcp_startup_blocking = _env_bool(
            "MCP_STARTUP_BLOCKING",
            app_env_lower in {"dev", "development", "local", "test"},
        )
        mcp_debug = _env_bool("MCP_DEBUG", False)
        backend_auth_disabled = _env_bool("BACKEND_AUTH_DISABLED", False)
        dev_user_id = os.getenv("BACKEND_DEV_USER_ID", "dev-user").strip()
        dev_user_email = os.getenv("BACKEND_DEV_USER_EMAIL", "user@example.com").strip()
        backend_use_storage = _env_bool("BACKEND_USE_STORAGE", False)
        # Development keeps sessions in memory unless told otherwise; set
        # "firestore" to test against the emulator what survives a restart.
        session_store = os.getenv(
            "SESSION_STORE",
            "memory" if app_env_lower in {"dev", "development", "local", "test"} else "firestore",
        ).strip().lower()
        if session_store not in {"memory", "firestore"}:
            raise ValueError("SESSION_STORE must be either 'memory' or 'firestore'.")
        if session_store == "memory" and (
            preprocess_dispatch_mode != "inline" or preprocess_worker_enabled
        ):
            raise ValueError(
                "A separate preprocess worker reads sessions written by another "
                "process, so it needs SESSION_STORE=firestore."
            )
        if session_store == "memory" and (
            synthesis_dispatch_mode != "inline" or synthesis_worker_enabled
        ):
            raise ValueError(
                "A separate synthesis worker reads sessions written by another "
                "process, so it needs SESSION_STORE=firestore."
            )
        project_id = _project_id()
        default_bucket = f"{project_id}.appspot.com" if project_id else ""
        storage_bucket = os.getenv("STORAGE_BUCKET", default_bucket)
        backend_require_app_check = _env_bool(
            "BACKEND_REQUIRE_APP_CHECK",
            app_env_lower not in {"dev", "development", "local", "test"},
        )
        playback_token_secret_name = os.getenv(
            "BACKEND_PLAYBACK_TOKEN_SECRET",
            "BACKEND_PLAYBACK_TOKEN_SECRET",
        ).strip()
        playback_token_secret_version = os.getenv(
            "BACKEND_PLAYBACK_TOKEN_SECRET_VERSION",
            "latest",
        ).strip()
        playback_token_ttl_seconds = _env_int("BACKEND_PLAYBACK_TOKEN_TTL_SECONDS", 300)
        brevo_waitlist_list_id = _env_int("BREVO_WAITLIST_LIST_ID", 0)
        brevo_doi_template_id = _env_int("BREVO_DOI_TEMPLATE_ID", 0)
        brevo_doi_redirect_url = os.getenv("BREVO_DOI_REDIRECT_URL", "").strip()
        brevo_waitlist_timeout_seconds = _env_float("BREVO_WAITLIST_TIMEOUT_SECONDS", 10.0)
        brevo_waitlist_max_attempts = max(1, _env_int("BREVO_WAITLIST_MAX_ATTEMPTS", 2))
        brevo_waitlist_retry_base_delay_seconds = _env_float(
            "BREVO_WAITLIST_RETRY_BASE_DELAY_SECONDS",
            0.25,
        )
        brevo_waitlist_retry_jitter_seconds = _env_float(
            "BREVO_WAITLIST_RETRY_JITTER_SECONDS",
            0.1,
        )
        brevo_waitlist_api_key_secret = os.getenv(
            "BREVO_WAITLIST_API_KEY_SECRET",
            "BREVO_WAITLIST_API_KEY",
        ).strip()
        brevo_waitlist_api_key_secret_version = os.getenv(
            "BREVO_WAITLIST_API_KEY_SECRET_VERSION",
            "latest",
        ).strip()
        marketing_doi_reconcile_enabled = _env_bool("MARKETING_DOI_RECONCILE_ENABLED", False)
        marketing_doi_reconcile_mode = os.getenv(
            "MARKETING_DOI_RECONCILE_MODE",
            "observe",
        ).strip().lower()
        if marketing_doi_reconcile_mode not in {"observe", "send"}:
            raise ValueError("MARKETING_DOI_RECONCILE_MODE must be either 'observe' or 'send'.")
        marketing_doi_reminder_delay_days = max(
            1,
            _env_int("MARKETING_DOI_REMINDER_DELAY_DAYS", 3),
        )
        marketing_doi_expiry_days = max(
            marketing_doi_reminder_delay_days,
            _env_int("MARKETING_DOI_EXPIRY_DAYS", 14),
        )
        marketing_doi_max_active_users = max(
            1,
            _env_int("MARKETING_DOI_MAX_ACTIVE_USERS", 500),
        )
        marketing_doi_scheduler_service_account = os.getenv(
            "MARKETING_DOI_SCHEDULER_SERVICE_ACCOUNT",
            "",
        ).strip().lower()
        marketing_doi_scheduler_audience = os.getenv(
            "MARKETING_DOI_SCHEDULER_AUDIENCE",
            "",
        ).strip()
        credit_retry_max_attempts = max(1, _env_int("CREDIT_RETRY_MAX_ATTEMPTS", 3))
        credit_retry_base_delay_seconds = max(
            0.0,
            _env_float("CREDIT_RETRY_BASE_DELAY_SECONDS", 0.5),
        )
        credit_retry_test_settle_fail_count = max(
            0,
            _env_int("CREDIT_RETRY_TEST_SETTLE_FAIL_COUNT", 0),
        )
        credit_retry_test_release_fail_count = max(
            0,
            _env_int("CREDIT_RETRY_TEST_RELEASE_FAIL_COUNT", 0),
        )
        llm_retry_max_attempts = max(1, _env_int("LLM_RETRY_MAX_ATTEMPTS", 3))
        llm_retry_base_delay_seconds = max(
            0.0, _env_float("LLM_RETRY_BASE_DELAY_SECONDS", 1.0)
        )
        llm_retry_max_delay_seconds = max(
            0.0, _env_float("LLM_RETRY_MAX_DELAY_SECONDS", 10.0)
        )
        backend_build_id = (
            os.getenv("BACKEND_BUILD_ID")
            or os.getenv("K_REVISION")
            or "unknown-build"
        ).strip()
        gemini_prompt_cache_enabled = _env_bool(
            "GEMINI_PROMPT_CACHE_ENABLED",
            app_env_lower not in {"dev", "development", "local", "test"},
        )
        gemini_prompt_cache_ttl_days = max(1, _env_int("GEMINI_PROMPT_CACHE_TTL_DAYS", 3650))
        ttl_minutes_text = os.getenv("GEMINI_PROMPT_CACHE_TTL_MINUTES", "").strip()
        gemini_prompt_cache_ttl_minutes = (
            _env_int("GEMINI_PROMPT_CACHE_TTL_MINUTES", 0) if ttl_minutes_text else None
        )
        if gemini_prompt_cache_ttl_minutes is not None and gemini_prompt_cache_ttl_minutes < 1:
            raise ValueError("GEMINI_PROMPT_CACHE_TTL_MINUTES must be at least 1.")
        gemini_prompt_cache_delete_stale = _env_bool(
            "GEMINI_PROMPT_CACHE_DELETE_STALE",
            True,
        )
        openai_prompt_cache_enabled = _env_bool(
            "OPENAI_PROMPT_CACHE_ENABLED",
            app_env_lower not in {"dev", "development", "local", "test"},
        )
        feedback_prompt_cooldown_days = max(
            0,
            _env_int("FEEDBACK_PROMPT_COOLDOWN_DAYS", 5),
        )
        feedback_prompt_min_successful_generations = max(
            1,
            _env_int("FEEDBACK_PROMPT_MIN_SUCCESSFUL_GENERATIONS", 5),
        )
        turnstile_secret_key_secret = os.getenv(
            "TURNSTILE_SECRET_KEY_SECRET",
            "TURNSTILE_SECRET_KEY",
        ).strip()
        turnstile_secret_key_secret_version = os.getenv(
            "TURNSTILE_SECRET_KEY_SECRET_VERSION",
            "latest",
        ).strip()
        turnstile_timeout_seconds = _env_float("TURNSTILE_TIMEOUT_SECONDS", 5.0)
        return cls(
            project_root=PROJECT_ROOT,
            data_dir=data_dir,
            sessions_dir=sessions_dir,
            max_upload_bytes=max_upload_bytes,
            max_mxl_uncompressed_bytes=max_mxl_uncompressed_bytes,
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            default_voicebank=default_voicebank,
            default_voice_id=default_voice_id,
            audio_format=audio_format,
            audio_mp3_bitrate=audio_mp3_bitrate,
            synthesis_max_duration_seconds=synthesis_max_duration_seconds,
            backend_debug=backend_debug,
            export_mix_enabled=os.getenv("BACKEND_EXPORT_MIX_ENABLED", "").lower()
            in {"1", "true", "yes"},
            reverb_enabled=_env_bool("BACKEND_REVERB_ENABLED", False),
            preprocess_dispatch_mode=preprocess_dispatch_mode,
            preprocess_worker_url=preprocess_worker_url,
            preprocess_worker_enabled=preprocess_worker_enabled,
            preprocess_worker_token=os.getenv("PREPROCESS_WORKER_TOKEN", "").strip(),
            preprocess_worker_invoker_service_account=os.getenv(
                "PREPROCESS_WORKER_INVOKER_SERVICE_ACCOUNT", ""
            ).strip().lower(),
            preprocess_worker_audience=preprocess_worker_audience,
            preprocess_tasks_queue=preprocess_tasks_queue,
            preprocess_job_max_dispatch_attempts=max(
                1, _env_int("PREPROCESS_JOB_MAX_DISPATCH_ATTEMPTS", 3)
            ),
            preprocess_job_lease_seconds=max(
                15.0, _env_float("PREPROCESS_JOB_LEASE_SECONDS", 90.0)
            ),
            synthesis_dispatch_mode=synthesis_dispatch_mode,
            synthesis_worker_role=os.getenv("SYNTHESIS_WORKER_ROLE", ""),
            chimera_worker_url=os.getenv("CHIMERA_WORKER_URL", "").strip().rstrip("/"),
            chimera_worker_audience=os.getenv("CHIMERA_WORKER_AUDIENCE", "").strip(),
            chimera_tasks_queue=os.getenv("CHIMERA_TASKS_QUEUE", "").strip(),
            synthesis_worker_url=synthesis_worker_url,
            synthesis_worker_enabled=synthesis_worker_enabled,
            synthesis_worker_token=os.getenv("SYNTHESIS_WORKER_TOKEN", "").strip(),
            synthesis_worker_invoker_service_account=os.getenv(
                "SYNTHESIS_WORKER_INVOKER_SERVICE_ACCOUNT", ""
            ).strip().lower(),
            synthesis_worker_audience=synthesis_worker_audience,
            synthesis_tasks_queue=synthesis_tasks_queue,
            synthesis_job_max_dispatch_attempts=max(
                1, _env_int("SYNTHESIS_JOB_MAX_DISPATCH_ATTEMPTS", 3)
            ),
            synthesis_job_lease_seconds=max(
                15.0, _env_float("SYNTHESIS_JOB_LEASE_SECONDS", 90.0)
            ),
            sing_all_reconcile_dispatch_mode=sing_all_reconcile_dispatch_mode,
            sing_all_singing_transport=sing_all_singing_transport,
            max_render_slots=max_render_slots,
            sing_all_render_concurrency=sing_all_render_concurrency,
            sing_all_render_job=sing_all_render_job,
            sing_all_package_transport=sing_all_package_transport,
            sing_all_package_job=sing_all_package_job,
            sing_all_emails=sing_all_emails,
            sing_all_email_from=sing_all_email_from,
            sing_all_email_reply_to=sing_all_email_reply_to,
            sing_all_email_api_url=sing_all_email_api_url,
            sing_all_soundfont_path=sing_all_soundfont_path,
            sing_all_reconcile_url=sing_all_reconcile_url,
            sing_all_reconcile_tasks_queue=sing_all_reconcile_tasks_queue,
            sing_all_reconcile_worker_token=os.getenv("SING_ALL_RECONCILE_WORKER_TOKEN", "").strip(),
            sing_all_reconcile_invoker_service_account=os.getenv(
                "SING_ALL_RECONCILE_INVOKER_SERVICE_ACCOUNT", ""
            ).strip().lower(),
            sing_all_reconcile_audience=(os.getenv("SING_ALL_RECONCILE_AUDIENCE", "").strip()
                                         or sing_all_reconcile_url),
            pdf_import_api_url=os.getenv("PDF_IMPORT_API_URL", "").strip().rstrip("/"),
            pdf_import_job_token=os.getenv("PDF_IMPORT_JOB_TOKEN", "").strip(),
            pdf_import_job_service_account=os.getenv("PDF_IMPORT_JOB_SERVICE_ACCOUNT", "").strip().lower(),
            synthesis_premium_routing=synthesis_premium_routing,
            synthesis_premium_worker_url=synthesis_premium_worker_url,
            synthesis_premium_worker_audience=synthesis_premium_worker_audience,
            synthesis_premium_tasks_queue=synthesis_premium_tasks_queue,
            share_links=_share_links_env(),
            share_base_url=os.getenv("SHARE_BASE_URL", "https://sightsinger.app").strip().rstrip("/"),
            app_shell_url=os.getenv("APP_SHELL_URL", "").strip(),
            share_page_limit_per_minute=_env_int("SHARE_PAGE_LIMIT_PER_MINUTE", 240),
            share_audio_limit_per_minute=_env_int("SHARE_AUDIO_LIMIT_PER_MINUTE", 1200),
            mcp_gpu_enabled=mcp_gpu_enabled,
            # Unset keeps the earlier behaviour: only the preprocess worker
            # starts MCP on its first call.
            mcp_start_on_first_call=_env_bool(
                "MCP_START_ON_FIRST_CALL", preprocess_worker_enabled
            ),
            mcp_cpu_workers=_mcp_cpu_workers(),
            mcp_gpu_workers=_mcp_gpu_workers(),
            llm_provider=llm_provider,
            gemini_api_key=gemini_api_key,
            gemini_api_key_secret=gemini_api_key_secret,
            gemini_api_key_secret_version=gemini_api_key_secret_version,
            gemini_base_url=gemini_base_url,
            gemini_model=gemini_model,
            gemini_timeout_seconds=gemini_timeout_seconds,
            gemini_thinking_level=gemini_thinking_level,
            gemini_default=gemini_default,
            gemini_preprocess=gemini_preprocess,
            gemini_preprocess_chooser=gemini_preprocess_chooser,
            gemini_sing_all_quote=gemini_sing_all_quote,
            gemini_include_thought_summary=gemini_include_thought_summary,
            openai_api_key=openai_api_key,
            openai_api_key_secret=openai_api_key_secret,
            openai_api_key_secret_version=openai_api_key_secret_version,
            openai_base_url=openai_base_url,
            openai_model=openai_model,
            openai_timeout_seconds=openai_timeout_seconds,
            openai_reasoning_effort=openai_reasoning_effort,
            openai_default=openai_default,
            openai_preprocess=openai_preprocess,
            openai_prompt_cache_enabled=openai_prompt_cache_enabled,
            openai_prompt_cache_key_prefix=openai_prompt_cache_key_prefix,
            openai_prompt_cache_retention=openai_prompt_cache_retention,
            inject_full_parsed_score_json=inject_full_parsed_score_json,
            llm_max_message_chars=llm_max_message_chars,
            llm_max_tool_code_chars=llm_max_tool_code_chars,
            llm_max_history_items=llm_max_history_items,
            preprocess_max_attempts=preprocess_max_attempts,
            preprocess_initial_plan_llm_max_responses=preprocess_initial_plan_llm_max_responses,
            preprocess_planner=preprocess_planner,
            preprocess_chooser_max_slots_per_request=preprocess_chooser_max_slots_per_request,
            preprocess_chooser_evidence_max_chars=preprocess_chooser_evidence_max_chars,
            mcp_cpu_device=mcp_cpu_device,
            mcp_gpu_device=mcp_gpu_device,
            mcp_timeout_seconds=mcp_timeout_seconds,
            mcp_gpu_timeout_seconds=mcp_gpu_timeout_seconds,
            mcp_startup_timeout_seconds=mcp_startup_timeout_seconds,
            mcp_startup_blocking=mcp_startup_blocking,
            backend_ready_timeout_seconds=backend_ready_timeout_seconds,
            backend_shutdown_total_seconds=backend_shutdown_total_seconds,
            backend_shutdown_request_seconds=backend_shutdown_request_seconds,
            backend_shutdown_worker_seconds=backend_shutdown_worker_seconds,
            mcp_debug=mcp_debug,
            backend_auth_disabled=backend_auth_disabled,
            dev_user_id=dev_user_id,
            dev_user_email=dev_user_email,
            backend_use_storage=backend_use_storage,
            session_store=session_store,
            storage_bucket=storage_bucket,
            app_env=app_env,
            project_id=project_id,
            backend_require_app_check=backend_require_app_check,
            playback_token_secret_name=playback_token_secret_name,
            playback_token_secret_version=playback_token_secret_version,
            playback_token_ttl_seconds=playback_token_ttl_seconds,
            brevo_waitlist_list_id=brevo_waitlist_list_id,
            brevo_doi_template_id=brevo_doi_template_id,
            brevo_doi_redirect_url=brevo_doi_redirect_url,
            brevo_waitlist_timeout_seconds=brevo_waitlist_timeout_seconds,
            brevo_waitlist_max_attempts=brevo_waitlist_max_attempts,
            brevo_waitlist_retry_base_delay_seconds=brevo_waitlist_retry_base_delay_seconds,
            brevo_waitlist_retry_jitter_seconds=brevo_waitlist_retry_jitter_seconds,
            brevo_waitlist_api_key_secret=brevo_waitlist_api_key_secret,
            brevo_waitlist_api_key_secret_version=brevo_waitlist_api_key_secret_version,
            marketing_doi_reconcile_enabled=marketing_doi_reconcile_enabled,
            marketing_doi_reconcile_mode=marketing_doi_reconcile_mode,
            marketing_doi_reminder_delay_days=marketing_doi_reminder_delay_days,
            marketing_doi_expiry_days=marketing_doi_expiry_days,
            marketing_doi_max_active_users=marketing_doi_max_active_users,
            marketing_doi_scheduler_service_account=marketing_doi_scheduler_service_account,
            marketing_doi_scheduler_audience=marketing_doi_scheduler_audience,
            credit_retry_max_attempts=credit_retry_max_attempts,
            credit_retry_base_delay_seconds=credit_retry_base_delay_seconds,
            credit_retry_test_settle_fail_count=credit_retry_test_settle_fail_count,
            credit_retry_test_release_fail_count=credit_retry_test_release_fail_count,
            llm_retry_max_attempts=llm_retry_max_attempts,
            llm_retry_base_delay_seconds=llm_retry_base_delay_seconds,
            llm_retry_max_delay_seconds=llm_retry_max_delay_seconds,
            backend_build_id=backend_build_id,
            gemini_prompt_cache_enabled=gemini_prompt_cache_enabled,
            gemini_prompt_cache_ttl_days=gemini_prompt_cache_ttl_days,
            gemini_prompt_cache_ttl_minutes=gemini_prompt_cache_ttl_minutes,
            gemini_prompt_cache_delete_stale=gemini_prompt_cache_delete_stale,
            feedback_prompt_cooldown_days=feedback_prompt_cooldown_days,
            feedback_prompt_min_successful_generations=feedback_prompt_min_successful_generations,
            turnstile_secret_key_secret=turnstile_secret_key_secret,
            turnstile_secret_key_secret_version=turnstile_secret_key_secret_version,
            turnstile_timeout_seconds=turnstile_timeout_seconds,
        )


def _validate_openai_reasoning_effort(value: str) -> None:
    if value not in {"", "none", "minimal", "low", "medium", "high", "xhigh"}:
        raise ValueError(
            "OPENAI_REASONING_EFFORT must be one of: '', 'none', 'minimal', "
            "'low', 'medium', 'high', 'xhigh'."
        )


def _normalize_openai_prompt_cache_retention(value: str) -> str:
    normalized = "in-memory" if value == "in_memory" else value
    if normalized not in {"", "in-memory", "24h"}:
        raise ValueError(
            "OPENAI_PROMPT_CACHE_RETENTION must be one of: '', 'in-memory', '24h'."
        )
    return normalized
