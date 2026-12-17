from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or backend/.env)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gemini_api_key: str = Field(default="", validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    # Model for regular users, for admins (empty = same as regular users),
    # and fallback when the primary model is unavailable (503/504 high demand; empty = no fallback)
    gemini_model: str = "gemini-3.8-flash"
    gemini_admin_model: str = "gemini-4-hydrogen"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    # Thinking level: minimal | low | medium | high (empty = model default)
    gemini_thinking_level: str = "medium"

    database_url: str = "sqlite:///./essay_coach.db"
    cors_origins: str = "http://localhost:5173"
    # Set by the Docker image: serve the built frontend from here (see app/site.py)
    frontend_dist: str = ""

    # Login
    google_client_id: str = ""
    # Comma-separated. These accounts need no invite and have no daily limits
    admin_emails: str = ""
    session_days: int = 30
    # True in production (HTTPS). Browsers also accept Secure cookies on http://localhost
    cookie_secure: bool = False
    # Running it on your own machine with your own key: no login, one local account, no daily limits.
    # Refused when cookie_secure is on, and forced off in Docker
    local_mode: bool = False

    # Limits enforced by the API before anything reaches the AI
    min_words_for_feedback: int = 50
    max_essay_chars: int = 20_000
    # Errors per round (normal / strict grading) and optional suggestions (strict grading only)
    max_issues_per_round: int = 5
    max_issues_strict: int = 7
    max_suggestions_strict: int = 3

    # Cost limits. Days and months are counted in UTC
    daily_reviews_per_user: int = 10
    daily_disputes_per_user: int = 10
    monthly_budget_usd: float = 10.0

    # Shown on the privacy page as the contact for data requests (empty = "the person who invited you")
    privacy_contact: str = ""
    # `python -m app.admin backup` writes here and keeps the newest `backup_keep` copies
    backup_dir: str = "./backups"
    backup_keep: int = 14

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def admin_email_set(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
