"""
config.py — Pusat konfigurasi aplikasi.

Memuat environment variable dari file .env (jika ada), memvalidasi key
yang wajib ada, dan menyediakan konstanta global yang dipakai modul lain.
"""

import logging
import os
import sys
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Load .env (opsional — hanya saat development lokal)
# ---------------------------------------------------------------------------
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv tidak dipasang di produksi — tidak masalah

# ---------------------------------------------------------------------------
# Logging Setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
# Kurangi verbositas library pihak ketiga
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Timezone
# ---------------------------------------------------------------------------
TZ_WIB = ZoneInfo("Asia/Jakarta")

# ---------------------------------------------------------------------------
# Variabel wajib dari environment
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
MASTER_SECRET_KEY: str  = os.environ.get("MASTER_SECRET_KEY", "")
MOODLE_LOGIN_URL: str   = os.environ.get(
    "MOODLE_LOGIN_URL", "https://spada.upnyk.ac.id/login/index.php"
)
DB_PATH: str = os.environ.get("DB_PATH", "moodle_bot.db")

# Interval worker (detik) — 3 menit
WORKER_INTERVAL_SECONDS: int = 180

# Jam operasional background worker (WIB, format HH:MM inklusif)
# Di luar rentang ini worker tidak query DB maupun menghubungi SPADA,
# namun handler Telegram (/login, upload CSV, /status, dll.) tetap aktif 24/7.
WORKER_ACTIVE_START: str = "05:00"
WORKER_ACTIVE_END: str = "19:00"

# Jitter acak (detik) sebelum request user non-prioritas agar traffic tidak seragam
WORKER_JITTER_MAX_SECONDS: float = 3.0

# NIM prioritas yang selalu ditempatkan di urutan terdepan tiap siklus worker
PRIORITY_NIMS: tuple[str, ...] = ("123240107", "123240123")

# Batas gagal login berturut-turut sebelum akun otomatis dinonaktifkan (cegah lockout SPADA)
LOGIN_MAX_FAILURES: int = 2

# Cooldown notifikasi error non-login per mata kuliah (detik) — 30 menit
ERROR_NOTIFY_COOLDOWN_SECONDS: int = 1800

# ---------------------------------------------------------------------------
# Validasi saat startup
# ---------------------------------------------------------------------------

def validate_config() -> None:
    """
    Validasi semua env var kritis saat startup.
    Akan mencetak pesan error instruktif dan keluar jika ada yang kurang.
    """
    errors: list[str] = []

    if not TELEGRAM_BOT_TOKEN:
        errors.append(
            "  ✗ TELEGRAM_BOT_TOKEN belum di-set.\n"
            "    → Dapatkan token dari @BotFather dan set env var ini."
        )

    if not MASTER_SECRET_KEY:
        errors.append(
            "  ✗ MASTER_SECRET_KEY belum di-set.\n"
            "    → Generate key baru dengan perintah:\n"
            '      python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"\n'
            "    → Lalu set sebagai env var MASTER_SECRET_KEY."
        )
    else:
        # Validasi apakah key valid sebagai Fernet key
        try:
            from cryptography.fernet import Fernet, InvalidToken
            Fernet(MASTER_SECRET_KEY.encode())
        except Exception:
            errors.append(
                "  ✗ MASTER_SECRET_KEY tidak valid sebagai Fernet key.\n"
                "    → Generate ulang dengan:\n"
                '      python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            )

    if errors:
        logger.critical(
            "Konfigurasi tidak lengkap. Program tidak dapat dimulai:\n"
            + "\n".join(errors)
        )
        sys.exit(1)

    logger.info("Konfigurasi berhasil divalidasi.")
    logger.info(f"  Bot Token : ...{TELEGRAM_BOT_TOKEN[-8:]}")
    logger.info(f"  DB Path   : {DB_PATH}")
    logger.info(f"  Moodle URL: {MOODLE_LOGIN_URL}")
