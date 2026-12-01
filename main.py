"""
main.py — Entry point aplikasi Multi-User Moodle Auto-Attendance Bot.

Arsitektur:
  - python-telegram-bot 21.x (asyncio native) dengan JobQueue
  - SQLite WAL + Fernet encryption
  - Background worker setiap 3 menit via job_queue.run_repeating()
  - Semua operasi Moodle (blocking) dijalankan via asyncio.to_thread()
"""

import asyncio
import html
import logging
import random
import time
from datetime import datetime, timedelta

from telegram import Bot
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Validasi konfigurasi PERTAMA KALI sebelum import modul lain yang bergantung padanya
from config import (
    DB_PATH,
    ERROR_NOTIFY_COOLDOWN_SECONDS,
    LOGIN_MAX_FAILURES,
    MOODLE_LOGIN_URL,
    PRIORITY_NIMS,
    TELEGRAM_BOT_TOKEN,
    TZ_WIB,
    WORKER_ACTIVE_END,
    WORKER_ACTIVE_START,
    WORKER_INTERVAL_SECONDS,
    WORKER_JITTER_MAX_SECONDS,
    validate_config,
)

validate_config()  # Keluar dengan pesan instruktif jika env var tidak lengkap

import database as db
from bot_handlers import (
    build_login_conversation,
    cmd_absen_sekarang,
    cmd_hapus_akun,
    cmd_help,
    cmd_start,
    cmd_status,
    cmd_template,
    cmd_toggle,
    handle_csv_upload,
)
from crypto_utils import decrypt_str
from moodle_client import (
    LectureMeta,
    invalidate_session_cache,
    msg_worker_start,
    run_attendance_for_user,
)

logger = logging.getLogger(__name__)

# Batasi maksimal 3 user diproses paralel ke server Moodle dalam satu waktu
# agar cepat selesai tanpa membuat server kampus rate-limit / overload RAM VPS.
WORKER_CONCURRENCY_LIMIT = 3

# Tracker in-memory untuk proteksi lockout login & cooldown notifikasi error
_login_fail_counts: dict[int, int] = {}
_error_notify_last_sent: dict[tuple[int, str], float] = {}


def _user_priority_key(item: tuple[int, list]) -> tuple[int, int]:
    """Urutkan user agar NIM di PRIORITY_NIMS selalu berada di kloter terdepan."""
    _, schedules = item
    username = schedules[0]["moodle_username"] if schedules else ""
    if username in PRIORITY_NIMS:
        return (0, PRIORITY_NIMS.index(username))
    return (1, 0)


# ---------------------------------------------------------------------------
# Background Worker Job (setiap 3 menit)
# ---------------------------------------------------------------------------

