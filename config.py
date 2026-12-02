import os
import warnings
from pathlib import Path

from dotenv import load_dotenv

from scripts.database_path import resolve_database_path

# Load variables from .env file
load_dotenv(Path(__file__).resolve().parent / ".env")


class Config:
    _env = (
        (os.environ.get("ANKI_PI_ENV") or os.environ.get("FLASK_ENV") or "")
        .strip()
        .lower()
    )
    _debug = os.environ.get("FLASK_DEBUG", "False").strip().lower() in ("true", "1")

    SECRET_KEY = os.environ.get("SECRET_KEY")
    if not SECRET_KEY:
        if _env == "production":
            raise RuntimeError(
                "生產環境（ANKI_PI_ENV=production 或 FLASK_ENV=production）下必須配置 SECRET_KEY 環境變數！"
            )
        # 僅在開發環境使用預設值並發出警告
        warnings.warn(
            "⚠️ 開發環境使用預設 SECRET_KEY，請在 .env 中設定 SECRET_KEY！",
            RuntimeWarning,
            stacklevel=2,
        )
        # Dev-only fallback secret; production raises RuntimeError above.
        SECRET_KEY = "default-dev-secret-key-change-me"  # nosec B105

    DATABASE_PATH = str(resolve_database_path())
    DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
    MAX_CONTENT_LENGTH = 2 * 1024 * 1024  # 2MB limit to protect Pi memory
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SEND_FILE_MAX_AGE_DEFAULT = 0 if _debug else 3600
    WTF_CSRF_TIME_LIMIT = 28800  # 8 hours for long study sessions
