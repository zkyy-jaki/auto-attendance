# Moodle Auto-Attendance Bot — Multi-User Edition

![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
![Ubuntu](https://img.shields.io/badge/VPS-Ubuntu%2024.04%20LTS-E95420.svg)
![SQLite](https://img.shields.io/badge/Database-SQLite%20WAL-003B57.svg)
![Telegram](https://img.shields.io/badge/Telegram%20Bot-Asyncio%20v21-2CA5E0.svg)

Bot Telegram berbasis Python (`python-telegram-bot v21` + `SQLite WAL` + `Fernet Encryption`) untuk melakukan presensi otomatis di platform Moodle (**SPADA UPNYK**). Dirancang untuk berjalan **24/7 di VPS Ubuntu** dan mendukung **banyak pengguna (Multi-User)** secara mandiri langsung dari ruang chat Telegram.

---

## Fitur Utama

* **100% Self-Service via Telegram Bot:** Setiap mahasiswa cukup chat ke bot untuk `/login`, mendownload `/template` CSV, dan mengupload file `schedule.csv` serta `metadata.csv` langsung di chat Telegram.
* **CSV Dinamis (In-Memory) & Auto-Database:** Tidak perlu mengedit file kode atau membuat database manual di server. File database `moodle_bot.db` otomatis dibuat saat bot menyala, dan semua file CSV diproses langsung di memori (`BytesIO`).
* **Keamanan Kredensial (Fernet AES-128-CBC + HMAC):** Pesan chat yang berisi password otomatis dihapus oleh bot, dan password disimpan terenkripsi menggunakan `MASTER_SECRET_KEY`.
* **Isolasi, Concurrency & NIM Prioritas:** Background worker berjalan setiap **3 menit** pada jam operasional (**05:00 – 19:00 WIB**) dengan eksekusi paralel terkontrol (`asyncio.Semaphore(3)`), isolasi error antar-user, serta dukungan urutan antrean NIM prioritas (`PRIORITY_NIMS` di `config.py`). Di luar jam operasional worker tetap idle, namun chat Telegram & upload CSV tetap aktif 24/7.
* **Session Cookie Caching, Jitter & HTTP Retry:** Menyimpan cache cookie sesi Moodle di memori per user (dengan auto re-login 1x jika sesi expired) agar tidak login berulang setiap 3 menit, dilengkapi jitter acak untuk user non-prioritas serta retry ringan pada request `GET`/`HEAD`.
* **Proteksi Account Lockout & Cooldown Notifikasi:** Jika login gagal **2x berturut-turut**, bot otomatis menjeda akun (`is_active = 0`) dan mengirim notifikasi Telegram agar user `/login` ulang (mencegah *lockout* akun SPADA). Error non-login diberi cooldown notifikasi 30 menit agar tidak spam.
* **Smart Validation:** Mendukung 3 metode presensi Moodle (`1` = Direct Link, `2` = Tombol Hadir/Present, `3` = Password) serta deteksi otomatis sesi yang dibuka dosen.

---

## Struktur Proyek

```text
├── main.py                 # Entry point aplikasi & Background Worker (JobQueue 3 menit)
├── bot_handlers.py         # Handler interaktif Telegram (/login, /template, upload CSV, /status, dll.)
├── moodle_client.py        # Engine HTTP scraping & submit form presensi Moodle
├── database.py             # Operasi SQLite (WAL mode, UPSERT log, auto-cleanup)
├── crypto_utils.py         # Enkripsi & dekripsi password Moodle dengan Fernet
├── config.py               # Konfigurasi & validasi environment variables
├── requirements.txt        # Daftar library Python
├── .env.example            # Template konfigurasi environment variables
└── deploy/
    ├── setup_ubuntu.sh     # Script auto-installer untuk VPS Ubuntu Server 24.04 LTS
    └── moodle-bot.service  # Konfigurasi systemd service agar bot jalan 24/7 di background
```

---

## Panduan Deploy di VPS (Ubuntu Server 24.04 LTS)

Panduan ini dibuat agar siapa saja bisa langsung men-deploy bot ini di VPS Ubuntu 24.04 LTS hanya dalam beberapa menit.

### Persiapan Awal: Buat Bot Token di Telegram
1. Buka Telegram dan cari **[@BotFather](https://t.me/BotFather)**.
2. Ketik `/newbot`, ikuti instruksi untuk memberi nama dan username bot.
3. Simpan **HTTP API Token** yang diberikan (contoh: `1234567890:AAF...`).

---

### Cara 1: Deploy Otomatis (Direkomendasikan — 1 Perintah)

1. **Login ke VPS Ubuntu 24.04 LTS via SSH**, lalu clone repository ini:
   ```bash
   git clone <URL_REPOSITORY_GITHUB_ANDA> moodle-bot
   cd moodle-bot
   ```

2. **Jalankan script auto-installer**:
   ```bash
   chmod +x deploy/setup_ubuntu.sh
   ./deploy/setup_ubuntu.sh
   ```
   > **Apa yang dilakukan script ini secara otomatis?**
   > - Menginstal `python3-venv` & `python3-pip` di Ubuntu 24.04.
   > - Mengatur timezone VPS ke `Asia/Jakarta` (WIB).
   > - Membuat virtual environment `.venv` dan menginstal semua library di `requirements.txt`.
   > - Membuat file `.env` dan **otomatis men-generate `MASTER_SECRET_KEY` Fernet**.
   > - Meminta Anda memasukkan `TELEGRAM_BOT_TOKEN`.
   > - Mendaftarkan service `systemd` bernama `moodle-bot.service`.

3. **Nyalakan bot di background**:
   ```bash
   sudo systemctl start moodle-bot
   sudo systemctl status moodle-bot
   ```

---

### Cara 2: Deploy Manual (Step-by-Step)

Jika ingin menginstal langkah demi langkah secara manual di Ubuntu Server 24.04 LTS:

1. **Update paket & instal Python venv**:
   ```bash
   sudo apt update && sudo apt install -y python3 python3-venv python3-pip tzdata
   sudo timedatectl set-timezone Asia/Jakarta
   ```

2. **Clone repo & buat Virtual Environment**:
   ```bash
   git clone <URL_REPOSITORY_GITHUB_ANDA> moodle-bot
   cd moodle-bot
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

3. **Buat file `.env` & Generate `MASTER_SECRET_KEY`**:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
   Generate key enkripsi Fernet dengan perintah berikut:
   ```bash
   .venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Salin hasilnya, lalu buka `.env`:
   ```bash
   nano .env
   ```
   Isi `TELEGRAM_BOT_TOKEN` dan `MASTER_SECRET_KEY` dengan nilai Anda, lalu simpan (`Ctrl+O`, `Enter`, `Ctrl+X`).

4. **Tes jalankan bot secara langsung**:
   ```bash
   .venv/bin/python main.py
   ```
   *(Jika sudah muncul `Bot berjalan...`, tekan `Ctrl+C` lalu lanjutkan ke langkah 5 agar berjalan permanen di background).*

5. **Aktifkan `systemd` Service (Jalan 24/7 & Auto-Start saat VPS Reboot)**:
   ```bash
   sed -e "s|__USER__|$(whoami)|g" -e "s|__WORKDIR__|$(pwd)|g" deploy/moodle-bot.service | sudo tee /etc/systemd/system/moodle-bot.service > /dev/null
   sudo systemctl daemon-reload
   sudo systemctl enable --now moodle-bot
   ```

---

## Perintah Monitoring & Maintenance di VPS

| Kebutuhan | Perintah Terminal |
| :--- | :--- |
| **Cek apakah bot sedang jalan** | `sudo systemctl status moodle-bot` |
| **Lihat log aktivitas bot secara real-time** | `sudo journalctl -u moodle-bot -f` |
| **Restart bot (misal habis update kode / `.env`)** | `sudo systemctl restart moodle-bot` |
| **Hentikan bot sementara** | `sudo systemctl stop moodle-bot` |
| **Update kode terbaru dari GitHub** | `git pull && sudo systemctl restart moodle-bot` |

> **PENTING:**
> - File database SQLite (`moodle_bot.db`) otomatis terbuat di folder proyek saat bot pertama kali dijalankan.
> - **JANGAN PERNAH** mengubah nilai `MASTER_SECRET_KEY` di `.env` setelah user sudah melakukan `/login`, karena password yang sudah tersimpan di `moodle_bot.db` memerlukan key yang sama untuk didekripsi.
> - Pembatasan jam `05:00 – 19:00 WIB` hanya membuat worker absensi idle (tanpa query DB/akses SPADA) sementara handler Telegram tetap aktif 24/7. Jika VPS Anda menggunakan sistem *token waktu / uptime billing*, atur jadwal *Auto-Stop / Auto-Start* di dashboard provider VPS (misal mati `19:05`, nyala `04:55`) — `moodle-bot.service` akan otomatis berjalan kembali saat VPS menyala.

---

## Cara Penggunaan di Telegram (Untuk Mahasiswa / User)

Setelah bot aktif di VPS, siapa pun yang ingin menggunakan bot cukup membuka ruang chat bot di Telegram:

1. **Ketik `/start` atau `/help`** — Melihat panduan perintah bot.
2. **Ketik `/login`** — Masukkan Username/NIM dan Password SPADA Anda. Bot akan menguji login ke SPADA dan langsung menghapus pesan password Anda dari chat demi keamanan.
3. **Ketik `/template`** — Bot akan mengirimkan 2 file contoh siap edit:
   * `contoh_schedule.csv` (Jadwal hari & jam kuliah)
   * `contoh_metadata.csv` (Link halaman presensi `/mod/attendance/view.php?id=...` dan tipe absensi)
4. **Kirim File CSV ke Chat Bot** — Edit kedua file CSV tersebut sesuai jadwal kuliah Anda, lalu kirim/upload kembali file `.csv` tersebut ke ruang chat bot. Bot akan otomatis mendeteksi jenis CSV dan menyimpannya ke database.
5. **Ketik `/status`** — Memastikan semua jadwal sudah berstatus `[Link OK]`.
6. **Perintah Tambahan:**
   * `/absen_sekarang` — Memicu pengecekan dan absensi manual saat itu juga.
   * `/toggle` — Menjeda (*pause*) atau melanjutkan (*resume*) absensi otomatis.
   * `/hapus_akun` — Menghapus seluruh data akun, jadwal, dan metadata Anda dari database bot.
