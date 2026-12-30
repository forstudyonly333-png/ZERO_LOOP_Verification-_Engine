"""Application settings loaded from environment variables (.env)."""

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Database
    mongodb_uri: str = "mongodb://127.0.0.1:27017"
    database_name: str = "renaissance27_passes"

    # Secrets (never hard-code real production secrets in source code)
    session_secret: str = "dev-only-change-me-session"
    claim_code_secret: str = "dev-only-change-me-claim"
    cookie_secure: bool = False  # Set True in production behind HTTPS

    # Fest details
    event_name: str = "Renaissance '27"
    college_name: str = "JECRC Foundation, Jaipur"
    allowed_email_domain: str = "@jecrc.ac.in"
    ticket_price: int = 800
    event_date_iso: str = "2027-02-15T10:00:00+05:30"
    fest_day_label: str = "D1"
    help_whatsapp_number: str = "919000000000"
    google_form_url: str = "https://forms.gle/renaissance27-audit-demo"

    # Brute-force protection
    max_failed_attempts: int = 5
    lockout_minutes: int = 15

    # Cookie names
    session_cookie_name: str = "ren27_session"
    pass_cookie_name: str = "ren27_pass_session"
    csrf_cookie_name: str = "ren27_csrf"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Cache settings so .env is parsed once."""
    return Settings()
