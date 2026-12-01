"""
moodle_client.py — Logika scraping & request HTTP ke Moodle SPADA UPNYK.

Semua logika HTTP dari kode lama dipertahankan 100%.
Perubahan utama:
  - Tidak lagi membaca CSV atau JSON — data datang dari parameter fungsi.
  - Tidak lagi menggunakan TelegramNotifier langsung; fungsi mengembalikan
    hasil (bool + pesan) agar bot_handlers/worker bisa mengirim notifikasi
    secara async via python-telegram-bot.
  - Semua waktu menggunakan ZoneInfo("Asia/Jakarta") (bukan timedelta manual).
"""

import copy
import html as std_html
import logging
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import requests
import urllib3
from bs4 import BeautifulSoup
from lxml import html
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import MOODLE_LOGIN_URL, TZ_WIB

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Timeout default untuk seluruh request HTTP (detik)
HTTP_TIMEOUT: int = 30


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class LectureMeta:
    """Representasi satu entri metadata mata kuliah dari tabel metadata."""
    lecture_id: str
    link: str
    attendance_type: str   # "1" = direct link, "2" = present button, "3" = password
    password: str = ""


@dataclass
class AttendanceResult:
    """Hasil satu percobaan absensi."""
    lecture_id: str
    success: bool
    message: str           # Pesan untuk dikirim ke Telegram user
    skipped: bool = False  # True jika tidak ada sesi aktif (dosen belum buka)
    login_failed: bool = False  # True jika kegagalan terjadi pada tahap login


class _SessionExpiredError(Exception):
    """Internal exception saat cookie sesi Moodle tidak lagi valid."""


# ---------------------------------------------------------------------------
# Thread-safe in-memory session cookie cache per Moodle username
# ---------------------------------------------------------------------------

_SESSION_CACHE: dict[str, requests.cookies.RequestsCookieJar] = {}
_CACHE_LOCK = threading.Lock()
_USER_LOCKS: dict[str, threading.Lock] = {}


def _get_user_lock(username: str) -> threading.Lock:
    """Mengembalikan Lock per username agar worker & /absen_sekarang tidak race."""
    with _CACHE_LOCK:
        lock = _USER_LOCKS.get(username)
        if lock is None:
            lock = threading.Lock()
            _USER_LOCKS[username] = lock
        return lock


def invalidate_session_cache(username: str) -> None:
    """Menghapus cookie sesi tersimpan untuk username tertentu."""
    if not username:
        return
    with _CACHE_LOCK:
        _SESSION_CACHE.pop(username, None)


def _get_cached_cookies(username: str) -> Optional[requests.cookies.RequestsCookieJar]:
    with _CACHE_LOCK:
        jar = _SESSION_CACHE.get(username)
        return copy.deepcopy(jar) if jar is not None else None


def _save_cached_cookies(
    username: str, jar: requests.cookies.RequestsCookieJar
) -> None:
    with _CACHE_LOCK:
        _SESSION_CACHE[username] = copy.deepcopy(jar)


# ---------------------------------------------------------------------------
# Notification message builders (HTML untuk Telegram parse_mode=HTML)
# ---------------------------------------------------------------------------

def _ts() -> str:
    """Timestamp saat ini dalam format WIB yang mudah dibaca."""
    return datetime.now(TZ_WIB).strftime("%d %b %Y, %H:%M:%S WIB")


def _esc(val: str) -> str:
    """Escape karakter HTML agar aman untuk Telegram parse_mode='HTML'."""
    return std_html.escape(str(val or ""), quote=True)


def msg_success(name: str, lecture_id: str, lecture_url: str, att_type: str) -> str:
    type_label = {"1": "Direct Link", "2": "Tombol Hadir", "3": "Password"}.get(
        att_type, "?"
    )
    safe_url = _esc(lecture_url)
    return (
        f"<b>Absensi Berhasil!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Mahasiswa :</b> {_esc(name)}\n"
        f"<b>Mata Kuliah:</b> {_esc(lecture_id)}\n"
        f"<b>Metode     :</b> {_esc(type_label)}\n"
        f"<b>Waktu      :</b> {_ts()}\n"
        f"<a href='{safe_url}'>Buka Halaman Absensi</a>"
    )


def msg_fail(name: str, lecture_id: str, reason: str) -> str:
    return (
        f"<b>Absensi Gagal!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Mahasiswa :</b> {_esc(name)}\n"
        f"<b>Mata Kuliah:</b> {_esc(lecture_id)}\n"
        f"<b>Alasan    :</b> {_esc(reason)}\n"
        f"<b>Waktu     :</b> {_ts()}\n"
        f"Bot akan mencoba lagi di siklus berikutnya."
    )


