"""
bot_handlers.py — Semua handler interaktif Telegram Bot.

Handler yang diimplementasikan:
  /start & /help        — Petunjuk penggunaan
  /template             — Kirim 2 file CSV contoh via BytesIO
  /login                — ConversationHandler (username → password → upsert DB)
  /status               — Info akun + validasi kelengkapan jadwal vs metadata
  /toggle               — Pause / resume absensi otomatis
  /absen_sekarang       — Trigger manual absensi untuk user yang memanggil
  /hapus_akun           — Hapus seluruh data user dari DB
  CSV upload handler    — Auto-detect jenis CSV, validasi, simpan ke DB
"""

import asyncio
import csv
import io
import logging
from datetime import datetime, timedelta
from urllib.parse import urlparse

from telegram import Document, Update
from telegram.constants import ParseMode
from telegram.ext import (
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import database as db
from config import TZ_WIB
from crypto_utils import decrypt_str, encrypt_str
from moodle_client import (
    LectureMeta,
    invalidate_session_cache,
    run_attendance_for_user,
    test_login,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ConversationHandler states
# ---------------------------------------------------------------------------
ASK_USERNAME, ASK_PASSWORD = range(2)

# ---------------------------------------------------------------------------
# Day normalization map
# Jadwal disimpan sebagai 3-char abbreviation (Mon, Tue, ...) sesuai kode lama.
# Input user via CSV bisa bermacam-macam format.
# ---------------------------------------------------------------------------
_DAY_NORMALIZE: dict[str, str] = {
    # English full & abbreviated
    "monday": "Mon", "mon": "Mon",
    "tuesday": "Tue", "tue": "Tue",
    "wednesday": "Wed", "wed": "Wed",
    "thursday": "Thu", "thu": "Thu",
    "friday": "Fri", "fri": "Fri",
    "saturday": "Sat", "sat": "Sat",
    "sunday": "Sun", "sun": "Sun",
    # Indonesian
    "senin": "Mon",
    "selasa": "Tue",
    "rabu": "Wed",
    "kamis": "Thu",
    "jumat": "Fri", "jum'at": "Fri",
    "sabtu": "Sat",
    "minggu": "Sun", "ahad": "Sun",
}

_DAY_ORDER = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_DAY_LABEL = {
    "Mon": "Senin", "Tue": "Selasa", "Wed": "Rabu", "Thu": "Kamis",
    "Fri": "Jumat", "Sat": "Sabtu", "Sun": "Minggu",
}


def normalize_day(raw: str) -> str | None:
    """
    Normalisasi nama hari ke format 3-char (Mon, Tue, ...).
    Mengembalikan None jika tidak dikenali.
    """
    return _DAY_NORMALIZE.get(raw.strip().lower())


def normalize_time(raw: str) -> str | None:
    """
    Validasi dan normalisasi jam kuliah (misal '7:30' atau '07:30') menjadi
    format baku 2-digit 'HH:MM' agar perbandingan string di SQLite selalu akurat.
    Mengembalikan None jika format waktu tidak valid.
    """
    cleaned = raw.strip().replace(".", ":")
    try:
        parsed = datetime.strptime(cleaned, "%H:%M")
        return parsed.strftime("%H:%M")
    except ValueError:
        return None


def validate_attendance_link(link: str, att_type: str = "2") -> str | None:
    """
    Validasi URL absensi Moodle.
    Untuk tipe 2 (Tombol Hadir) dan 3 (Password), wajib mengarah ke modul
    attendance (/mod/attendance/). Untuk tipe 1 (Direct Link), boleh URL http(s)
    halaman Moodle apa saja.
    Mengembalikan pesan error jika tidak valid, atau None jika valid.
    """
    parsed = urlparse(link.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "URL tidak valid (harus diawali http:// atau https://)"

    if att_type == "1":
        return None

    path_lower = parsed.path.lower()
    if "/mod/attendance/" not in path_lower:
        if "/course/" in path_lower:
            return (
                "link mengarah ke halaman mata kuliah (/course/), "
                "bukan halaman presensi (/mod/attendance/view.php?id=...). "
                "Jika ingin absen cukup dengan membuka halaman course, ubah Attendance_Type menjadi 1"
            )
        return "link harus mengarah ke modul absensi (/mod/attendance/view.php?id=...)"

    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _detect_delimiter(sample: str) -> str:
    """Deteksi delimiter CSV secara otomatis (koma atau titik koma)."""
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;")
        return dialect.delimiter
    except csv.Error:
        # Fallback: hitung mana yang lebih banyak
        return ";" if sample.count(";") > sample.count(",") else ","


async def _send_html(update: Update, text: str) -> None:
    """Kirim pesan HTML ke chat user."""
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


def _escape(text: str) -> str:
    """Escape karakter HTML untuk keamanan."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ---------------------------------------------------------------------------
# /start & /help
# ---------------------------------------------------------------------------

HELP_TEXT = """
<b>Moodle Auto-Attendance Bot</b>
━━━━━━━━━━━━━━━━━━━━━━━━━━

Selamat datang! Bot ini akan absen otomatis setiap 3 menit.

<b>Alur Penggunaan:</b>
1. <code>/login</code> — Daftarkan username &amp; password Spada Anda
2. Upload <b>schedule.csv</b> — Jadwal kuliah Anda
3. Upload <b>metadata.csv</b> — Link absensi setiap mata kuliah
4. Bot mulai bekerja otomatis!

<b>Perintah Tersedia:</b>
/start — Tampilkan pesan ini
/help — Tampilkan pesan ini
/login — Daftar / perbarui akun Spada
/template — Dapatkan contoh file CSV
/status — Lihat status &amp; jadwal Anda
/toggle — Pause / resume absensi otomatis
/absen_sekarang — Trigger absensi manual sekarang
/hapus_akun — Hapus semua data Anda dari bot

<b>Format CSV Schedule:</b>
<code>Day,Time,Lecture_ID
Mon,10:30,Praktikum IoT
Tue,13:00,Data Science</code>
Kolom <code>Day</code>: Mon/Tue/Wed/Thu/Fri/Sat/Sun
Kolom <code>Time</code>: Format HH:MM atau H:MM (contoh: 07:30 atau 7:30)

<b>Format CSV Metadata:</b>
<code>Lecture_ID,Lecture_Link,Attendance_Type,Password
Praktikum IoT,https://spada.../mod/attendance/view.php?id=...,2,</code>
Kolom <code>Attendance_Type</code>: 1=Direct Link, 2=Tombol Hadir, 3=Password

Gunakan <code>/template</code> untuk mendapatkan contoh file yang bisa langsung diedit.
"""

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_html(update, HELP_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_html(update, HELP_TEXT)


# ---------------------------------------------------------------------------
# /template — Kirim 2 file CSV contoh via BytesIO
# ---------------------------------------------------------------------------

_TEMPLATE_SCHEDULE = (
    "Day,Time,Lecture_ID\n"
    "Mon,10:30,Praktikum Internet of Things (IoT)\n"
    "Mon,12:30,Internet of Things (IoT)\n"
    "Mon,15:00,Administrasi Server\n"
    "Tue,13:00,Praktikum Data Science\n"
    "Wed,07:30,Global Positioning System\n"
    "Wed,12:30,Kriptografi\n"
    "Thu,07:30,Sistem Operasi\n"
    "Thu,12:30,Data Science\n"
    "Thu,15:00,Manajemen Proyek Perangkat Lunak\n"
    "Fri,13:00,Pengolahan Citra\n"
    "Sat,15:30,Kapita Selekta\n"
)

_TEMPLATE_METADATA = (
    "Lecture_ID,Lecture_Link,Attendance_Type,Password\n"
    "Sistem Operasi,https://spada.upnyk.ac.id/mod/attendance/view.php?id=809875,2,\n"
    "Praktikum Internet of Things (IoT),https://spada.upnyk.ac.id/mod/attendance/view.php?id=818499,2,\n"
    "Data Science,https://spada.upnyk.ac.id/mod/attendance/view.php?id=809101,2,\n"
    "Contoh Password,https://spada.upnyk.ac.id/mod/attendance/view.php?id=999999,3,password123\n"
)


async def cmd_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    intro_text = (
        "<b>Panduan & Format File CSV</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "<b>1. schedule.csv (Jadwal Kuliah)</b>\n"
        "<pre>Day,Time,Lecture_ID\n"
        "Mon,10:30,Praktikum IoT\n"
        "Tue,13:00,Data Science</pre>\n"
        "• Day: Mon / Tue / Wed / Thu / Fri / Sat / Sun (atau Senin-Minggu)\n"
        "• Time: Format HH:MM atau H:MM (contoh: 07:30 atau 7:30)\n"
        "• Lecture_ID: Nama mata kuliah\n\n"
        "<b>2. metadata.csv (Link Absensi)</b>\n"
        "<pre>Lecture_ID,Lecture_Link,Attendance_Type,Password\n"
        "Praktikum IoT,https://spada.upnyk.ac.id/mod/attendance/view.php?id=818499,2,\n"
        "Data Science,https://spada.upnyk.ac.id/mod/attendance/view.php?id=809101,2,</pre>\n"
        "• Attendance_Type: 1 (Direct Link), 2 (Tombol Hadir), 3 (Password)\n"
        "• Password: Wajib jika tipe 3, kosongkan jika tipe 1 atau 2\n\n"
        "File template siap pakai dikirimkan di bawah ini. Anda dapat mendownload, mengedit nilainya, dan mengirimkan file .csv ke bot."
    )
    await update.message.reply_text(intro_text, parse_mode=ParseMode.HTML)

    schedule_bytes = io.BytesIO(_TEMPLATE_SCHEDULE.encode("utf-8"))
    schedule_bytes.name = "contoh_schedule.csv"
    await update.message.reply_document(
        document=schedule_bytes,
        filename="contoh_schedule.csv",
        caption="Template jadwal kuliah",
    )

    metadata_bytes = io.BytesIO(_TEMPLATE_METADATA.encode("utf-8"))
    metadata_bytes.name = "contoh_metadata.csv"
    await update.message.reply_document(
        document=metadata_bytes,
        filename="contoh_metadata.csv",
        caption="Template link absensi",
    )


# ---------------------------------------------------------------------------
# /login — ConversationHandler
# ---------------------------------------------------------------------------

async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point ConversationHandler /login."""
    await _send_html(
        update,
        "<b>Login ke SPADA UPNYK</b>\n\n"
        "Masukkan <b>username / NIM</b> Spada Anda:\n"
        "(Ketik /cancel untuk membatalkan)",
    )
    return ASK_USERNAME


async def received_username(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """State ASK_USERNAME: simpan username, minta password."""
    context.user_data["login_username"] = update.message.text.strip()
    await _send_html(
        update,
        f"Username: <code>{_escape(context.user_data['login_username'])}</code>\n\n"
        "Sekarang masukkan <b>password</b> Spada Anda:\n\n"
        "<i>Pesan password akan otomatis dihapus setelah diterima untuk keamanan.</i>",
    )
    return ASK_PASSWORD


async def received_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    State ASK_PASSWORD: hapus pesan password, test login, simpan ke DB jika valid.
    """
    password = update.message.text.strip()
    username = context.user_data.get("login_username", "")
    telegram_id = update.effective_user.id

    # Aturan Keamanan Wajib: hapus pesan yang berisi password
    try:
        await update.message.delete()
    except Exception as del_err:
        logger.warning(f"Gagal menghapus pesan password: {del_err}")

    status_msg = await _send_html(
        update,
        "<b>Menguji koneksi login ke Spada...</b>\n\nMohon tunggu sebentar.",
    )

    # Panggil test_login via asyncio.to_thread agar tidak memblokir event loop
    try:
        ok, err_msg = await asyncio.to_thread(test_login, username, password)
    except Exception as e:
        logger.error(f"Error saat test_login untuk user {telegram_id}: {e}")
        await _send_html(
            update,
            f"<b>Terjadi kesalahan tak terduga saat menguji login:</b>\n<code>{_escape(str(e))}</code>",
        )
        context.user_data.clear()
        return ConversationHandler.END

    if not ok:
        await _send_html(
            update,
            f"<b>Login Gagal!</b>\n\n{_escape(err_msg)}\n\n"
            "Silakan coba lagi dengan /login.",
        )
        context.user_data.clear()
        return ConversationHandler.END

    # Login berhasil — enkripsi password dan simpan/update ke DB
    try:
        old_user = db.get_user(telegram_id)
        if old_user and old_user["moodle_username"] != username:
            invalidate_session_cache(old_user["moodle_username"])
        password_enc = encrypt_str(password)
        db.upsert_user(
            telegram_id=telegram_id,
            moodle_username=username,
            moodle_password_enc=password_enc,
        )
    except Exception as e:
        logger.error(f"Gagal menyimpan user {telegram_id} ke DB: {e}")
        await _send_html(
            update,
            f"<b>Gagal menyimpan ke database:</b>\n<code>{_escape(str(e))}</code>",
        )
        context.user_data.clear()
        return ConversationHandler.END

    await _send_html(
        update,
        "<b>Login berhasil &amp; akun tersimpan!</b>\n\n"
        f"<b>Username:</b> <code>{_escape(username)}</code>\n\n"
        "<b>Langkah selanjutnya:</b>\n"
        "1. Upload <b>schedule.csv</b> (jadwal kuliah)\n"
        "2. Upload <b>metadata.csv</b> (link absensi)\n\n"
        "<b>Contoh isi schedule.csv:</b>\n"
        "<pre>Day,Time,Lecture_ID\n"
        "Mon,10:30,Praktikum IoT\n"
        "Tue,13:00,Data Science</pre>\n\n"
        "<b>Contoh isi metadata.csv:</b>\n"
        "<pre>Lecture_ID,Lecture_Link,Attendance_Type,Password\n"
        "Praktikum IoT,https://spada.upnyk.ac.id/mod/attendance/view.php?id=818499,2,\n"
        "Data Science,https://spada.upnyk.ac.id/mod/attendance/view.php?id=809101,2,</pre>\n"
        "<i>Keterangan Attendance_Type: 1=Direct Link, 2=Tombol Hadir, 3=Password</i>\n\n"
        "Ketik /template untuk mendownload contoh file template CSV.",
    )

    context.user_data.clear()
    return ConversationHandler.END


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Fallback: batalkan proses login kapan saja."""
    context.user_data.clear()
    await _send_html(update, "<b>Proses login dibatalkan.</b>")
    return ConversationHandler.END


def build_login_conversation() -> ConversationHandler:
    """Membuat dan mengembalikan ConversationHandler untuk /login."""
    return ConversationHandler(
        entry_points=[CommandHandler("login", cmd_login)],
        states={
            ASK_USERNAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_username)
            ],
            ASK_PASSWORD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_password)
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        allow_reentry=True,
        conversation_timeout=300,
    )


# ---------------------------------------------------------------------------
# CSV Upload Handler
# ---------------------------------------------------------------------------

# Kolom wajib untuk setiap jenis file CSV
_SCHEDULE_COLS  = {"Day", "Time", "Lecture_ID"}
_METADATA_COLS  = {"Lecture_ID", "Lecture_Link", "Attendance_Type", "Password"}


async def handle_csv_upload(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Menerima file CSV, mendeteksi jenisnya secara otomatis, memvalidasi,
    lalu menyimpan ke database.
    """
    telegram_id = update.effective_user.id

    # Pastikan user sudah terdaftar
    user = db.get_user(telegram_id)
    if not user:
        await _send_html(
            update,
            "Anda belum terdaftar. Silakan gunakan /login terlebih dahulu.",
        )
        return

    document: Document = update.message.document
    if not document.file_name or not document.file_name.lower().endswith(".csv"):
        await _send_html(update, "Hanya file <b>.csv</b> yang diterima.")
        return

    # Batasi ukuran file CSV maksimal 1 MB untuk melindungi RAM VPS
    if document.file_size and document.file_size > 1_048_576:
        await _send_html(
            update,
            "Ukuran file CSV terlalu besar (maksimal <b>1 MB</b>).",
        )
        return

    await update.message.reply_text("Memproses file CSV...")

    # Unduh file ke memori
    try:
        file = await context.bot.get_file(document.file_id)
        raw_stream = io.BytesIO()
        await file.download_to_memory(raw_stream)
        raw_bytes = raw_stream.getvalue()
    except Exception as e:
        await _send_html(
            update, f"Gagal mengunduh file: <code>{_escape(str(e))}</code>"
        )
        return

    # Decode dengan utf-8-sig (menangani BOM dari Excel)
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode("latin-1")
        except Exception as e:
            await _send_html(
                update, f"Gagal membaca encoding file: <code>{_escape(str(e))}</code>"
            )
            return

    if not text.strip():
        await _send_html(update, "File CSV kosong.")
        return

    # Deteksi delimiter
    sample = text[:2048]
    delimiter = _detect_delimiter(sample)

    # Parse CSV
    try:
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
        rows = list(reader)
    except Exception as e:
        await _send_html(
            update, f"Gagal mem-parse CSV: <code>{_escape(str(e))}</code>"
        )
        return

    if not rows:
        await _send_html(update, "File CSV tidak memiliki data (hanya header).")
        return

    # Strip whitespace dari key dan value
    rows = [
        {k.strip(): (v.strip() if v else "") for k, v in row.items()}
        for row in rows
        if row  # skip baris kosong
    ]

    headers = set(rows[0].keys()) if rows else set()

    # ── Auto-detect jenis file ───────────────────────────────────────────────

    if _SCHEDULE_COLS.issubset(headers):
        await _process_schedule_csv(update, telegram_id, rows)

    elif _METADATA_COLS.issubset(headers):
        await _process_metadata_csv(update, telegram_id, rows)

    else:
        missing_sched = _SCHEDULE_COLS - headers
        missing_meta  = _METADATA_COLS - headers
        await _send_html(
            update,
            "<b>Format CSV tidak dikenali.</b>\n\n"
            f"Header yang ditemukan: <code>{', '.join(sorted(headers))}</code>\n\n"
            "<b>1. Contoh format schedule.csv:</b>\n"
            "<pre>Day,Time,Lecture_ID\n"
            "Mon,10:30,Praktikum IoT\n"
            "Tue,13:00,Data Science</pre>\n\n"
            "<b>2. Contoh format metadata.csv:</b>\n"
            "<pre>Lecture_ID,Lecture_Link,Attendance_Type,Password\n"
            "Praktikum IoT,https://spada.upnyk.ac.id/mod/attendance/view.php?id=818499,2,\n"
            "Data Science,https://spada.upnyk.ac.id/mod/attendance/view.php?id=809101,2,</pre>\n\n"
            "Gunakan /template untuk mendapatkan file template CSV siap pakai.",
        )


async def _process_schedule_csv(
    update: Update, telegram_id: int, rows: list[dict]
) -> None:
    """Validasi dan simpan jadwal kuliah ke tabel schedules."""
    valid_rows: list[dict] = []
    errors: list[str] = []

    for i, row in enumerate(rows, start=2):  # baris 1 = header
        day_raw = row.get("Day", "").strip()
        time_raw = row.get("Time", "").strip()
        lid = row.get("Lecture_ID", "").strip()

        # Validasi: tidak boleh kosong
        if not day_raw or not time_raw or not lid:
            errors.append(f"Baris {i}: kolom kosong (Day='{day_raw}', Time='{time_raw}', Lecture_ID='{lid}')")
            continue

        # Normalisasi hari
        day = normalize_day(day_raw)
        if not day:
            errors.append(f"Baris {i}: nama hari tidak dikenali '{day_raw}'")
            continue

        # Validasi & normalisasi format waktu (HH:MM atau H:MM -> HH:MM)
        time_norm = normalize_time(time_raw)
        if not time_norm:
            errors.append(
                f"Baris {i}: format waktu salah '{time_raw}' "
                "(gunakan HH:MM atau H:MM, contoh 07:30 atau 7:30)"
            )
            continue

        valid_rows.append({"day": day, "time": time_norm, "lecture_id": lid})

    if not valid_rows:
        err_detail = "\n".join(errors[:10])
        await _send_html(
            update,
            f"<b>Tidak ada baris valid dalam file schedule.</b>\n\nError:\n<code>{_escape(err_detail)}</code>",
        )
        return

    # Simpan ke DB dalam 1 transaksi
    try:
        db.replace_schedules(telegram_id, valid_rows)
    except Exception as e:
        await _send_html(
            update, f"Gagal menyimpan jadwal ke database: <code>{_escape(str(e))}</code>"
        )
        return

    # Susun ringkasan per hari
    by_day: dict[str, list[str]] = {d: [] for d in _DAY_ORDER}
    for r in valid_rows:
        by_day[r["day"]].append(f"  {r['time']} — {r['lecture_id']}")

    lines = [f"<b>Jadwal berhasil disimpan!</b> ({len(valid_rows)} mata kuliah)\n"]
    for day_abbr in _DAY_ORDER:
        if by_day[day_abbr]:
            lines.append(f"<b>{_DAY_LABEL[day_abbr]}:</b>")
            lines.extend(by_day[day_abbr])

    if errors:
        lines.append(f"\n<b>{len(errors)} baris dilewati:</b>")
        for e in errors[:5]:
            lines.append(f"  • {_escape(e)}")
        if len(errors) > 5:
            lines.append(f"  ... dan {len(errors) - 5} lainnya.")

    await _send_html(update, "\n".join(lines))


async def _process_metadata_csv(
    update: Update, telegram_id: int, rows: list[dict]
) -> None:
    """Validasi dan simpan metadata absensi ke tabel metadata."""
    valid_rows: list[dict] = []
    errors: list[str] = []

    for i, row in enumerate(rows, start=2):
        lid = row.get("Lecture_ID", "").strip()
        link = row.get("Lecture_Link", "").strip()
        att_type = row.get("Attendance_Type", "").strip()
        password = row.get("Password", "").strip()  # boleh kosong

        # Validasi kolom wajib
        if not lid:
            errors.append(f"Baris {i}: Lecture_ID kosong")
            continue
        if not link:
            errors.append(f"Baris {i}: Lecture_Link kosong untuk '{lid}'")
            continue
        if att_type not in ("1", "2", "3"):
            errors.append(
                f"Baris {i}: Attendance_Type '{att_type}' tidak valid untuk '{lid}' "
                "(harus 1, 2, atau 3)"
            )
            continue
        link_err = validate_attendance_link(link, att_type)
        if link_err:
            errors.append(f"Baris {i} ('{lid}'): {link_err}")
            continue
        if att_type == "3" and not password:
            errors.append(
                f"Baris {i}: Password kosong untuk '{lid}' dengan Attendance_Type=3"
            )
            continue

        valid_rows.append({
            "lecture_id": lid,
            "lecture_link": link,
            "attendance_type": att_type,
            "password": password,
        })

    if not valid_rows:
        err_detail = "\n".join(errors[:10])
        await _send_html(
            update,
            f"<b>Tidak ada baris valid dalam file metadata.</b>\n\nError:\n<code>{_escape(err_detail)}</code>",
        )
        return

    try:
        db.replace_metadata(telegram_id, valid_rows)
    except Exception as e:
        await _send_html(
            update, f"Gagal menyimpan metadata ke database: <code>{_escape(str(e))}</code>"
        )
        return

    type_labels = {"1": "Direct Link", "2": "Tombol Hadir", "3": "Password"}
    lines = [f"<b>Metadata berhasil disimpan!</b> ({len(valid_rows)} mata kuliah)\n"]
    for r in valid_rows:
        tl = type_labels.get(r["attendance_type"], "?")
        lines.append(f"  • {_escape(r['lecture_id'])} [{tl}]")

    if errors:
        lines.append(f"\n<b>{len(errors)} baris dilewati:</b>")
        for e in errors[:5]:
            lines.append(f"  • {_escape(e)}")
        if len(errors) > 5:
            lines.append(f"  ... dan {len(errors) - 5} lainnya.")

    await _send_html(update, "\n".join(lines))


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    user = db.get_user(telegram_id)

    if not user:
        await _send_html(
            update,
            "Anda belum terdaftar. Gunakan /login terlebih dahulu.",
        )
        return

    is_active = user["is_active"]
    status_label = "Aktif (absensi berjalan otomatis)" if is_active else "Pause"
    username = user["moodle_username"]
    updated_at = user["updated_at"] or "-"

    schedules = db.get_schedules(telegram_id)
    all_meta = db.get_all_metadata(telegram_id)
    meta_ids = {r["lecture_id"] for r in all_meta}

    lines = [
        "<b>Status Akun Anda</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"<b>Username Spada:</b> <code>{_escape(username)}</code>",
        f"<b>Status         :</b> {status_label}",
        f"<b>Terakhir Update:</b> {updated_at}",
        "",
    ]

    if schedules:
        lines.append(f"<b>Jadwal ({len(schedules)} mata kuliah):</b>")
        by_day: dict[str, list[str]] = {d: [] for d in _DAY_ORDER}
        missing_meta: list[str] = []

        for s in schedules:
            lid = s["lecture_id"]
            has_meta = lid in meta_ids
            meta_tag = "[Link OK]" if has_meta else "[Tanpa Link]"
            by_day[s["day"]].append(f"  {s['time']} {meta_tag} {_escape(lid)}")
            if not has_meta:
                missing_meta.append(lid)

        for day_abbr in _DAY_ORDER:
            if by_day[day_abbr]:
                lines.append(f"<b>{_DAY_LABEL[day_abbr]}:</b>")
                lines.extend(by_day[day_abbr])

        if missing_meta:
            lines.append("")
            lines.append("<b>Peringatan: Mata kuliah berikut belum memiliki link absensi (metadata):</b>")
            for lid in missing_meta[:10]:
                lines.append(f"  • {_escape(lid)}")
            lines.append("Upload file metadata.csv untuk melengkapinya!")
    else:
        lines.append("<i>Belum ada jadwal. Upload schedule.csv untuk memulai.</i>")

    if all_meta:
        lines.append("")
        lines.append(f"<b>Metadata tersimpan:</b> {len(all_meta)} mata kuliah")
    else:
        lines.append("")
        lines.append("<i>Belum ada metadata. Upload metadata.csv.</i>")

    lines.append("")
    lines.append("Gunakan /toggle untuk pause/resume absensi.")

    await _send_html(update, "\n".join(lines))


# ---------------------------------------------------------------------------
# /toggle
# ---------------------------------------------------------------------------

async def cmd_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    user = db.get_user(telegram_id)

    if not user:
        await _send_html(
            update,
            "Anda belum terdaftar. Gunakan /login terlebih dahulu.",
        )
        return

    new_status = db.toggle_user_active(telegram_id)
    invalidate_session_cache(user["moodle_username"])

    if new_status == 1:
        await _send_html(
            update,
            "<b>Absensi otomatis diaktifkan kembali!</b>\n\n"
            "Bot akan mulai memeriksa jadwal di siklus berikutnya (maks. 3 menit).",
        )
    else:
        await _send_html(
            update,
            "<b>Absensi otomatis dijeda (pause).</b>\n\n"
            "Bot tidak akan memproses jadwal Anda sampai Anda mengaktifkannya kembali.\n"
            "Gunakan /toggle lagi untuk melanjutkan.",
        )


# ---------------------------------------------------------------------------
# /absen_sekarang — Trigger manual
# ---------------------------------------------------------------------------

async def cmd_absen_sekarang(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Memicu absensi manual untuk user yang memanggil command ini.
    Memeriksa jadwal aktif saat ini dan langsung mencoba absen.
    """
    telegram_id = update.effective_user.id
    user = db.get_user(telegram_id)

    if not user:
        await _send_html(
            update,
            "Anda belum terdaftar. Gunakan /login terlebih dahulu.",
        )
        return

    now = datetime.now(TZ_WIB)
    current_day = now.strftime("%A")[:3]       # Mon, Tue, ...
    current_time_str = now.strftime("%H:%M")   # HH:MM

    schedules = db.get_schedules(telegram_id)
    if not schedules:
        await _send_html(update, "Belum ada jadwal. Upload schedule.csv terlebih dahulu.")
        return

    await update.message.reply_text("Memeriksa jadwal dan mencoba absen...")

    # Filter jadwal aktif: hari cocok & waktu dalam window 2.5 jam
    active_schedules = []
    for s in schedules:
        if s["day"] != current_day:
            continue
        try:
            start = datetime.strptime(s["time"], "%H:%M").replace(
                year=now.year, month=now.month, day=now.day, tzinfo=now.tzinfo
            )
            end = start + timedelta(hours=2, minutes=30)
            if start <= now < end:
                active_schedules.append(s)
        except ValueError:
            continue

    if not active_schedules:
        await _send_html(
            update,
            f"Tidak ada jadwal aktif saat ini ({_DAY_LABEL.get(current_day, current_day)}, {current_time_str} WIB).\n\n"
            "Gunakan /status untuk melihat semua jadwal Anda.",
        )
        return

    # Kumpulkan metadata untuk jadwal aktif
    metas: list[LectureMeta] = []
    no_meta: list[str] = []
    already_done: list[str] = []

    for s in active_schedules:
        lid = s["lecture_id"]
        if db.has_success_log_today(telegram_id, lid):
            already_done.append(lid)
            continue
        meta_row = db.get_metadata(telegram_id, lid)
        if not meta_row:
            no_meta.append(lid)
            continue
        metas.append(LectureMeta(
            lecture_id=lid,
            link=meta_row["lecture_link"],
            attendance_type=meta_row["attendance_type"],
            password=meta_row["password"] or "",
        ))

    # Notif jadwal yang sudah done
    for lid in already_done:
        await _send_html(
            update,
            f"<b>{_escape(lid)}</b> — sudah diabsen hari ini, dilewati.",
        )

    # Notif jadwal tanpa metadata
    for lid in no_meta:
        await _send_html(
            update,
            f"<b>{_escape(lid)}</b> — tidak ada metadata (link absensi). Upload metadata.csv!",
        )

    if not metas:
        await _send_html(update, "Tidak ada mata kuliah yang perlu diabsen saat ini.")
        return

    # Dekripsi password
    try:
        plain_password = decrypt_str(user["moodle_password_enc"])
    except Exception as e:
        await _send_html(
            update,
            f"Gagal mendekripsi password tersimpan: <code>{_escape(str(e))}</code>\n"
            "Silakan login ulang dengan /login.",
        )
        return

    # Jalankan absensi di thread terpisah agar tidak block event loop
    try:
        results = await asyncio.to_thread(
            run_attendance_for_user,
            user["moodle_username"],
            plain_password,
            metas,
            user["moodle_username"],
        )
    except Exception as e:
        await _send_html(
            update,
            f"Terjadi kesalahan saat menjalankan absensi: <code>{_escape(str(e))}</code>",
        )
        return

    # Kirim hasil & catat log
    for result in results:
        if result.skipped:
            await _send_html(
                update,
                f"<b>{_escape(result.lecture_id)}</b> — dosen belum membuka sesi absensi.",
            )
            continue
        if result.message:
            await _send_html(update, result.message)
        status = "success" if result.success else "failed"
        db.log_attendance(telegram_id, result.lecture_id, status)


# ---------------------------------------------------------------------------
# /hapus_akun
# ---------------------------------------------------------------------------

async def cmd_hapus_akun(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    user = db.get_user(telegram_id)

    if not user:
        await _send_html(update, "Tidak ada akun yang terdaftar untuk dihapus.")
        return

    invalidate_session_cache(user["moodle_username"])
    db.delete_user(telegram_id)
    await _send_html(
        update,
        "<b>Akun Anda telah dihapus dari bot.</b>\n\n"
        "Seluruh data (jadwal, metadata, dan log absensi) telah dihapus.\n"
        "Gunakan /login untuk mendaftar kembali.",
    )