async def moodle_worker_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Job yang dijadwalkan setiap WORKER_INTERVAL_SECONDS detik.

    Alur kerja:
      1. Ambil hari & waktu saat ini (ZoneInfo Asia/Jakarta)
      2. Bersihkan log absensi lama (> 30 hari) agar DB tetap ramping
      3. Query semua jadwal yang cocok + belum log sukses hari ini
      4. Per user: kumpulkan metadata, jalankan login + absensi di thread (paralel maks 3)
      5. Kirim notifikasi Telegram hasil ke masing-masing user
      6. Setiap user diisolasi dengan try-except agar user lain tidak terganggu
    """
    now = datetime.now(TZ_WIB)
    current_day = now.strftime("%A")[:3]       # Mon, Tue, ...
    current_time_str = now.strftime("%H:%M")   # HH:MM

    if not (WORKER_ACTIVE_START <= current_time_str <= WORKER_ACTIVE_END):
        logger.debug(
            f"[Worker] Di luar jam operasional ({WORKER_ACTIVE_START}-{WORKER_ACTIVE_END} WIB), dilewati."
        )
        return

    logger.info(
        f"[Worker] Siklus dimulai — {now.strftime('%Y-%m-%d %H:%M:%S WIB')} "
        f"(hari={current_day}, waktu={current_time_str})"
    )

    # Bersihkan log lama (>30 hari) secara ringan
    try:
        deleted_logs = db.cleanup_old_logs(30)
        if deleted_logs > 0:
            logger.info(f"[Worker] Membersihkan {deleted_logs} log absensi lama (>30 hari).")
    except Exception as e:
        logger.warning(f"[Worker] Gagal menjalankan cleanup_old_logs: {e}")

    # Ambil semua jadwal aktif yang harus diproses sekarang
    # (hari cocok, jam mulai <= sekarang, belum sukses hari ini)
    try:
        due_schedules = db.get_active_schedules_now(current_day, current_time_str)
    except Exception as e:
        logger.error(f"[Worker] Gagal query jadwal dari DB: {e}")
        return

    if not due_schedules:
        logger.info("[Worker] Tidak ada jadwal yang perlu diproses saat ini.")
        return

    logger.info(f"[Worker] {len(due_schedules)} jadwal ditemukan untuk diproses.")

    # Kelompokkan jadwal berdasarkan telegram_id
    by_user: dict[int, list] = {}
    for sched in due_schedules:
        tid = sched["telegram_id"]
        by_user.setdefault(tid, []).append(sched)

    semaphore = asyncio.Semaphore(WORKER_CONCURRENCY_LIMIT)

    async def _run_isolated(tid: int, schedules: list) -> None:
        async with semaphore:
            try:
                await _process_user_attendance(context.bot, tid, schedules, now)
            except Exception as e:
                logger.error(
                    f"[Worker] Error tidak tertangani untuk user {tid}: {e}",
                    exc_info=True,
                )

    # Urutkan agar NIM prioritas selalu masuk kloter pertama
    ordered_users = sorted(by_user.items(), key=_user_priority_key)

    # Proses user secara paralel terkontrol (maksimal WORKER_CONCURRENCY_LIMIT user sekaligus)
    await asyncio.gather(
        *(_run_isolated(tid, scheds) for tid, scheds in ordered_users)
    )

    logger.info("[Worker] Siklus selesai.")


async def _process_user_attendance(
    bot: Bot,
    telegram_id: int,
    user_schedules: list,
    now: datetime,
) -> None:
    """
    Memproses absensi untuk satu user: validasi window waktu, kumpulkan
    metadata, decrypt password, jalankan absensi di thread, kirim notifikasi.
    """
    # Ambil data user dari DB (username + password terenkripsi)
    user = db.get_user(telegram_id)
    if not user:
        logger.warning(f"[Worker] User {telegram_id} tidak ditemukan di DB, dilewati.")
        return

    username = user["moodle_username"]

    # Dekripsi password
    try:
        plain_password = decrypt_str(user["moodle_password_enc"])
    except Exception as e:
        logger.error(
            f"[Worker] Gagal dekripsi password user {telegram_id} ({username}): {e}"
        )
        await _safe_send(
            bot, telegram_id,
            f"<b>Gagal mendekripsi password tersimpan.</b>\n"
            f"Silakan perbarui dengan /login.\n"
            f"<code>{html.escape(str(e)[:200])}</code>"
        )
        return

    # Filter: hanya proses jadwal dalam window 2.5 jam (sesuai logika kode lama)
    metas: list[LectureMeta] = []
    skipped_window: list[str] = []
    skipped_no_meta: list[str] = []

    for sched in user_schedules:
        lid = sched["lecture_id"]

        # Window waktu: jam mulai hingga jam mulai + 2 jam 30 menit
        try:
            start = datetime.strptime(sched["time"], "%H:%M").replace(
                year=now.year, month=now.month, day=now.day, tzinfo=now.tzinfo
            )
            end = start + timedelta(hours=2, minutes=30)
            if not (start <= now < end):
                skipped_window.append(lid)
                continue
        except ValueError:
            logger.warning(f"[Worker] Format waktu tidak valid: {sched['time']} ({lid})")
            continue

        # Cek metadata
        meta_row = db.get_metadata(telegram_id, lid)
        if not meta_row:
            skipped_no_meta.append(lid)
            logger.warning(
                f"[Worker] Metadata tidak ditemukan untuk '{lid}' (user {telegram_id})"
            )
            continue

        metas.append(LectureMeta(
            lecture_id=lid,
            link=meta_row["lecture_link"],
            attendance_type=meta_row["attendance_type"],
            password=meta_row["password"] or "",
        ))

    # Notif untuk jadwal tanpa metadata (penting agar user tahu)
    if skipped_no_meta:
        missing_list = "\n".join(f"  • {html.escape(lid)}" for lid in skipped_no_meta)
        await _safe_send(
            bot, telegram_id,
            f"<b>Jadwal aktif tanpa metadata:</b>\n{missing_list}\n\n"
            f"Upload <b>metadata.csv</b> agar absensi bisa berjalan."
        )

    if not metas:
        logger.info(
            f"[Worker] User {telegram_id} ({username}): tidak ada mata kuliah yang siap diabsen."
        )
        return

    logger.info(
        f"[Worker] User {telegram_id} ({username}): "
        f"akan memproses {len(metas)} mata kuliah."
    )

    # Jitter ringan untuk user non-prioritas agar traffic ke SPADA tidak seragam
    if username not in PRIORITY_NIMS and WORKER_JITTER_MAX_SECONDS > 0:
        await asyncio.sleep(random.uniform(0.5, WORKER_JITTER_MAX_SECONDS))

    # Jalankan login + absensi di thread terpisah (blocking I/O)
    try:
        results = await asyncio.to_thread(
            run_attendance_for_user,
            username,
            plain_password,
            metas,
            username,
        )
    except Exception as e:
        logger.error(
            f"[Worker] Error saat run_attendance_for_user untuk user {telegram_id}: {e}",
            exc_info=True,
        )
        await _safe_send(
            bot, telegram_id,
            f"<b>Error tidak terduga saat menjalankan absensi:</b>\n"
            f"<code>{html.escape(str(e)[:300])}</code>"
        )
        return

    # Tangani kegagalan login (cegah spam notifikasi & account lockout SPADA)
    if results and any(r.login_failed for r in results):
        fail_count = _login_fail_counts.get(telegram_id, 0) + 1
        _login_fail_counts[telegram_id] = fail_count
        if fail_count >= LOGIN_MAX_FAILURES:
            db.set_user_active(telegram_id, False)
            invalidate_session_cache(username)
            _login_fail_counts.pop(telegram_id, None)
            logger.warning(
                f"[Worker] User {telegram_id} ({username}) dinonaktifkan otomatis "
                f"setelah {fail_count}x login gagal berturut-turut."
            )
            await _safe_send(
                bot, telegram_id,
                "<b>Auto-Attendance Dijeda Otomatis</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"Login Moodle untuk <code>{html.escape(username)}</code> gagal "
                f"<b>{fail_count}x berturut-turut</b>.\n\n"
                "Untuk mencegah spam notifikasi dan menghindari <i>account lockout</i> "
                "di SPADA, absensi otomatis Anda dinonaktifkan sementara.\n"
                "Silakan perbarui kredensial dengan /login untuk mengaktifkan kembali."
            )
        else:
            first_msg = next((r.message for r in results if r.message), "")
            if first_msg:
                await _safe_send(
                    bot, telegram_id,
                    f"{first_msg}\n\n"
                    "<i>Jika gagal lagi pada siklus berikutnya, bot akan menjeda "
                    "otomatis untuk melindungi akun SPADA Anda.</i>"
                )
        return

    # Login berhasil — reset counter kegagalan login
    _login_fail_counts.pop(telegram_id, None)

    # Kirim hasil & catat ke attendance_logs
    now_mono = time.monotonic()
    for result in results:
        if result.skipped:
            # Dosen belum buka sesi — tidak perlu notifikasi, ini normal
            logger.info(
                f"[Worker] [{username}] '{result.lecture_id}' — sesi belum dibuka, dilewati."
            )
            continue

        if result.success:
            _error_notify_last_sent.pop((telegram_id, result.lecture_id), None)
            if result.message:
                await _safe_send(bot, telegram_id, result.message)
        else:
            last_sent = _error_notify_last_sent.get((telegram_id, result.lecture_id), 0.0)
            if (now_mono - last_sent) >= ERROR_NOTIFY_COOLDOWN_SECONDS:
                if result.message:
                    await _safe_send(bot, telegram_id, result.message)
                _error_notify_last_sent[(telegram_id, result.lecture_id)] = now_mono
            else:
                logger.info(
                    f"[Worker] [{username}] Notifikasi gagal '{result.lecture_id}' "
                    "ditahan sementara (cooldown aktif)."
                )

        status = "success" if result.success else "failed"
        inserted = db.log_attendance(telegram_id, result.lecture_id, status)
        if not inserted:
            logger.info(
                f"[Worker] Log duplikat untuk '{result.lecture_id}' (user {telegram_id}), dilewati."
            )


async def _safe_send(bot: Bot, chat_id: int, text: str) -> None:
    """Kirim pesan Telegram dengan penanganan error agar tidak crash worker."""
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.error(f"[Worker] Gagal mengirim notifikasi ke {chat_id}: {e}")


# ---------------------------------------------------------------------------
# Startup notification
# ---------------------------------------------------------------------------

async def on_startup(application: Application) -> None:
    """
    Callback yang dipanggil saat bot selesai diinisialisasi.
    Mengirim notifikasi startup ke semua user aktif.
    """
    logger.info("Bot berhasil diinisialisasi. Mengirim notifikasi startup...")
    try:
        active_users = db.get_all_active_users()
        startup_text = msg_worker_start(len(active_users))
        for user in active_users:
            await _safe_send(application.bot, user["telegram_id"], startup_text)
        logger.info(f"Notifikasi startup dikirim ke {len(active_users)} user aktif.")
    except Exception as e:
        logger.error(f"Gagal mengirim notifikasi startup: {e}")


async def global_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Global error handler untuk menangkap exception dari handler/polling Telegram."""
    logger.error(
        f"Exception saat memproses update Telegram: {context.error}",
        exc_info=context.error,
    )