def msg_login_fail(name: str) -> str:
    return (
        f"<b>Login Moodle Gagal!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Mahasiswa :</b> {_esc(name)}\n"
        f"Username atau password salah, atau server Moodle sedang down.\n"
        f"<b>Waktu     :</b> {_ts()}\n"
        f"Perbarui kredensial via /login."
    )


def msg_worker_start(active_count: int) -> str:
    return (
        f"<b>Auto-Attendance Worker Aktif</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Polling setiap <b>3 menit</b>\n"
        f"User aktif: <b>{active_count}</b>\n"
        f"<b>Mulai pada:</b> {_ts()}"
    )


# ---------------------------------------------------------------------------
# MoodleClient
# ---------------------------------------------------------------------------

class MoodleClient:
    """
    Abstraksi semua interaksi HTTP dengan Moodle untuk satu user.

    Menerima credential langsung via parameter (tidak lagi dari env/CSV).
    Semua method bersifat blocking (sync) karena dipanggil via
    asyncio.to_thread() dari lapisan async di atasnya.
    """

    # Kata kunci yang diterima sebagai opsi "hadir"
    _PRESENT_KEYWORDS = frozenset({"present", "hadir", "attend", "p", "Hadir"})
    # Kata kunci yang DIBLOKIR
    _BLOCKED_KEYWORDS = frozenset({
        "late", "absent", "excused", "izin", "sakit", "alfa",
        "terlambat", "tidak hadir", "dispensasi",
    })

    def __init__(self, username: str, password: str, display_name: str = ""):
        """
        Args:
            username: Username / NIM Moodle (plaintext).
            password: Password Moodle (plaintext — sudah didekripsi sebelumnya).
            display_name: Nama tampilan untuk log (misal: username atau nama panggilan).
        """
        self.username = username
        self.password = password
        self.name = display_name or username

        self.session = requests.Session()
        self.session.verify = False
        # Retry ringan hanya untuk GET/HEAD pada error server sementara (502/503/504)
        retry_strategy = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        })
        self._logged_in = False

    def close(self) -> None:
        """Tutup koneksi HTTP session untuk mencegah kebocoran socket di VPS."""
        try:
            self.session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    @staticmethod
    def _is_logged_out_response(resp: requests.Response) -> bool:
        """
        Mendeteksi apakah respons Moodle menandakan sesi belum login / sudah expired
        (baik melalui redirect ke /login maupun halaman guest 200 OK).
        """
        final_url = (resp.url or "").lower()
        if "/login/index.php" in final_url or final_url.rstrip("/").endswith("/login"):
            return True

        body_lower = (resp.text or "")[:15000].lower()
        if 'name="logintoken"' in body_lower or "you are not logged in" in body_lower:
            return True
        if "guests cannot access" in body_lower:
            return True
        return False

    def login(self, force: bool = False) -> bool:
        """
        Login ke Moodle. Mengekstrak logintoken dari halaman login terlebih dulu.
        Mengembalikan True jika sukses, False jika gagal.
        """
        if self._logged_in and not force:
            return True

        if force:
            self.session.cookies.clear()
            self._logged_in = False

        logger.info(f"[{self.name}] Mencoba login ke Moodle: {MOODLE_LOGIN_URL}")
        try:
            # 1. Ambil halaman login untuk mendapatkan CSRF token
            resp = self.session.get(MOODLE_LOGIN_URL, timeout=HTTP_TIMEOUT, verify=False)
            resp.raise_for_status()

            tree = html.fromstring(resp.text)
            tokens = tree.xpath("//input[@name='logintoken']/@value")
            logintoken = tokens[0] if tokens else ""
            if not logintoken:
                logger.warning(f"[{self.name}] logintoken tidak ditemukan. Login mungkin gagal.")

            # 2. POST form login
            payload = {
                "username": self.username,
                "password": self.password,
                "logintoken": logintoken,
                "anchor": "",
            }
            result = self.session.post(
                MOODLE_LOGIN_URL,
                data=payload,
                headers={"Referer": MOODLE_LOGIN_URL},
                timeout=HTTP_TIMEOUT,
                verify=False,
            )
            result.raise_for_status()

            # 3. Validasi — jika masih di halaman login, berarti gagal
            if "login" in result.url or result.url.rstrip("/") == MOODLE_LOGIN_URL.rstrip("/"):
                logger.error(f"[{self.name}] Login gagal — tetap di halaman login.")
                invalidate_session_cache(self.username)
                return False

            logger.info(f"[{self.name}] Login berhasil.")
            self._logged_in = True
            _save_cached_cookies(self.username, self.session.cookies)
            return True

        except requests.exceptions.Timeout:
            logger.error(f"[{self.name}] Timeout saat login.")
        except requests.exceptions.RequestException as e:
            logger.error(f"[{self.name}] Koneksi error saat login: {e}")

        return False

    # ------------------------------------------------------------------
    # Attendance helpers (logika dipertahankan 100% dari kode lama)
    # ------------------------------------------------------------------

    def _find_open_attendance_url(self, lecture_url: str) -> Optional[str]:
        """
        Memindai halaman attendance Moodle dan mencari link sesi yang masih
        bisa diisi (biasanya berupa link 'Submit attendance').
        """
        try:
            resp = self.session.get(
                lecture_url, headers={"Referer": lecture_url}, timeout=HTTP_TIMEOUT, verify=False
            )
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            logger.error(f"[{self.name}] Gagal mengakses halaman attendance: {e}")
            return None

        if self._is_logged_out_response(resp):
            raise _SessionExpiredError("Sesi Moodle expired saat membuka halaman attendance")

        soup = BeautifulSoup(resp.content, "lxml")

        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if ("sessid" in href or "action=add" in href) and "attendance" in href:
                return urllib.parse.urljoin(resp.url or lecture_url, href)

        return None

    def _extract_present_status_value(self, soup: BeautifulSoup) -> Optional[str]:
        """
        Mencari value radio button 'Hadir/Present' secara ketat:
          - HARUS mengandung kata kunci positif (_PRESENT_KEYWORDS)
          - TIDAK BOLEH mengandung kata kunci negatif (_BLOCKED_KEYWORDS)

        Mengembalikan value string jika ditemukan, None jika tidak ada opsi aman.
        """
        candidates: list[tuple] = []

        # Strategi 1: cari via tag <label for="..."> yang menunjuk ke <input type="radio">
        for label in soup.find_all("label"):
            for_id = label.get("for")
            if not for_id:
                continue
            radio = soup.find("input", {"id": for_id, "type": "radio"})
            if radio and radio.get("value"):
                label_text = label.get_text(separator=" ", strip=True).lower()
                candidates.append((radio["value"], label_text))

        # Strategi 2: SPADA UPNYK — radio button diikuti <span class="statusdesc">
        if not candidates:
            for radio in soup.find_all("input", {"type": "radio", "name": "status"}):
                if not radio.get("value"):
                    continue
                sibling = radio.find_next_sibling("span")
                if sibling:
                    label_text = sibling.get_text(strip=True).lower()
                else:
                    parent = radio.find_parent()
                    label_text = (
                        parent.get_text(separator=" ", strip=True).lower()
                        if parent
                        else ""
                    )
                candidates.append((radio["value"], label_text))

        # Strategi 3: fallback — ambil teks dari parent/td
        if not candidates:
            for radio in soup.find_all("input", {"type": "radio", "name": "status"}):
                if not radio.get("value"):
                    continue
                parent = radio.find_parent(["td", "div", "li", "span", "label"])
                parent_text = (
                    parent.get_text(separator=" ", strip=True).lower()
                    if parent
                    else ""
                )
                candidates.append((radio["value"], parent_text))

        # Evaluasi setiap kandidat
        for value, label_text in candidates:
            is_blocked = any(kw in label_text for kw in self._BLOCKED_KEYWORDS)
            if is_blocked:
                logger.debug(f"[{self.name}] Radio diblokir: '{label_text}'")
                continue
            is_present = any(kw in label_text for kw in self._PRESENT_KEYWORDS)
            if is_present:
                logger.info(
                    f"[{self.name}] Opsi 'Hadir' ditemukan: label='{label_text}', value='{value}'"
                )
                return value

        logger.warning(f"[{self.name}] Tidak ada radio button 'Present/Hadir' yang valid ditemukan.")
        return None

    # ------------------------------------------------------------------
    # Main attendance orchestrator
    # ------------------------------------------------------------------

    def mark_attendance(self, meta: LectureMeta) -> AttendanceResult:
        """
        Orkestrasi utama proses absensi untuk satu mata kuliah.

        Args:
            meta: LectureMeta berisi link, tipe absensi, dan password (jika ada).

        Returns:
            AttendanceResult dengan flag success/skipped dan pesan notifikasi.
        """
        lecture_id = meta.lecture_id
        logger.info(f"[{self.name}] Memproses absensi: {lecture_id} (Tipe {meta.attendance_type})")

        # ── Tipe 1: Direct Link ──────────────────────────────────────────
        if meta.attendance_type == "1":
            try:
                resp = self.session.get(
                    meta.link,
                    headers={"Referer": meta.link},
                    allow_redirects=True,
                    timeout=HTTP_TIMEOUT,
                    verify=False,
                )
                resp.raise_for_status()
                if self._is_logged_out_response(resp):
                    raise _SessionExpiredError("Sesi Moodle expired saat direct link absen")
                logger.info(f"[{self.name}] Absen direct link berhasil: {lecture_id}")
                return AttendanceResult(
                    lecture_id=lecture_id,
                    success=True,
                    message=msg_success(self.name, lecture_id, meta.link, meta.attendance_type),
                )
            except _SessionExpiredError:
                raise
            except requests.exceptions.RequestException as e:
                reason = f"Koneksi error: {e}"
                logger.error(f"[{self.name}] Gagal direct link absen [{lecture_id}]: {e}")
                return AttendanceResult(
                    lecture_id=lecture_id,
                    success=False,
                    message=msg_fail(self.name, lecture_id, reason),
                )

        # ── Tipe 2 & 3: Form (Present Button / Password) ────────────────
        open_url = self._find_open_attendance_url(meta.link)
        if not open_url:
            logger.info(f"[{self.name}] Belum ada sesi absensi aktif untuk '{lecture_id}'.")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                skipped=True,
                message="",  # Tidak perlu notifikasi — kondisi normal
            )

        try:
            att_page = self.session.get(
                open_url,
                headers={"Referer": meta.link},
                allow_redirects=True,
                timeout=HTTP_TIMEOUT,
                verify=False,
            )
            att_page.raise_for_status()
            if self._is_logged_out_response(att_page):
                raise _SessionExpiredError("Sesi Moodle expired saat membuka form absen")
        except _SessionExpiredError:
            raise
        except requests.exceptions.RequestException as e:
            reason = f"Gagal membuka halaman form: {e}"
            logger.error(f"[{self.name}] {reason}")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                message=msg_fail(self.name, lecture_id, reason),
            )

        soup = BeautifulSoup(att_page.content, "lxml")

        # 1. Cari opsi 'Present' dengan validasi ketat
        status = self._extract_present_status_value(soup)
        if not status:
            reason = (
                "Opsi 'Hadir/Present' tidak tersedia di form. "
                "Semua opsi mengandung kata negatif atau form kosong."
            )
            logger.error(f"[{self.name}] {reason} [{lecture_id}]")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                message=msg_fail(self.name, lecture_id, reason),
            )

        # 2. Kumpulkan semua hidden input dari form secara dinamis
        form = (
            soup.find("form", id="attendancestudentform")
            or soup.find("form", action=lambda a: a and "attendance" in a)
            or soup.find("form")
        )

        if not form:
            reason = "Elemen <form> absensi tidak ditemukan di halaman."
            logger.error(f"[{self.name}] {reason} [{lecture_id}]")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                message=msg_fail(self.name, lecture_id, reason),
            )

        form_action = form.get("action", att_page.url)
        if form_action and not form_action.startswith("http"):
            from urllib.parse import urljoin
            form_action = urljoin(att_page.url, form_action)

        payload: dict = {}
        for hidden in form.find_all("input", {"type": "hidden"}):
            name = hidden.get("name")
            val = hidden.get("value", "")
            if name:
                payload[name] = val

        payload["status"] = status

        if meta.attendance_type == "3" and meta.password:
            payload["studentpassword"] = meta.password

        submit_btn = form.find("input", {"type": "submit"}) or form.find(
            "button", {"type": "submit"}
        )
        if submit_btn:
            btn_name = submit_btn.get("name")
            btn_value = submit_btn.get("value", "Save changes")
            if btn_name:
                payload[btn_name] = btn_value
        else:
            payload["submitbutton"] = "Save changes"

        logger.debug(f"[{self.name}] Payload keys: {list(payload.keys())}")

        # 3. POST form
        try:
            result = self.session.post(
                form_action,
                data=payload,
                headers={"Referer": att_page.url},
                allow_redirects=True,
                timeout=HTTP_TIMEOUT,
                verify=False,
            )
            result.raise_for_status()
            if self._is_logged_out_response(result):
                raise _SessionExpiredError("Sesi Moodle expired saat submit form absen")
        except _SessionExpiredError:
            raise
        except requests.exceptions.RequestException as e:
            reason = f"Koneksi error saat submit form: {e}"
            logger.error(f"[{self.name}] Gagal POST absensi [{lecture_id}]: {e}")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                message=msg_fail(self.name, lecture_id, reason),
            )

        # 4. Validasi respons POST
        result_soup = BeautifulSoup(result.content, "lxml")
        page_text = result_soup.get_text(separator=" ", strip=True).lower()

        SUCCESS_SIGNALS = (
            "self-recorded", "self recorded",
            "your attendance", "attendance saved",
            "successfully", "berhasil",
            "hadir",
        )
        form_still_active = bool(
            result_soup.find("input", {"type": "radio", "name": "status"})
        )
        has_success_text = any(sig in page_text for sig in SUCCESS_SIGNALS)

        if has_success_text or not form_still_active:
            logger.info(f"[{self.name}] Absen berhasil: {lecture_id}")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=True,
                message=msg_success(self.name, lecture_id, meta.link, meta.attendance_type),
            )
        else:
            reason = (
                "Form mungkin sudah tersubmit tetapi halaman respons tidak mengandung "
                "konfirmasi kehadiran. Mohon cek manual di SPADA."
            )
            logger.warning(f"[{self.name}] Absen tidak terkonfirmasi: {lecture_id}")
            return AttendanceResult(
                lecture_id=lecture_id,
                success=False,
                message=msg_fail(self.name, lecture_id, reason),
            )


