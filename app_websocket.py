"""
app_websocket.py — BPOM Lubuklinggau Chatbot (FIXED VERSION)
Perbaikan:
  1. TELEGRAM_BOT_TOKEN bisa diisi langsung di sini (tidak harus env var)
  2. Bug null bot_response pada broadcast dashboard diperbaiki
  3. Tambahan: log error lebih jelas untuk debugging webhook
"""

# ── Gevent monkey patch HARUS di baris pertama sebelum import lain ────────────
try:
    from gevent import monkey
    monkey.patch_all()
    ASYNC_MODE = "gevent"
    print("[SocketIO] Menggunakan gevent (real-time optimal)")
except ImportError:
    ASYNC_MODE = "threading"
    print("[SocketIO] gevent tidak ada, fallback ke threading")
# ─────────────────────────────────────────────────────────────────────────────

from flask import Flask, render_template, request, jsonify, session
from flask_socketio import SocketIO, emit, join_room, leave_room
from datetime import datetime
import uuid
import os
import hmac
import hashlib
import json
import threading

# ── Import semua logika chatbot dari app.py asli ──────────────────────────────
import importlib.util, sys

_spec = importlib.util.spec_from_file_location("original_app", "app.py")
_orig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_orig)

BPOM_DATA        = _orig.BPOM_DATA
QUICK_MENUS      = _orig.QUICK_MENUS
get_bot_response = _orig.get_bot_response
# ─────────────────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = "bpom_lubuklinggau_secret_2024"

# ── Konfigurasi SocketIO ──────────────────────────────────────────────────────
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode=ASYNC_MODE,
    logger=False,
    engineio_logger=False,
    ping_timeout=20,
    ping_interval=10,
)

# ══════════════════════════════════════════════════════════════════════════════
#  🔧 KONFIGURASI TELEGRAM — ISI DI SINI
#  Tidak perlu set environment variable lagi!
# ══════════════════════════════════════════════════════════════════════════════
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8741328752:AAFYtbxln9Hntg54wyFcFX50sOJK223NBAo")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "bpom_secret_2024")
TELEGRAM_API_BASE       = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

# Validasi token saat startup
if TELEGRAM_BOT_TOKEN == "ISI_TOKEN_BOT_ANDA_DI_SINI" or not TELEGRAM_BOT_TOKEN:
    print("=" * 60)
    print("  ⚠️  TELEGRAM_BOT_TOKEN belum diisi!")
    print("  Edit baris TELEGRAM_BOT_TOKEN di app_websocket.py")
    print("  atau jalankan dengan:")
    print("  set TELEGRAM_BOT_TOKEN=token_anda   (Windows)")
    print("  export TELEGRAM_BOT_TOKEN=token_anda (Linux/Mac)")
    print("=" * 60)
else:
    print(f"[Telegram] Token terdeteksi: ...{TELEGRAM_BOT_TOKEN[-8:]}")
# ═════════════════════════════════════════════════════════════════════════════

# ── Penyimpanan in-memory ─────────────────────────────────────────────────────
active_sessions: dict      = {}
telegram_session_map: dict = {}
telegram_inbox: list       = []


# ══════════════════════════════════════════════════════════════════════════════
#  HELPER FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════

def get_or_create_session(session_id: str, source: str = "web", tg_chat_id=None) -> dict:
    if session_id not in active_sessions:
        active_sessions[session_id] = {
            "id":          session_id,
            "source":      source,
            "menu":        "main",
            "messages":    [],
            "tg_chat_id":  tg_chat_id,
            "created_at":  datetime.now().isoformat(),
            "last_active": datetime.now().isoformat(),
        }
    if tg_chat_id is not None:
        active_sessions[session_id]["tg_chat_id"] = tg_chat_id
    active_sessions[session_id]["last_active"] = datetime.now().isoformat()
    return active_sessions[session_id]


