#!/usr/bin/env bash
# =============================================================================
# setup_ubuntu.sh — Auto-Installer untuk Ubuntu Server 24.04 LTS
# =============================================================================
# Cara pakai setelah git clone:
#   chmod +x deploy/setup_ubuntu.sh
#   ./deploy/setup_ubuntu.sh
# =============================================================================

set -e

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CURRENT_USER="$(whoami)"
SERVICE_NAME="moodle-bot"

echo "============================================================"
echo "  Setup Moodle Auto-Attendance Bot (Ubuntu Server 24.04 LTS)"
echo "  Direktori : $PROJECT_DIR"
echo "  User      : $CURRENT_USER"
echo "============================================================"

# 1. Install paket sistem yang dibutuhkan (Python 3.12, venv, pip, tzdata)
echo ""
echo "[1/5] Memeriksa paket sistem Ubuntu..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip tzdata

# Pastikan timezone VPS diatur ke Asia/Jakarta (WIB)
sudo timedatectl set-timezone Asia/Jakarta || true

# 2. Buat Python Virtual Environment (.venv)
echo ""
echo "[2/5] Membuat Python virtual environment (.venv)..."
cd "$PROJECT_DIR"
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi

# 3. Install dependencies dari requirements.txt
echo ""
echo "[3/5] Menginstal dependencies Python..."
"$PROJECT_DIR/.venv/bin/pip" install --upgrade pip
"$PROJECT_DIR/.venv/bin/pip" install -r "$PROJECT_DIR/requirements.txt"

# 4. Siapkan file .env jika belum ada
echo ""
echo "[4/5] Menyiapkan konfigurasi .env..."
if [ ! -f "$PROJECT_DIR/.env" ]; then
    cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
    chmod 600 "$PROJECT_DIR/.env"

    # Otomatis generate MASTER_SECRET_KEY Fernet yang valid
    GENERATED_KEY=$("$PROJECT_DIR/.venv/bin/python" -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
    sed -i "s|MASTER_SECRET_KEY=.*|MASTER_SECRET_KEY=${GENERATED_KEY}|g" "$PROJECT_DIR/.env"

    echo "  -> File .env berhasil dibuat!"
    echo "  -> MASTER_SECRET_KEY telah di-generate secara otomatis."
    echo ""
    read -r -p "Masukkan TELEGRAM_BOT_TOKEN dari @BotFather (atau tekan Enter untuk edit manual nanti): " INPUT_TOKEN
    if [ -n "$INPUT_TOKEN" ]; then
        sed -i "s|TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=${INPUT_TOKEN}|g" "$PROJECT_DIR/.env"
        echo "  -> TELEGRAM_BOT_TOKEN berhasil disimpan ke .env!"
    else
        echo "  [!] Jangan lupa mengisi TELEGRAM_BOT_TOKEN di file .env sebelum menjalankan service."
    fi
else
    echo "  -> File .env sudah ada, melewati pembuatan .env baru."
    chmod 600 "$PROJECT_DIR/.env"
fi

# 5. Pasang systemd service agar bot jalan otomatis 24/7 di background
echo ""
echo "[5/5] Mendaftarkan systemd service ($SERVICE_NAME.service)..."
TMP_SERVICE="/tmp/${SERVICE_NAME}.service"
sed -e "s|__USER__|${CURRENT_USER}|g" \
    -e "s|__WORKDIR__|${PROJECT_DIR}|g" \
    "$PROJECT_DIR/deploy/moodle-bot.service" > "$TMP_SERVICE"

sudo mv "$TMP_SERVICE" "/etc/systemd/system/${SERVICE_NAME}.service"
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}.service"

echo ""
echo "============================================================"
echo "  INSTALASI SELESAI!"
echo "============================================================"
echo "Perintah penting untuk mengelola bot di VPS:"
echo "  - Jalankan bot   : sudo systemctl start $SERVICE_NAME"
echo "  - Cek status bot : sudo systemctl status $SERVICE_NAME"
echo "  - Lihat log live : sudo journalctl -u $SERVICE_NAME -f"
echo "  - Restart bot    : sudo systemctl restart $SERVICE_NAME"
echo "  - Edit token/env : nano $PROJECT_DIR/.env"
echo "============================================================"
