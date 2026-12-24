import os
import threading
import time
import requests
from flask import Flask, request

app = Flask(__name__)

# --- CONFIGURATION (Can also be set via environment variables) ---
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK", "YOUR_DISCORD_WEBHOOK_URL_HERE")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")
HEARTBEAT_SECRET = os.getenv("HEARTBEAT_SECRET", "")  # Optional shared token
TIMEOUT_LIMIT = int(os.getenv("TIMEOUT_LIMIT", "180"))  # Seconds (default: 3 minutes)
NODE_LABEL = os.getenv("NODE_LABEL", "Monad Node")

last_ping_time = time.time()
alert_sent = False


def _is_configured(value, placeholder_prefix="YOUR_"):
    return bool(value) and not str(value).startswith(placeholder_prefix)


def notify_channels(msg):
    """Safely sends notifications to configured Discord and/or Telegram channels."""
    if _is_configured(DISCORD_WEBHOOK):
        try:
            requests.post(DISCORD_WEBHOOK, json={"content": msg}, timeout=5)
        except requests.RequestException as e:
            print(f"⚠️ [DISCORD ERROR] {e}")

    if _is_configured(TELEGRAM_BOT_TOKEN) and _is_configured(TELEGRAM_CHAT_ID):
        try:
            t_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            requests.post(
                t_url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
                timeout=5,
            )
        except requests.RequestException as e:
            print(f"⚠️ [TELEGRAM ERROR] {e}")


@app.route("/ping", methods=["GET", "POST"])
def ping():
    """Endpoint that receives the 'I am alive' signal from the main node."""
    global last_ping_time, alert_sent

    if HEARTBEAT_SECRET:
        provided = request.headers.get("X-Heartbeat-Token") or request.args.get("token", "")
        if provided != HEARTBEAT_SECRET:
            return "Unauthorized", 401

    last_ping_time = time.time()

    if alert_sent:
        recovery_msg = f"✅ *INFO:* `{NODE_LABEL}` has reconnected and is sending heartbeats again!"
        notify_channels(recovery_msg)
        alert_sent = False

    return "OK", 200


@app.route("/health", methods=["GET"])
def health():
    elapsed = int(time.time() - last_ping_time)
    status = "down" if alert_sent else "ok"
    return {"status": status, "seconds_since_last_ping": elapsed}, 200


def check_timeout():
    """Background task that continuously checks the time passed since the last ping."""
    global alert_sent
    while True:
        time.sleep(10)
        elapsed = time.time() - last_ping_time
        if elapsed > TIMEOUT_LIMIT and not alert_sent:
            print(f"[ALERT] Cannot reach {NODE_LABEL} for {int(elapsed)}s! Triggering alarms...")
            msg = (
                f"🚨 *CRITICAL ALERT: {NODE_LABEL} is Down or Disconnected!* 🚨\n"
                f"No heartbeat received for over `{TIMEOUT_LIMIT}` seconds!"
            )
            notify_channels(msg)
            alert_sent = True


if __name__ == "__main__":
    checker = threading.Thread(target=check_timeout, daemon=True)
    checker.start()
    print(f"🛡️ Heartbeat Server Started for {NODE_LABEL}. Listening on port 5000...")
    app.run(host="0.0.0.0", port=5000)
