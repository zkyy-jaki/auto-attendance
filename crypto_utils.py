"""
crypto_utils.py — Enkripsi / dekripsi credential menggunakan Fernet.

Seluruh password Moodle disimpan terenkripsi di database SQLite.
Key enkripsi diambil dari env var MASTER_SECRET_KEY yang di-set di server.

PERINGATAN: Jangan pernah mengganti MASTER_SECRET_KEY setelah data
tersimpan di database — semua password yang sudah terenkripsi akan
tidak bisa didekripsi.
"""

from cryptography.fernet import Fernet, InvalidToken

from config import MASTER_SECRET_KEY

# Buat instance Fernet sekali saja saat modul di-import
# (validate_config() di config.py sudah memastikan key valid sebelum sini)
_fernet = Fernet(MASTER_SECRET_KEY.encode())


def encrypt_str(plain: str) -> str:
    """
    Mengenkripsi string plaintext menjadi token Fernet (string base64-url-safe).

    Args:
        plain: String yang akan dienkripsi (misal: password Moodle).

    Returns:
        String token terenkripsi yang aman disimpan di database.
    """
    return _fernet.encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_str(token: str) -> str:
    """
    Mendekripsi token Fernet kembali menjadi plaintext.

    Args:
        token: String token yang sebelumnya dihasilkan oleh encrypt_str().

    Returns:
        Plaintext string asli.

    Raises:
        InvalidToken: Jika token tidak valid atau key yang digunakan berbeda.
        ValueError: Jika token kosong atau bukan string yang valid.
    """
    if not token:
        raise ValueError("Token enkripsi tidak boleh kosong.")
    try:
        return _fernet.decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, Exception) as e:
        raise InvalidToken(
            f"Gagal mendekripsi token. Pastikan MASTER_SECRET_KEY tidak berubah. Detail: {e}"
        ) from e