def save_message(session_id: str, role: str, text: str, source: str = "web"):
    sess = get_or_create_session(session_id, source)
    msg = {
        "id":        str(uuid.uuid4()),
        "role":      role,
        "text":      text,
        "timestamp": datetime.now().strftime("%H:%M"),
        "source":    source,
    }
    sess["messages"].append(msg)
    return msg


# ── Menu inline keyboard Telegram ─────────────────────────────────────────────
TELEGRAM_MENUS = {
    "main": [
        [{"text": "📋 Registrasi Produk",  "callback_data": "registrasi"}],
        [{"text": "🔍 Cek Produk BPOM",    "callback_data": "cek_produk"}],
        [{"text": "📢 Pengaduan",           "callback_data": "pengaduan"}],
        [{"text": "💡 Tips Keamanan",       "callback_data": "tips"}],
        [{"text": "📞 Kontak BPOM",         "callback_data": "kontak"}],
        [{"text": "📜 Regulasi",            "callback_data": "regulasi"}],
    ],
    "registrasi": [
        [{"text": "Prosedur Registrasi",   "callback_data": "prosedur_registrasi"}],
        [{"text": "Syarat Registrasi",     "callback_data": "syarat_registrasi"}],
        [{"text": "Biaya Registrasi",      "callback_data": "biaya_registrasi"}],
        [{"text": "🏠 Kembali ke Menu",    "callback_data": "main"}],
    ],
    "cek_produk": [
        [{"text": "Cara Cek via Aplikasi", "callback_data": "cara_cek"}],
        [{"text": "Arti Kode Registrasi",  "callback_data": "kode_registrasi"}],
        [{"text": "Produk Berbahaya",      "callback_data": "produk_berbahaya"}],
        [{"text": "🏠 Kembali ke Menu",    "callback_data": "main"}],
    ],
    "pengaduan": [
        [{"text": "Cara Melapor",          "callback_data": "cara_melapor"}],
        [{"text": "Kontak Pengaduan",      "callback_data": "kontak_pengaduan"}],
        [{"text": "🏠 Kembali ke Menu",    "callback_data": "main"}],
    ],
}