# ---------------------------------------------------------------------------
# Standalone login test (dipanggil dari bot_handlers via asyncio.to_thread)
# ---------------------------------------------------------------------------

def test_login(username: str, password: str) -> tuple[bool, str]:
    """
    Mencoba login ke Moodle dan mengembalikan (sukses, pesan_error).
    Dipakai oleh ConversationHandler /login untuk memvalidasi kredensial
    sebelum menyimpannya ke database.

    Returns:
        (True, "") jika berhasil.
        (False, "pesan error") jika gagal.
    """
    client = MoodleClient(username=username, password=password, display_name=username)
    try:
        ok = client.login()
        if ok:
            return True, ""
        return False, (
            "Login gagal. Pastikan username/NIM dan password Spada Anda benar, "
            "dan server Spada sedang online."
        )
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Per-user attendance runner (dipanggil dari worker via asyncio.to_thread)
# ---------------------------------------------------------------------------

def _build_login_fail_results(
    metas: list[LectureMeta], display_name: str
) -> list[AttendanceResult]:
    return [
        AttendanceResult(
            lecture_id=meta.lecture_id,
            success=False,
            login_failed=True,
            message=msg_login_fail(display_name),
        )
        for meta in metas
    ]


def run_attendance_for_user(
    username: str,
    password: str,
    metas: list[LectureMeta],
    display_name: str = "",
) -> list[AttendanceResult]:
    """
    Memproses absensi untuk semua mata kuliah yang diberikan dengan reuse
    cookie sesi Moodle (jika masih valid) serta auto re-login 1x bila expired.
    Dilindungi per-user lock agar worker dan /absen_sekarang tidak race.
    """
    results: list[AttendanceResult] = []

    if not metas:
        return results

    label = display_name or username
    user_lock = _get_user_lock(username)

    with user_lock:
        client = MoodleClient(
            username=username, password=password, display_name=display_name
        )
        try:
            cached_cookies = _get_cached_cookies(username)
            if cached_cookies is not None:
                client.session.cookies.update(cached_cookies)
                client._logged_in = True
                logger.debug(f"[{label}] Menggunakan cache cookie sesi Moodle.")
            elif not client.login():
                return _build_login_fail_results(metas, label)

            relogged = False
            for idx, meta in enumerate(metas):
                try:
                    result = client.mark_attendance(meta)
                    results.append(result)
                except _SessionExpiredError as exc:
                    logger.info(f"[{label}] {exc} — mencoba re-login 1x.")
                    invalidate_session_cache(username)
                    if relogged or not client.login(force=True):
                        # Login ulang gagal: tandai sisa matkul sebagai login_failed
                        results.extend(_build_login_fail_results(metas[idx:], label))
                        break
                    relogged = True
                    try:
                        result = client.mark_attendance(meta)
                    except _SessionExpiredError:
                        result = AttendanceResult(
                            lecture_id=meta.lecture_id,
                            success=False,
                            login_failed=True,
                            message=msg_login_fail(label),
                        )
                    results.append(result)

            return results
        finally:
            client.close()
