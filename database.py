"""
database.py — Semua operasi SQLite untuk Moodle Auto-Attendance Bot.

Menggunakan:
  - PRAGMA journal_mode=WAL  : aman untuk akses concurrent (bot + worker)
  - PRAGMA foreign_keys=ON   : enforce ON DELETE CASCADE
  - Context manager          : auto-commit / rollback, auto-close connection
"""

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Generator, Optional

from config import DB_PATH, TZ_WIB

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Connection factory
# ---------------------------------------------------------------------------

@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    """
    Context manager yang membuat koneksi SQLite dengan pengaturan WAL,
    busy_timeout, synchronous NORMAL, dan foreign keys, lalu commit/rollback
    otomatis, dan menutup koneksi setelah blok `with` selesai.

    Penggunaan:
        with get_conn() as conn:
            conn.execute("INSERT INTO ...")
    """
    conn = sqlite3.connect(DB_PATH, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row          # akses kolom by name
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema initialization
# ---------------------------------------------------------------------------

def init_db() -> None:
    """
    Membuat semua tabel yang diperlukan jika belum ada.
    Dipanggil sekali saat startup dari main.py.
    """
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id          INTEGER PRIMARY KEY,
                moodle_username      TEXT    NOT NULL,
                moodle_password_enc  TEXT    NOT NULL,
                is_active            INTEGER DEFAULT 1,
                updated_at           TEXT
            );

            CREATE TABLE IF NOT EXISTS schedules (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                day         TEXT    NOT NULL,
                time        TEXT    NOT NULL,
                lecture_id  TEXT    NOT NULL,
                FOREIGN KEY (telegram_id) REFERENCES users(telegram_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS metadata (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id      INTEGER NOT NULL,
                lecture_id       TEXT    NOT NULL,
                lecture_link     TEXT    NOT NULL,
                attendance_type  TEXT    NOT NULL,
                password         TEXT    DEFAULT '',
                FOREIGN KEY (telegram_id) REFERENCES users(telegram_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS attendance_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                lecture_id  TEXT    NOT NULL,
                date_str    TEXT    NOT NULL,
                status      TEXT    NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_attendance_log
                ON attendance_logs(telegram_id, lecture_id, date_str);

            -- Normalisasi jadwal lama yang tersimpan 1-digit jam (misal '7:30' -> '07:30')
            UPDATE schedules
            SET time = '0' || time
            WHERE length(time) = 4 AND substr(time, 2, 1) = ':';
        """)
    logger.info(f"Database diinisialisasi: {DB_PATH}")


# ---------------------------------------------------------------------------
# Helper: timestamp WIB
# ---------------------------------------------------------------------------

def _now_str() -> str:
    return datetime.now(TZ_WIB).strftime("%Y-%m-%d %H:%M:%S")


def _today_str() -> str:
    return datetime.now(TZ_WIB).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# users table
# ---------------------------------------------------------------------------

def upsert_user(
    telegram_id: int,
    moodle_username: str,
    moodle_password_enc: str,
) -> None:
    """
    INSERT atau UPDATE (UPSERT) data user di tabel users.
    Jika user sudah ada, update username, password terenkripsi, waktu update,
    dan aktifkan kembali is_active = 1 (misal setelah auto-pause karena gagal login).
    """
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, moodle_username, moodle_password_enc, is_active, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                moodle_username     = excluded.moodle_username,
                moodle_password_enc = excluded.moodle_password_enc,
                is_active           = 1,
                updated_at          = excluded.updated_at
            """,
            (telegram_id, moodle_username, moodle_password_enc, _now_str()),
        )


def get_user(telegram_id: int) -> Optional[sqlite3.Row]:
    """Mengembalikan baris user berdasarkan telegram_id, atau None jika tidak ada."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()


def get_all_active_users() -> list[sqlite3.Row]:
    """Mengembalikan semua user dengan is_active = 1."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE is_active = 1"
        ).fetchall()


def toggle_user_active(telegram_id: int) -> int:
    """
    Membalik status is_active (0 → 1 atau 1 → 0).
    Mengembalikan status baru setelah toggle.
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET is_active = 1 - is_active, updated_at = ? WHERE telegram_id = ?",
            (_now_str(), telegram_id),
        )
        row = conn.execute(
            "SELECT is_active FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return row["is_active"] if row else 0


def set_user_active(telegram_id: int, active: bool) -> None:
    """Mengatur status is_active user secara eksplisit (1 atau 0)."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET is_active = ?, updated_at = ? WHERE telegram_id = ?",
            (1 if active else 0, _now_str(), telegram_id),
        )


def delete_user(telegram_id: int) -> None:
    """
    Menghapus user dan seluruh data terkait (schedules, metadata) via CASCADE.
    attendance_logs dihapus manual karena tidak memiliki FK ke users.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))
        conn.execute(
            "DELETE FROM attendance_logs WHERE telegram_id = ?", (telegram_id,)
        )


# ---------------------------------------------------------------------------
# schedules table
# ---------------------------------------------------------------------------

def replace_schedules(telegram_id: int, rows: list[dict]) -> None:
    """
    Menghapus semua jadwal lama milik user lalu bulk-insert jadwal baru
    dalam satu transaksi.

    Args:
        telegram_id: ID Telegram user.
        rows: List dict dengan key 'day', 'time', 'lecture_id'.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM schedules WHERE telegram_id = ?", (telegram_id,))
        conn.executemany(
            "INSERT INTO schedules (telegram_id, day, time, lecture_id) VALUES (?, ?, ?, ?)",
            [(telegram_id, r["day"], r["time"], r["lecture_id"]) for r in rows],
        )


def get_schedules(telegram_id: int) -> list[sqlite3.Row]:
    """Mengembalikan semua jadwal milik satu user, diurutkan hari & waktu."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM schedules WHERE telegram_id = ? ORDER BY day, time",
            (telegram_id,),
        ).fetchall()


def get_active_schedules_now(day_abbr: str, current_time_str: str) -> list[sqlite3.Row]:
    """
    Mengembalikan semua baris schedules (beserta telegram_id) yang:
      - Hari cocok dengan day_abbr (format 3-char: Mon, Tue, ...)
      - Waktu jadwal <= current_time_str (format HH:MM)
      - User is_active = 1
      - Belum tercatat SUKSES di attendance_logs hari ini

    Catatan: filter window waktu (max 2.5 jam) ditangani di level
    moodle_worker_job agar lebih fleksibel.
    """
    today = _today_str()
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT s.*, u.moodle_username, u.moodle_password_enc
            FROM schedules s
            JOIN users u ON s.telegram_id = u.telegram_id
            WHERE u.is_active = 1
              AND s.day = ?
              AND s.time <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM attendance_logs al
                  WHERE al.telegram_id = s.telegram_id
                    AND al.lecture_id  = s.lecture_id
                    AND al.date_str    = ?
                    AND al.status      = 'success'
              )
            """,
            (day_abbr, current_time_str, today),
        ).fetchall()


