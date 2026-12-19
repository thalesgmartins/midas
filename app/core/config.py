"""Configurações centrais da aplicação."""

import os
import secrets
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

try:
    APP_VERSION = version("midas")
except PackageNotFoundError:
    APP_VERSION = "0.12.0"

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DATA_DIR / 'midas.db'}")
TESTING = os.getenv("TESTING") == "1"

# Autenticação Google OAuth 2.0 (acesso exclusivo por allowlist de e-mail)
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
MIDAS_API_TOKEN = os.getenv("MIDAS_API_TOKEN", "")
SESSION_MAX_AGE_SECONDS = int(
    os.getenv("SESSION_MAX_AGE_SECONDS", str(60 * 60 * 24 * 7))
)
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv(
    "GOOGLE_REDIRECT_URI",
    "http://localhost:8001/auth/google/callback",
)
ALLOWED_EMAILS: set[str] = {
    email.strip().lower()
    for email in os.getenv("ALLOWED_EMAILS", "").split(",")
    if email.strip()
}

# Integrações opcionais da Fase 3 (Monitor CVM) e cotações B3
BRAPI_TOKEN = os.getenv("BRAPI_TOKEN", "")
QUOTE_TIMEOUT_SECONDS = float(os.getenv("QUOTE_TIMEOUT_SECONDS", "10.0"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")

# Provedor de IA local/batch via colab-manager (Ollama / OpenAI-compatible)
COLAB_MANAGER_URL = os.getenv("COLAB_MANAGER_URL", "").strip().rstrip("/")
COLAB_MANAGER_API_KEY = os.getenv("COLAB_MANAGER_API_KEY", "").strip()
COLAB_MANAGER_PRESET = os.getenv("COLAB_MANAGER_PRESET", "ollama-l4-batch").strip()
COLAB_MANAGER_MODEL = os.getenv("COLAB_MANAGER_MODEL", "qwen3:14b").strip()
COLAB_MANAGER_LLM_BASE_URL = (
    os.getenv("COLAB_MANAGER_LLM_BASE_URL", "").strip().rstrip("/")
)
COLAB_MANAGER_TIMEOUT_SEC = int(os.getenv("COLAB_MANAGER_TIMEOUT_SEC", "600"))

# Integracao Open Finance via Pluggy / Meu Pluggy
PLUGGY_API_BASE_URL = os.getenv("PLUGGY_API_BASE_URL", "https://api.pluggy.ai").rstrip(
    "/"
)
PLUGGY_CLIENT_ID = os.getenv("PLUGGY_CLIENT_ID", "")
PLUGGY_CLIENT_SECRET = os.getenv("PLUGGY_CLIENT_SECRET", "")
PLUGGY_WEBHOOK_SECRET = os.getenv("PLUGGY_WEBHOOK_SECRET", "")
PLUGGY_WEBHOOK_URL = os.getenv("PLUGGY_WEBHOOK_URL", "")
PLUGGY_ITEM_ID = os.getenv("PLUGGY_ITEM_ID", "")


def is_auth_enabled() -> bool:
    """Ativa login quando as credenciais Google OAuth estão configuradas.

    Returns:
        Resultado da operação.
    """
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET) and not TESTING


def is_pluggy_enabled() -> bool:
    """Indica se as credenciais da API Pluggy estão configuradas.

    Returns:
        ``True`` quando ``PLUGGY_CLIENT_ID`` e ``PLUGGY_CLIENT_SECRET`` existem.
    """
    return bool(PLUGGY_CLIENT_ID.strip() and PLUGGY_CLIENT_SECRET.strip())