# ---------------------------------------------------------------------------
# Application builder & handler registration
# ---------------------------------------------------------------------------

def build_application() -> Application:
    """
    Membangun Application python-telegram-bot dengan semua handler dan job.
    """
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(on_startup)
        .build()
    )

    app.add_error_handler(global_error_handler)

    # ── Command handlers ────────────────────────────────────────────────────
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("template", cmd_template))
    app.add_handler(CommandHandler("upload", cmd_template))
    app.add_handler(CommandHandler("csv", cmd_template))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("toggle", cmd_toggle))
    app.add_handler(CommandHandler("absen_sekarang", cmd_absen_sekarang))
    app.add_handler(CommandHandler("hapus_akun", cmd_hapus_akun))

    # ── ConversationHandler untuk /login ────────────────────────────────────
    app.add_handler(build_login_conversation())

    # ── CSV upload handler ──────────────────────────────────────────────────
    app.add_handler(
        MessageHandler(
            filters.Document.FileExtension("csv"),
            handle_csv_upload,
        )
    )

    # ── Background worker: setiap 3 menit, pertama kali 15 detik setelah start
    app.job_queue.run_repeating(
        moodle_worker_job,
        interval=WORKER_INTERVAL_SECONDS,
        first=15,
        name="moodle_attendance_worker",
    )

    logger.info(
        f"Background worker dijadwalkan: interval={WORKER_INTERVAL_SECONDS}s, first=15s"
    )

    return app


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    logger.info("=" * 60)
    logger.info("  Moodle Auto-Attendance Bot — Multi-User Edition")
    logger.info(f"  DB    : {DB_PATH}")
    logger.info(f"  Moodle: {MOODLE_LOGIN_URL}")
    logger.info("=" * 60)

    # Inisialisasi database (buat tabel jika belum ada)
    db.init_db()

    # Bangun dan jalankan aplikasi
    application = build_application()

    logger.info("Bot berjalan... Tekan Ctrl+C untuk menghentikan.")
    application.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,  # Abaikan update yang antre selama bot mati
    )

    logger.info("Bot berhenti dengan bersih.")


if __name__ == "__main__":
    main()
