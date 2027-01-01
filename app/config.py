from functools import lru_cache
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Watch Party"
    base_url: str = "http://localhost:8000"
    secret_key: str = ""
    data_dir: str = "/data"
    timezone: str = "America/New_York"

    # OIDC login (Authentik OAuth2/OpenID provider)
    oidc_issuer: str = ""  # e.g. https://auth.example.com/application/o/watch-party/
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_admin_group: str = ""  # members are admins in the app
    oidc_allowed_group: str = ""  # sign-in needs this group (empty = anyone the provider lets through)
    oidc_groups_claim: str = "groups"  # claim holding group names (e.g. a custom one with inherited groups)
    reauth_hours: int = 24  # re-check sign-in (and so group membership) at least this often; 0 = never

    # Seerr / Overseerr / Jellyseerr: title search, posters, "already in the library"
    seerr_url: str = ""  # e.g. http://[::1]:5055
    seerr_api_key: str = ""
    seerr_public_url: str = ""  # optional: shows admins a "Request" link, e.g. https://request.example.com
    library_refresh_hours: int = 6

    # Optional: "Help us pick" on the dashboard, answered by Claude (see app/claude.py for what is sent).
    anthropic_api_key: str = ""  # empty = the feature is off and nothing is sent anywhere
    anthropic_base_url: str = ""  # optional: a gateway that holds the real key and a budget
    claude_model: str = "claude-haiku-5-5"
    claude_timeout: int = 45  # seconds
    claude_daily_limit: int = 100  # requests per day for the whole app; 0 = no limit

    # Backups: daily at this local hour, keep this many
    backup_hour: int = 3
    backup_keep: int = 14

    # Local development only: bypasses SSO with a name picker.
    dev_mode: bool = False

    @field_validator("base_url", "seerr_url", "seerr_public_url", "anthropic_base_url")
    @classmethod
    def strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, v: str) -> str:
        u = urlparse(v)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("BASE_URL must look like https://watch.example.com")
        if u.path not in ("", "/"):
            raise ValueError("BASE_URL can't include a path; serve the app at the root of its hostname.")
        return v

    @field_validator("timezone")
    @classmethod
    def check_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"TIMEZONE '{v}' is not a valid IANA zone name") from e
        return v

    @field_validator("backup_hour")
    @classmethod
    def check_hour(cls, v: int) -> int:
        if not 0 <= v <= 23:
            raise ValueError("BACKUP_HOUR must be 0-23")
        return v

    @model_validator(mode="after")
    def check_required(self):
        if not self.secret_key or len(self.secret_key) < 32:
            raise ValueError("SECRET_KEY must be set and at least 32 characters (openssl rand -hex 32)")
        if not self.dev_mode:
            missing = [n.upper() for n in ("oidc_issuer", "oidc_client_id", "oidc_client_secret") if not getattr(self, n)]
            if missing:
                raise ValueError("Missing OIDC settings: " + ", ".join(missing) + " (or DEV_MODE=true for local testing)")
        return self

    @property
    def db_path(self) -> str:
        return self.data_dir.rstrip("/") + "/watch-party.db"

    @property
    def oidc_metadata_url(self) -> str:
        return self.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"

    @property
    def base_host(self) -> str:
        return urlparse(self.base_url).netloc.lower()

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def ai_enabled(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def seerr_enabled(self) -> bool:
        return bool(self.seerr_url and self.seerr_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