# ---------------------------------------------------------------------------
# metadata table
# ---------------------------------------------------------------------------

def replace_metadata(telegram_id: int, rows: list[dict]) -> None:
    """
    Menghapus semua metadata lama milik user lalu bulk-insert baru
    dalam satu transaksi.

    Args:
        telegram_id: ID Telegram user.
        rows: List dict dengan key 'lecture_id', 'lecture_link',
              'attendance_type', 'password'.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM metadata WHERE telegram_id = ?", (telegram_id,))
        conn.executemany(
            """
            INSERT INTO metadata
                (telegram_id, lecture_id, lecture_link, attendance_type, password)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    telegram_id,
                    r["lecture_id"],
                    r["lecture_link"],
                    r["attendance_type"],
                    r.get("password", ""),
                )
                for r in rows
            ],
        )


def get_metadata(telegram_id: int, lecture_id: str) -> Optional[sqlite3.Row]:
    """Mengembalikan metadata satu mata kuliah milik user, atau None."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM metadata WHERE telegram_id = ? AND lecture_id = ?",
            (telegram_id, lecture_id),
        ).fetchone()


def get_all_metadata(telegram_id: int) -> list[sqlite3.Row]:
    """Mengembalikan semua metadata milik satu user."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM metadata WHERE telegram_id = ?", (telegram_id,)
        ).fetchall()


# ---------------------------------------------------------------------------
# attendance_logs table
# ---------------------------------------------------------------------------

def log_attendance(
    telegram_id: int,
    lecture_id: str,
    status: str,
) -> bool:
    """
    Mencatat hasil absensi ke tabel attendance_logs.
    Menggunakan UPSERT agar jika percobaan sebelumnya gagal ('failed')
    dan percobaan berikutnya berhasil ('success'), status di-update menjadi
    'success'. Namun jika status sudah 'success', tidak akan pernah ditimpa.

    Args:
        telegram_id: ID Telegram user.
        lecture_id: Nama / ID mata kuliah.
        date_str: Tanggal hari ini (YYYY-MM-DD).
        status: 'success', 'failed', 'skipped', dll.

    Returns:
        True jika baris baru berhasil diinsert atau di-update, False jika sudah 'success'.
    """
    today = _today_str()
    with get_conn() as conn:
        cursor = conn.execute(
            """
            INSERT INTO attendance_logs
                (telegram_id, lecture_id, date_str, status)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id, lecture_id, date_str) DO UPDATE SET
                status = excluded.status
            WHERE attendance_logs.status != 'success'
            """,
            (telegram_id, lecture_id, today, status),
        )
        return cursor.rowcount > 0


def cleanup_old_logs(days: int = 30) -> int:
    """
    Menghapus catatan attendance_logs yang lebih lama dari `days` hari
    agar ukuran file SQLite di VPS tetap ramping dalam jangka panjang.

    Returns:
        Jumlah baris log lama yang dihapus.
    """
    cutoff = (datetime.now(TZ_WIB) - timedelta(days=days)).strftime("%Y-%m-%d")
    with get_conn() as conn:
        cursor = conn.execute(
            "DELETE FROM attendance_logs WHERE date_str < ?",
            (cutoff,),
        )
        return cursor.rowcount


def has_success_log_today(telegram_id: int, lecture_id: str) -> bool:
    """
    Mengecek apakah sudah ada log sukses untuk user + mata kuliah + hari ini.
    Dipakai sebagai guard di worker sebelum mencoba absen ulang.
    """
    today = _today_str()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM attendance_logs
            WHERE telegram_id = ? AND lecture_id = ? AND date_str = ? AND status = 'success'
            """,
            (telegram_id, lecture_id, today),
        ).fetchone()
        return row is not None