def send_telegram_message(chat_id, text: str, reply_markup=None):
    """Kirim pesan ke pengguna Telegram."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "ISI_TOKEN_BOT_ANDA_DI_SINI":
        print("[Telegram] ❌ BOT_TOKEN belum diset!")
        return False

    import urllib.request, urllib.error
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if reply_markup:
        payload["reply_markup"] = reply_markup

    data = json.dumps(payload).encode()
    req  = urllib.request.Request(
        f"{TELEGRAM_API_BASE}/sendMessage",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            result = json.loads(resp.read())
            if not result.get("ok"):
                print(f"[Telegram] ❌ API error: {result}")
                return False
        return True
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        print(f"[Telegram] ❌ HTTP {e.code}: {body}")
        return False
    except Exception as e:
        print(f"[Telegram] ❌ Gagal kirim pesan: {e}")
        return False


def send_telegram_menu(chat_id, text: str, menu_key: str = "main"):
    buttons = TELEGRAM_MENUS.get(menu_key, TELEGRAM_MENUS["main"])
    return send_telegram_message(chat_id, text, {"inline_keyboard": buttons})


def answer_callback_query(callback_query_id: str, text: str = ""):
    """
    WAJIB dipanggil saat tombol diklik agar tombol tidak loading terus.
    Ini adalah akar masalah tombol tidak responsif.
    """
    import urllib.request, urllib.error
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "ISI_TOKEN_BOT_ANDA_DI_SINI":
        print("[Telegram] ❌ Tidak bisa answer_callback — token belum diset!")
        return
    payload = json.dumps({
        "callback_query_id": callback_query_id,
        "text": text,
    }).encode()
    req = urllib.request.Request(
        f"{TELEGRAM_API_BASE}/answerCallbackQuery",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=5)
        print(f"[Telegram] ✅ answerCallbackQuery: {callback_query_id[:10]}...")
    except urllib.error.HTTPError as e:
        print(f"[Telegram] ❌ answerCallbackQuery HTTP {e.code}: {e.read().decode()}")
    except Exception as e:
        print(f"[Telegram] ❌ answerCallbackQuery error: {e}")


def verify_telegram_webhook(request_body: bytes, secret_token: str) -> bool:
    if not TELEGRAM_WEBHOOK_SECRET:
        return True
    return hmac.compare_digest(secret_token, TELEGRAM_WEBHOOK_SECRET)


# ══════════════════════════════════════════════════════════════════════════════
#  ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    if "session_id" not in session:
        session["session_id"] = str(uuid.uuid4())
        session["menu"] = "main"
    get_or_create_session(session["session_id"], "web")
    return render_template("index.html")


@app.route("/api/chat_direct", methods=["POST"])
def chat_direct():
    """
    Route khusus untuk web — langsung kembalikan jawaban bot
    tanpa routing ke dashboard admin.
    """
    data = request.json
    user_message = data.get("message", "").strip()
    if not user_message:
        return jsonify({"error": "Pesan kosong"}), 400

    if "menu" not in session:
        session["menu"] = "main"
    if "session_id" not in session:
        session["session_id"] = str(uuid.uuid4())

    session_data = {"menu": session.get("menu", "main")}
    bot_data = get_bot_response(user_message, session_data)
    session["menu"] = session_data.get("menu", "main")

    ts = datetime.now().strftime("%H:%M")
    bot_data["timestamp"] = ts

    session_id = session["session_id"]
    save_message(session_id, "bot", bot_data.get("message", ""), "web")

    return jsonify(bot_data)


@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.json
    user_message = data.get("message", "").strip()
    if not user_message:
        return jsonify({"error": "Pesan kosong"}), 400

    if "menu" not in session:
        session["menu"] = "main"
    if "session_id" not in session:
        session["session_id"] = str(uuid.uuid4())

    session_id   = session["session_id"]
    session_data = {"menu": session.get("menu", "main")}

    save_message(session_id, "user", user_message, "web")
    ts = datetime.now().strftime("%H:%M")

    waiting_response = {
        "type": "waiting",
        "message": "✅ Pesan Anda telah diterima. Petugas BPOM akan segera membalas.",
        "timestamp": ts,
        "quick_replies": [],
    }

    def _emit_web_msg():
        socketio.emit("new_web_message", {
            "session_id":   session_id,
            "user_message": user_message,
            "timestamp":    ts,
        }, namespace="/", room="dashboard")
    threading.Thread(target=_emit_web_msg, daemon=True).start()

    return jsonify(waiting_response)


@app.route("/api/reset", methods=["POST"])
def reset():
    session["menu"] = "main"
    session["chat_history"] = []
    if "session_id" in session:
        sid = session["session_id"]
        if sid in active_sessions:
            active_sessions[sid]["menu"]     = "main"
            active_sessions[sid]["messages"] = []
    return jsonify({"status": "ok"})


@app.route("/api/welcome", methods=["GET"])
def welcome():
    return jsonify({
        "type":          "text_with_menu",
        "message":       (
            "👋 **Selamat datang di Chatbot BPOM Lubuklinggau!**\n\n"
            "Saya siap membantu Anda dengan informasi seputar:\n"
            "• 📝 Registrasi & sertifikasi produk\n"
            "• 🔍 Pengecekan keamanan produk\n"
            "• 📢 Pengaduan produk ilegal\n"
            "• 💡 Tips keamanan konsumen\n"
            "• 📋 Regulasi dan peraturan BPOM\n\n"
            "Silakan pilih menu di bawah atau ketik pertanyaan Anda! 😊"
        ),
        "quick_replies": QUICK_MENUS["main"],
        "timestamp":     datetime.now().strftime("%H:%M"),
    })


# ══════════════════════════════════════════════════════════════════════════════
#  TELEGRAM WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/webhook/telegram", methods=["POST"])
def telegram_webhook():
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not verify_telegram_webhook(request.data, secret):
        print("[Telegram] ❌ Webhook unauthorized — secret token tidak cocok")
        return jsonify({"error": "Unauthorized"}), 403

    update = request.json
    if not update:
        return jsonify({"ok": True})

    print(f"[Telegram] 📨 Update diterima: {json.dumps(update)[:200]}...")

    # ── Handle callback_query (klik tombol inline keyboard) ──────────────────
    callback_query = update.get("callback_query")
    if callback_query:
        cb_id       = callback_query["id"]
        cb_data     = callback_query.get("data", "main")
        cb_chat_id  = callback_query["message"]["chat"]["id"]
        cb_username = (callback_query["from"].get("username")
                       or callback_query["from"].get("first_name", "User"))

        print(f"[Telegram] 🔘 Callback dari @{cb_username}: {cb_data}")

        # WAJIB: konfirmasi klik tombol agar tidak loading terus
        answer_callback_query(cb_id)

        menu_responses = {
            "main":                ("*Menu Utama BPOM Lubuklinggau*\n\nSilakan pilih layanan:", "main"),
            "registrasi":          ("*Registrasi Produk*\n\nPilih informasi yang dibutuhkan:", "registrasi"),
            "cek_produk":          ("*Cek Produk BPOM*\n\nPilih informasi yang dibutuhkan:", "cek_produk"),
            "pengaduan":           ("*Pengaduan*\n\nPilih informasi yang dibutuhkan:", "pengaduan"),
            "tips":                (
                "*Tips Keamanan Konsumen BPOM*\n\n"
                "• Cek nomor registrasi BPOM\n"
                "• Perhatikan tanggal kedaluwarsa\n"
                "• Waspadai produk tanpa izin edar\n"
                "• Beli di tempat resmi\n"
                "• Laporkan ke: *1500533*", "main"),
            "kontak":              (
                "*Kontak BPOM Lubuklinggau*\n\n"
                "📍 Jl. Yos Sudarso No. 12\n"
                "☎️ (0733) 325678\n"
                "📧 bpom.lubuklinggau@pom.go.id\n"
                "⏰ Sen-Jum 08.00-16.00 WIB\n"
                "📞 Hotline: *1500533*", "main"),
            "regulasi":            (
                "*Regulasi BPOM*\n\n"
                "• Peraturan BPOM tentang pangan\n"
                "• Regulasi obat dan suplemen\n"
                "• Aturan kosmetik dan alkes\n\n"
                "🌐 Kunjungi: jdih.pom.go.id", "main"),
            "prosedur_registrasi": (
                "*Prosedur Registrasi*\n\n"
                "1. Daftar akun e-reg.pom.go.id\n"
                "2. Lengkapi data perusahaan\n"
                "3. Upload dokumen persyaratan\n"
                "4. Bayar PNBP\n"
                "5. Tunggu evaluasi 3-14 hari kerja", "registrasi"),
            "syarat_registrasi":   (
                "*Syarat Registrasi*\n\n"
                "• NIB (Nomor Induk Berusaha)\n"
                "• NPWP perusahaan\n"
                "• Sertifikat GMP/CPOTB\n"
                "• Hasil uji laboratorium\n"
                "• Label produk", "registrasi"),
            "biaya_registrasi":    (
                "*Biaya Registrasi*\n\n"
                "Biaya PNBP sesuai PP No. 32/2017:\n"
                "• Pangan: Rp 100.000 - 500.000\n"
                "• Kosmetik: Rp 500.000 - 1.500.000\n"
                "• Obat tradisional: Rp 150.000 - 1.000.000", "registrasi"),
            "cara_cek":            (
                "*Cara Cek Produk BPOM*\n\n"
                "1. Download aplikasi *BPOM Mobile*\n"
                "2. Scan barcode produk\n"
                "3. Kunjungi cekbpom.pom.go.id\n"
                "4. Masukkan nomor registrasi\n"
                "5. Cek keaslian produk", "cek_produk"),
            "kode_registrasi":     (
                "*Arti Kode Registrasi*\n\n"
                "• *BPOM RI MD* = Produk dalam negeri\n"
                "• *BPOM RI ML* = Produk impor\n"
                "• *BPOM RI TR* = Obat tradisional\n"
                "• *BPOM RI NA* = Kosmetik DN\n"
                "• *BPOM RI NC* = Kosmetik impor", "cek_produk"),
            "produk_berbahaya":    (
                "*Produk Berbahaya*\n\n"
                "Ciri produk berbahaya:\n"
                "• Tanpa nomor registrasi BPOM\n"
                "• Harga jauh di bawah pasaran\n"
                "• Klaim berlebihan\n"
                "• Label tidak lengkap\n\n"
                "📞 Laporkan ke: *1500533*", "cek_produk"),
            "cara_melapor":        (
                "*Cara Melapor Pengaduan*\n\n"
                "1. Hubungi hotline *1500533*\n"
                "2. Email: halobpom@pom.go.id\n"
                "3. Aplikasi BPOM Mobile\n"
                "4. Datang langsung ke kantor\n"
                "5. Website: www.pom.go.id", "pengaduan"),
            "kontak_pengaduan":    (
                "*Kontak Pengaduan*\n\n"
                "• Hotline: *1500533*\n"
                "• WhatsApp: 08121 9999 533\n"
                "• Email: halobpom@pom.go.id\n"
                "• Jam layanan: 08.00-20.00 WIB", "pengaduan"),
        }

        resp_text, next_menu = menu_responses.get(cb_data, ("🏠 Menu Utama", "main"))
        send_telegram_menu(cb_chat_id, resp_text, next_menu)

        # Simpan ke session & forward ke dashboard
        if cb_chat_id not in telegram_session_map:
            telegram_session_map[cb_chat_id] = f"tg_{cb_chat_id}_{uuid.uuid4().hex[:8]}"
        session_id = telegram_session_map[cb_chat_id]
        sess = get_or_create_session(session_id, "telegram", tg_chat_id=cb_chat_id)
        sess["username"] = cb_username
        save_message(session_id, "user", f"[Menu] {cb_data}", "telegram")

        def _emit_cb():
            socketio.emit("new_telegram_message", {
                "session_id":   session_id,
                "tg_chat_id":   cb_chat_id,
                "username":     cb_username,
                "user_message": f"🔘 Pilih menu: {cb_data}",
                "timestamp":    datetime.now().strftime("%H:%M"),
            }, namespace="/", room="dashboard")
        threading.Thread(target=_emit_cb, daemon=True).start()

        return jsonify({"ok": True})

    # ── Handle pesan teks biasa ───────────────────────────────────────────────
    message = update.get("message") or update.get("edited_message")
    if not message:
        return jsonify({"ok": True})

    tg_chat_id  = message["chat"]["id"]
    tg_username = (message["chat"].get("username")
                   or message["chat"].get("first_name", "User"))
    tg_text     = message.get("text", "").strip()

    if not tg_text:
        return jsonify({"ok": True})

    print(f"[Telegram] 💬 Pesan dari @{tg_username}: {tg_text[:80]}")

    if tg_chat_id not in telegram_session_map:
        telegram_session_map[tg_chat_id] = f"tg_{tg_chat_id}_{uuid.uuid4().hex[:8]}"

    session_id = telegram_session_map[tg_chat_id]
    sess = get_or_create_session(session_id, "telegram", tg_chat_id=tg_chat_id)
    sess["username"] = tg_username

    if tg_text in ["/start", "/menu", "/help"]:
        send_telegram_menu(
            tg_chat_id,
            "*Selamat datang di BPOM Lubuklinggau!* 👋\n\n"
            "Saya asisten informasi BPOM. Silakan pilih menu di bawah "
            "atau ketik pertanyaan Anda langsung:",
            "main"
        )
        return jsonify({"ok": True})

    save_message(session_id, "user", tg_text, "telegram")

    send_telegram_menu(
        tg_chat_id,
        "✅ Pesan diterima! Petugas BPOM akan segera membalas.\n\n"
        "Sambil menunggu, Anda juga bisa pilih menu di bawah:",
        "main"
    )

    def _emit_to_dashboard():
        socketio.emit("new_telegram_message", {
            "session_id":   session_id,
            "tg_chat_id":   tg_chat_id,
            "username":     tg_username,
            "user_message": tg_text,
            "timestamp":    datetime.now().strftime("%H:%M"),
        }, namespace="/", room="dashboard")
    threading.Thread(target=_emit_to_dashboard, daemon=True).start()

    return jsonify({"ok": True})


# ══════════════════════════════════════════════════════════════════════════════
#  DASHBOARD API
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/dashboard/sessions")
def api_dashboard_sessions():
    sessions_list = []
    for sid, data in active_sessions.items():
        last_msg = data["messages"][-1] if data["messages"] else None
        sessions_list.append({
            "id":            sid,
            "source":        data["source"],
            "username":      data.get("username", ""),
            "message_count": len(data["messages"]),
            "last_message":  last_msg["text"][:80] if last_msg else "",
            "last_active":   data["last_active"],
        })
    sessions_list.sort(key=lambda x: x["last_active"], reverse=True)
    return jsonify(sessions_list)


@app.route("/api/dashboard/session/<session_id>")
def api_session_detail(session_id):
    sess = active_sessions.get(session_id)
    if not sess:
        return jsonify({"error": "Sesi tidak ditemukan"}), 404
    return jsonify(sess)


@app.route("/api/dashboard/reply", methods=["POST"])
def api_dashboard_reply():
    data       = request.json
    session_id = data.get("session_id", "")
    reply_text = data.get("message", "").strip()

    if not session_id or not reply_text:
        return jsonify({"error": "session_id dan message wajib diisi"}), 400

    sess = active_sessions.get(session_id)
    if not sess:
        return jsonify({"error": "Sesi tidak ditemukan"}), 404

    msg = save_message(session_id, "admin", reply_text, "dashboard")

    if sess["source"] == "telegram":
        # Ambil tg_chat_id langsung dari sesi (lebih andal daripada cari di map)
        tg_chat_id = sess.get("tg_chat_id")
        if not tg_chat_id:
            # Fallback: cari di telegram_session_map
            tg_chat_id = next(
                (cid for cid, sid in telegram_session_map.items() if sid == session_id),
                None,
            )
        print(f"[Dashboard→Telegram] session={session_id} tg_chat_id={tg_chat_id}")
        if tg_chat_id:
            ok = send_telegram_message(tg_chat_id, f"👨‍💼 *Petugas BPOM:*\n{reply_text}")
            print(f"[Dashboard→Telegram] Kirim ke {tg_chat_id}: {'✅ Berhasil' if ok else '❌ GAGAL'}")
        else:
            print(f"[Dashboard→Telegram] ❌ tg_chat_id tidak ditemukan! Sesi: {sess}")

    socketio.emit("admin_reply", {
        "message":   reply_text,
        "timestamp": msg["timestamp"],
        "role":      "admin",
    }, room=session_id)

    socketio.emit("session_updated", {
        "session_id":  session_id,
        "last_message": reply_text[:80],
        "last_active":  sess["last_active"],
    }, room="dashboard")

    return jsonify({"status": "ok", "message": msg})


@app.route("/api/dashboard/stats")
def api_dashboard_stats():
    total      = len(active_sessions)
    web_count  = sum(1 for s in active_sessions.values() if s["source"] == "web")
    tg_count   = sum(1 for s in active_sessions.values() if s["source"] == "telegram")
    total_msgs = sum(len(s["messages"]) for s in active_sessions.values())
    return jsonify({
        "total_sessions":   total,
        "web_sessions":     web_count,
        "telegram_sessions": tg_count,
        "total_messages":   total_msgs,
    })


# ══════════════════════════════════════════════════════════════════════════════
#  WEBSOCKET EVENTS
# ══════════════════════════════════════════════════════════════════════════════

@socketio.on("connect")
def on_connect():
    pass


@socketio.on("join_user")
def on_join_user(data):
    sid = data.get("session_id")
    if sid:
        join_room(sid)
        emit("joined", {"room": sid, "status": "ok"})


@socketio.on("join_dashboard")
def on_join_dashboard(data=None):
    join_room("dashboard")
    emit("joined", {"room": "dashboard", "status": "ok"})


@socketio.on("chat_message_ws")
def on_chat_message_ws(data):
    session_id   = data.get("session_id", "")
    user_message = data.get("message", "").strip()

    if not session_id or not user_message:
        emit("error", {"message": "Data tidak lengkap"})
        return

    sess = get_or_create_session(session_id, "web")
    save_message(session_id, "user", user_message, "web")
    emit("typing_start", {}, room=session_id)
    ts = datetime.now().strftime("%H:%M")

    def _forward_to_dashboard():
        socketio.emit("bot_reply", {
            "type":          "waiting",
            "message":       "✅ Pesan Anda telah diterima. Petugas BPOM akan segera membalas.",
            "timestamp":     ts,
            "quick_replies": [],
        }, room=session_id)
        socketio.emit("typing_stop", {}, room=session_id)
        socketio.emit("new_web_message", {
            "session_id":   session_id,
            "user_message": user_message,
            "timestamp":    ts,
        }, namespace="/", room="dashboard")

    threading.Thread(target=_forward_to_dashboard, daemon=True).start()


@socketio.on("disconnect")
def on_disconnect():
    pass


# ══════════════════════════════════════════════════════════════════════════════
#  SETUP HELPER
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/debug/sessions")
def debug_sessions():
    """Route debug — bisa dihapus setelah sistem berjalan normal."""
    return jsonify({
        "telegram_session_map": {str(k): v for k, v in telegram_session_map.items()},
        "active_sessions": {
            k: {
                "source":      v["source"],
                "tg_chat_id":  v.get("tg_chat_id"),
                "username":    v.get("username"),
                "msg_count":   len(v["messages"]),
            }
            for k, v in active_sessions.items()
        }
    })


@app.route("/setup/telegram", methods=["GET"])
def setup_telegram_info():
    host        = request.host_url.rstrip("/")
    webhook_url = f"{host}/webhook/telegram"
    curl_cmd    = (
        f'curl -X POST "https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN or "<TOKEN>"}/setWebhook" '
        f'-H "Content-Type: application/json" '
        f'-d \'{{"url": "{webhook_url}", "secret_token": "{TELEGRAM_WEBHOOK_SECRET}"}}\''
    )
    return jsonify({
        "instruksi":    "Daftarkan URL berikut sebagai webhook Telegram Bot Anda",
        "webhook_url":  webhook_url,
        "token_set":    bool(TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_TOKEN != "ISI_TOKEN_BOT_ANDA_DI_SINI"),
        "curl_command": curl_cmd,
        "catatan": (
            "Untuk uji lokal, gunakan ngrok: "
            "ngrok http 5000  →  salin URL https → daftarkan ke Telegram"
        ),
    })


# ══════════════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 60)
    print("  BPOM Lubuklinggau — WebSocket + Telegram Edition (FIXED)")
    print(f"  Chatbot  : http://127.0.0.1:5000")
    print(f"  Dashboard: http://127.0.0.1:5000/dashboard")
    print(f"  Setup TG : http://127.0.0.1:5000/setup/telegram")
    print("=" * 60)
    import os
port = int(os.environ.get("PORT", 5000))
socketio.run(app, debug=False, port=port, host="0.0.0.0", use_reloader=False)r=False)
