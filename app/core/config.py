# app/core/config.py
"""
Application configuration using pydantic-settings.
Loads settings from environment variables and .env files.
"""

import json
import secrets
from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
        env_file_encoding="utf-8",
    )

    # Application
    PROJECT_NAME: str = "Marketplace"
    VERSION: str = "0.1.0"
    API_V1_STR: str = "/api/v1"
    DEBUG: bool = False
    ENVIRONMENT: str = "development"

    # Server
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # Security
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    JWT_SECRET_KEY: str = Field(
        default="dev-secret-key-change-in-production", env="JWT_SECRET"
    )
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 15

    # Database
    DATABASE_URL: str = Field(..., env="DATABASE_URL")
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_ECHO: bool = False

    # Redis
    REDIS_URL: str = Field(..., env="REDIS_URL")
    REDIS_PASSWORD: str = Field(default="redis", env="REDIS_PASSWORD")

    # CORS
    # NoDecode tells pydantic-settings to hand the raw env/.env value to the
    # validator below instead of requiring it to be valid JSON (comma-separated
    # origin lists such as "http://a,http://b" are not valid JSON).
    BACKEND_CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str] | None) -> list[str]:
        # Handle None or empty values - return empty list
        if v is None or v == "":
            return []
        # Handle list values - coerce items to str
        if isinstance(v, list):
            return [str(item) for item in v]
        # Handle string values - try to parse as JSON array or split by comma
        if isinstance(v, str):
            # Try to parse as JSON array first (handles ["url1", "url2"] format)
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return [str(item) for item in parsed]
            except (json.JSONDecodeError, ValueError):
                # If JSON parsing fails, treat as comma-separated string
                pass
            # Fall back to comma-separated string split
            return [i.strip() for i in v.split(",") if i.strip()]
        # Raise error for unexpected types
        raise ValueError(f"Invalid BACKEND_CORS_ORIGINS value: {v!r}")

    # Paystack
    PAYSTACK_SECRET_KEY: str = Field(..., env="PAYSTACK_SECRET_KEY")
    PAYSTACK_PUBLIC_KEY: str = Field(..., env="PAYSTACK_PUBLIC_KEY")

    # ── AWS S3 (object storage) ────────────────────────────────────────────
    # S3-compatible object storage used by the `documents` subsystem (product
    # images, KYC documents, store logos/banners, avatars).  Local dev and
    # testing use moto (mock_aws) at the transport layer so no real credentials
    # are required during tests.  In production set real AWS credentials.
    AWS_REGION: str = Field("eu-north-1", env="AWS_REGION")
    AWS_ACCESS_KEY_ID: str = Field("", env="AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY: str = Field("", env="AWS_SECRET_ACCESS_KEY")
    AWS_SESSION_TOKEN: str = Field("", env="AWS_SESSION_TOKEN")
    S3_BUCKET: str = Field(..., env="S3_BUCKET")
    S3_UPLOAD_URL_TTL_SECONDS: int = Field(3600, env="S3_UPLOAD_URL_TTL_SECONDS")
    S3_DOWNLOAD_URL_TTL_SECONDS: int = Field(43200, env="S3_DOWNLOAD_URL_TTL_SECONDS")
    S3_MAX_UPLOAD_MB: int = Field(10, env="S3_MAX_UPLOAD_MB")
    # Base URL used to serve public documents (e.g. CloudFront distribution).
    # When empty, presigned download URLs are returned instead.
    S3_PUBLIC_BASE_URL: str = Field("", env="S3_PUBLIC_BASE_URL")

    # Feature Flags
    KYC_ENFORCEMENT_ENABLED: bool = Field(False, env="KYC_ENFORCEMENT_ENABLED")

    # Support notifications (delivered by app/workers/support_notify_worker.py)
    SUPPORT_WEBHOOK_URL: str = Field("", env="SUPPORT_WEBHOOK_URL")       # empty = webhook disabled
    SUPPORT_WEBHOOK_SECRET: str = Field("", env="SUPPORT_WEBHOOK_SECRET")  # HMAC-SHA256 signing key
    SUPPORT_SMTP_HOST: str = Field("", env="SUPPORT_SMTP_HOST")           # empty = email disabled
    SUPPORT_SMTP_PORT: int = Field(587, env="SUPPORT_SMTP_PORT")
    SUPPORT_SMTP_USER: str = Field("", env="SUPPORT_SMTP_USER")
    SUPPORT_SMTP_PASSWORD: str = Field("", env="SUPPORT_SMTP_PASSWORD")
    SUPPORT_EMAIL_FROM: str = Field("", env="SUPPORT_EMAIL_FROM")
    SUPPORT_EMAIL_TO: str = Field("", env="SUPPORT_EMAIL_TO")             # comma-separated pickup mailbox(es)

    # Email notifications are delivered through Resend.
    RESEND_API_KEY: str = Field("", env="RESEND_API_KEY")
    RESEND_FROM_EMAIL: str = Field("", env="RESEND_FROM_EMAIL")

    NOTIFICATION_TWILIO_ACCOUNT_SID: str = Field("", env="NOTIFICATION_TWILIO_ACCOUNT_SID")
    NOTIFICATION_TWILIO_AUTH_TOKEN: str = Field("", env="NOTIFICATION_TWILIO_AUTH_TOKEN")
    NOTIFICATION_TWILIO_FROM: str = Field("", env="NOTIFICATION_TWILIO_FROM")

    # Frontend URL — used by the stub Paystack redirect to return buyers to the store
    FRONTEND_URL: str = Field("", env="FRONTEND_URL")

    # Public base URL of the storefront frontend — used to build shareable
    # store/product links (e.g. {PUBLIC_BASE_URL}/s/{code}). Defaults to the
    # frontend URL in development.
    PUBLIC_BASE_URL: str = Field("", env="PUBLIC_BASE_URL")

    # Public base URL of THIS API — used to build tracked referral redirect
    # links ({PUBLIC_REDIRECT_BASE_URL}/r/{short_code}).
    PUBLIC_REDIRECT_BASE_URL: str = Field("", env="PUBLIC_REDIRECT_BASE_URL")

    # Shared secret guarding every /api/v1/internal/* service endpoint.
    # Compared in constant time against the X-Service-Key header. Never sent
    # to browsers; the agent gateway holds it to call internal endpoints.
    INTERNAL_SERVICE_KEY: str = Field("", env="INTERNAL_SERVICE_KEY")

    # WhatsApp channel enabled flag — when true, the notification worker also
    # dispatches the WHATSAPP channel (via the gateway's send endpoint).
    WHATSAPP_ENABLED: bool = Field(False, env="WHATSAPP_ENABLED")
    # Gateway base URL the notification worker uses to send WhatsApp messages.
    AGENT_GATEWAY_URL: str = Field("", env="AGENT_GATEWAY_URL")

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == "development"

    @property
    def is_staging(self) -> bool:
        return self.ENVIRONMENT == "staging"

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def async_database_url(self) -> str:
        """Ensure the database URL uses an async driver."""
        url = self.DATABASE_URL
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif url.startswith(("mysql://", "mariadb://")):
            url = url.replace("mysql://", "mysql+asyncmy://", 1)
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
