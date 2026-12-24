# -*- coding: utf-8 -*-
"""
Monad MAINNET Node Watchdog (v2.1)
Features:
- Real-time RPC block height, dynamic block time, TPS, Gas/sec, Base Fee
- Huginn Validator API tracking (Stake, Rewards, Session Earned, Uptime, Jailed, API Lag)
- Systemd core service health monitoring (monad-bft, monad-execution, monad-rpc)
- Authenticated UDP (8001/udp) & Prometheus (:8889) endpoint checks
- MIP-8 Disk I/O, TrieDB capacity, and NVMe SMART wear/temperature tracking
- Sustained breach filtering, alert cooldowns, Telegram + Discord alerts, Heartbeat Dead-Man's Switch
"""

import datetime
import re
import subprocess
import threading
import time
import psutil
import requests

# --- DEFAULT CONFIGURATION (Override cleanly via config.py) ---
TELEGRAM_BOT_TOKEN = "YOUR_TELEGRAM_BOT_TOKEN"
TELEGRAM_CHAT_ID = "YOUR_TELEGRAM_CHAT_ID"
DISCORD_WEBHOOK_URL = ""  # Optional: Paste Discord Webhook URL
WATCHDOG_SERVER_IP = ""   # Optional: e.g., "http://YOUR_SECONDARY_VPS_IP:5000"
HEARTBEAT_SECRET = ""     # Optional: Shared token if configured on heartbeat_server.py

NODE_RPC_URL = "http://localhost:8080"
PROMETHEUS_METRICS_URL = "http://127.0.0.1:8889/metrics"
VALIDATOR_MONIKER = "YOUR_MONIKER"

# --- MAINNET API TRACKING ---
VALIDATOR_ADDRESS = "YOUR_VALIDATOR_PUBKEY_OR_ADDRESS"
HUGINN_BASE_URL = "https://validator-api.huginn.tech/monad-api"

# --- ALERT THRESHOLDS ---
ALERT_CPU_THRESHOLD = 85
ALERT_DISK_THRESHOLD = 90
ALERT_RAM_THRESHOLD = 85
ALERT_TIMEOUT_THRESHOLD = 3
ALERT_TPS_THRESHOLD = 4500
ALERT_GAS_SEC_THRESHOLD = 300_000_000
ALERT_BASE_FEE_THRESHOLD = 150
STAKE_THRESHOLD = 10_000_000
API_LAG_THRESHOLD = 5000

# Require sustained breaches across consecutive checks to reduce transient noise
SUSTAINED_BREACH_COUNT = 3
ALERT_COOLDOWN_SECONDS = 300

CHECK_INTERVAL = 2
AUTO_REPORT_INTERVAL = 1 * 60 * 60
CORE_SERVICES = ["monad-bft", "monad-execution", "monad-rpc"]

# Load user overrides from config.py if present (recommended so git pull never overwrites secrets)
try:
    from config import *  # noqa: F401, F403
except ImportError:
    pass

# --- RUNTIME STATE ---
start_time = time.time()
missed_block_counter = 0

last_io_counters = None
last_io_time = 0.0

last_block_time_check = 0.0
last_block_height_for_time = 0
last_calculated_block_time_ms = 0.0

initial_rewards = None

cached_monad_details = {
    "triedb_percent": None,
    "triedb_str": "N/A",
    "sync_status": "Unknown",
    "epoch": "N/A",
    "round": "N/A",
}
cached_val_api_data = None
cached_epoch_details = ("N/A", "N/A", "N/A")
cached_infra_checks = {
    "version": "Unknown",
    "services": {s: "unknown" for s in CORE_SERVICES},
    "auth_udp_8001": False,
    "prometheus_ok": False,
}


def _is_configured(val, placeholder_prefix="YOUR_"):
    return bool(val) and not str(val).startswith(placeholder_prefix)


def get_uptime():
    seconds = time.time() - start_time
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    return f"{int(d)}d {int(h)}h {int(m)}m"


def format_bytes(size):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0:
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} PB"


def telegram_api(method, data=None):
    if not _is_configured(TELEGRAM_BOT_TOKEN):
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if data:
            response = requests.post(url, data=data, timeout=6)
        else:
            response = requests.get(url, timeout=6)
        return response.json()
    except requests.RequestException as e:
        print(f"⚠️ [TELEGRAM API ERROR] {e}")
        return None


def send_message(chat_id, text):
    if not _is_configured(TELEGRAM_BOT_TOKEN) or not _is_configured(chat_id):
        return
    res = telegram_api("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"})
    # Fallback to plain text if Markdown formatting fails (e.g. unescaped underscores in moniker)
    if res and not res.get("ok"):
        telegram_api("sendMessage", {"chat_id": chat_id, "text": text})


def send_discord(text):
    if not _is_configured(DISCORD_WEBHOOK_URL):
        return
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=5)
    except requests.RequestException as e:
        print(f"⚠️ [DISCORD ERROR] {e}")


def send_alert(text):
    send_message(TELEGRAM_CHAT_ID, text)
    send_discord(text)


def get_monad_version():
    try:
        out = subprocess.check_output(["monad-bft", "--version"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return out.strip().splitlines()[0] if out.strip() else "Unknown"
    except Exception:
        return "Unknown"


def check_core_services():
    statuses = {}
    for svc in CORE_SERVICES:
        try:
            res = subprocess.run(
                ["systemctl", "is-active", svc],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            statuses[svc] = res.stdout.strip() or "inactive"
        except Exception:
            statuses[svc] = "unknown"
    return statuses


def check_auth_udp_port():
    try:
        out = subprocess.check_output(["ss", "-uln"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return bool(re.search(r":8001\b", out))
    except Exception:
        return False


def check_prometheus_metrics():
    if not PROMETHEUS_METRICS_URL:
        return False
    try:
        resp = requests.get(PROMETHEUS_METRICS_URL, timeout=2)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def refresh_infra_checks():
    return {
        "version": get_monad_version(),
        "services": check_core_services(),
        "auth_udp_8001": check_auth_udp_port(),
        "prometheus_ok": check_prometheus_metrics(),
    }


def get_nvme_stats():
    nvme_lines = []
    try:
        ls_output = subprocess.check_output(["ls", "/dev/"], text=True, timeout=3)
        drives = [d for d in ls_output.split("\n") if re.match(r"^nvme\d+n\d+$", d)]

        for drive in drives:
            try:
                output = subprocess.check_output(
                    ["nvme", "smart-log", f"/dev/{drive}"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                wear_match = re.search(r"percentage_used\s*:\s*(\d+)", output, re.IGNORECASE)
                temp_match = re.search(r"temperature\s*:\s*(\d+)", output, re.IGNORECASE)

                if wear_match and temp_match:
                    wear = int(wear_match.group(1))
                    temp = int(temp_match.group(1))
                    emoji = "🟢" if wear < 75 else ("🟡" if wear < 100 else "🔴")
                    nvme_lines.append(f"{emoji} *NVMe {drive}:* Wear `{wear}%` | Temp `{temp}°C`")
            except subprocess.SubprocessError:
                continue
    except subprocess.SubprocessError:
        pass

    return "\n".join(nvme_lines) if nvme_lines else ""


def get_temperature():
    try:
        if hasattr(psutil, "sensors_temperatures"):
            temps = psutil.sensors_temperatures()
            if not temps:
                return "N/A"
            for _, entries in temps.items():
                for entry in entries:
                    if entry.current is not None:
                        return f"{entry.current:.1f}°C"
    except Exception:
        pass
    return "N/A"


def get_system_health():
    global last_io_counters, last_io_time
    cpu = psutil.cpu_percent(interval=0.2)
    ram = psutil.virtual_memory().percent

    disk_info = psutil.disk_usage("/")
    disk_percent = disk_info.percent
    disk_str = f"{format_bytes(disk_info.used)} / {format_bytes(disk_info.total)} ({disk_percent}%)"

    current_io = psutil.disk_io_counters()
    current_time = time.time()
    disk_io_str = "0.00 MB/s Read | 0.00 MB/s Write"

    if current_io and last_io_counters and last_io_time:
        time_diff = current_time - last_io_time
        if time_diff > 0:
            read_speed = max(0.0, (current_io.read_bytes - last_io_counters.read_bytes) / time_diff / (1024 * 1024))
            write_speed = max(0.0, (current_io.write_bytes - last_io_counters.write_bytes) / time_diff / (1024 * 1024))
            disk_io_str = f"{read_speed:.2f} MB/s Read | {write_speed:.2f} MB/s Write"

    if current_io:
        last_io_counters = current_io
    last_io_time = current_time

    temp_str = get_temperature()
    nvme_str = get_nvme_stats()

    return cpu, ram, disk_percent, disk_str, disk_io_str, temp_str, nvme_str


def get_epoch_details():
    try:
        epoch_url = f"{HUGINN_BASE_URL}/staking/epoch"
        response = requests.get(epoch_url, timeout=4)
        if response.status_code == 200:
            data = response.json()
            if data.get("success") and "epoch" in data:
                current_epoch = data["epoch"]
                progress = data.get("progress", data.get("epoch_progress", "N/A"))
                blocks_left = data.get("blocks_remaining", data.get("time_remaining", "N/A"))

                if isinstance(progress, (float, int)):
                    progress_str = f"{progress * 100:.2f}" if progress < 1 else f"{progress:.2f}"
                else:
                    progress_str = str(progress)

                return current_epoch, progress_str, str(blocks_left)
    except requests.RequestException:
        pass
    return "N/A", "N/A", "N/A"


def get_validator_api_details():
    if not _is_configured(VALIDATOR_ADDRESS):
        return None
    try:
        uptime_url = f"{HUGINN_BASE_URL}/validator/uptime/{VALIDATOR_ADDRESS}"
        uptime_response = requests.get(uptime_url, timeout=5)
        uptime_response.raise_for_status()
        uptime_data = uptime_response.json()

        val_info = uptime_data.get("uptime", uptime_data)
        val_id = val_info.get("validator_id")
        api_block_height = val_info.get("last_block_height")

        total_events = val_info.get("total_events", 0)
        finalized = val_info.get("finalized_count", 0)
        timeout_count = val_info.get("timeout_count", 0)
        uptime_pct = (finalized / total_events * 100) if total_events > 0 else 0.0

        stake = 0.0
        rewards = 0.0
        is_jailed = False
        val_status = "unknown"

        if val_id is not None:
            stake_url = f"{HUGINN_BASE_URL}/staking/validator/{val_id}"
            stake_response = requests.get(stake_url, timeout=5)
            if stake_response.status_code == 200:
                stake_data = stake_response.json()
                if stake_data.get("success") and "validator" in stake_data:
                    v_data = stake_data["validator"]
                    stake = float(v_data.get("stake", 0))
                    rewards = float(v_data.get("unclaimed_rewards", 0))
                    is_jailed = v_data.get("jailed", False)
                    val_status = v_data.get("status", "unknown")

        return {
            "val_id": val_id,
            "stake": stake,
            "rewards": rewards,
            "uptime_pct": uptime_pct,
            "timeout_count": timeout_count,
            "is_jailed": is_jailed,
            "status": val_status,
            "api_block_height": api_block_height,
        }
    except requests.RequestException:
        return None


def get_eth_block_details():
    global last_block_time_check, last_block_height_for_time, last_calculated_block_time_ms
    payload = {"jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": ["latest", False], "id": 1}
    try:
        response = requests.post(NODE_RPC_URL, json=payload, timeout=3)
        response.raise_for_status()
        data = response.json()
        if "result" in data and data["result"]:
            block = data["result"]
            height = int(block["number"], 16)

            current_time = time.time()
            if last_block_height_for_time != 0 and height > last_block_height_for_time:
                blocks_diff = height - last_block_height_for_time
                time_diff = current_time - last_block_time_check
                if time_diff > 0:
                    last_calculated_block_time_ms = (time_diff / blocks_diff) * 1000
                last_block_time_check = current_time
                last_block_height_for_time = height
            elif last_block_height_for_time == 0:
                last_block_time_check = current_time
                last_block_height_for_time = height

            block_time_ms = last_calculated_block_time_ms
            blocks_per_sec = (1000.0 / block_time_ms) if block_time_ms > 0 else 2.5

            tx_in_block = len(block.get("transactions", []))
            estimated_tps = int(tx_in_block * blocks_per_sec)

            gas_used = int(block.get("gasUsed", "0x0"), 16)
            base_fee = int(block.get("baseFeePerGas", "0x0"), 16) / 10**9
            gas_per_sec = int(gas_used * blocks_per_sec)

            return height, estimated_tps, gas_per_sec, base_fee, block_time_ms
        return None, 0, 0, 0.0, 0.0
    except requests.RequestException:
        return None, 0, 0, 0.0, 0.0


def get_monad_status_details():
    details = {"triedb_percent": None, "triedb_str": "N/A", "sync_status": "Unknown", "epoch": "N/A", "round": "N/A"}
    try:
        result = subprocess.run(
            ["monad-status"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=4
        )
        lines = result.stdout.split("\n")
        in_consensus = False
        capacity_str = ""
        used_amount_str = ""

        for line in lines:
            if line.startswith("consensus:"):
                in_consensus = True
            elif line.startswith("statesync:") or line.startswith("rpc:"):
                in_consensus = False

            if in_consensus:
                if "status:" in line:
                    details["sync_status"] = line.split("status:")[1].strip()
                elif "round:" in line:
                    details["round"] = line.split("round:")[1].strip()

            if "capacity:" in line:
                capacity_str = line.split("capacity:")[1].strip()
            if "used:" in line and "%" in line:
                match = re.search(r"used:\s*(.*?)\s*\(([\d\.]+)\%\)", line)
                if match:
                    used_amount_str = match.group(1).strip()
                    details["triedb_percent"] = float(match.group(2))

        if capacity_str and used_amount_str and details["triedb_percent"] is not None:
            details["triedb_str"] = f"{used_amount_str} / {capacity_str} ({details['triedb_percent']}%)"
        elif details["triedb_percent"] is not None:
            details["triedb_str"] = f"{details['triedb_percent']}%"
        return details
    except subprocess.SubprocessError:
        return details


def create_services_message():
    infra = refresh_infra_checks()
    svc_lines = []
    for svc, st in infra["services"].items():
        emoji = "🟢" if st == "active" else "🔴"
        svc_lines.append(f"{emoji} `{svc}`: `{st}`")
    udp_icon = "🟢 Active" if infra["auth_udp_8001"] else "🔴 Not Listening"
    prom_icon = "🟢 Online" if infra["prometheus_ok"] else "🟡 Offline"
    return (
        f"🔧 *{VALIDATOR_MONIKER} | SERVICES & NETWORK*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏷️ *Version:* `{infra['version']}`\n"
        + "\n".join(svc_lines)
        + f"\n🔐 *Auth UDP (8001/udp):* {udp_icon}\n"
        f"📊 *Prometheus (:8889):* {prom_icon}"
    )


def create_status_message():
    local_height, tps, gas_sec, base_fee, block_time_ms = get_eth_block_details()
    cpu, ram, disk_percent, disk_str, disk_io_str, temp_str, nvme_str = get_system_health()

    if local_height is None:
        return "🚨 *ERROR:* Cannot reach local Node RPC!"

    uptime = get_uptime()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    api_epoch = cached_epoch_details[0]
    val_data = cached_val_api_data
    monad_details = cached_monad_details
    infra = cached_infra_checks

    if val_data and val_data.get("is_jailed"):
        val_status = "🛑 `JAILED (Slashed!)`"
    elif val_data and "stake" in val_data:
        if val_data["stake"] < STAKE_THRESHOLD:
            val_status = "💤 `Inactive / Standby`"
        elif missed_block_counter > 0:
            val_status = f"⚠️ `Missing Blocks! ({missed_block_counter})`"
        else:
            val_status = "✅ `Active / Signing`"
    else:
        val_status = f"⚠️ `Missing Blocks! ({missed_block_counter})`" if missed_block_counter > 0 else "✅ `Active / Signing`"

    triedb_str = monad_details.get("triedb_str", "N/A")
    sync_status = monad_details.get("sync_status", "Unknown")
    rnd = monad_details.get("round", "N/A")
    sync_emoji = "🟢" if sync_status == "in-sync" else "🟡"

    all_svc_ok = all(st == "active" for st in infra["services"].values())
    svc_summary = "🟢 All Active" if all_svc_ok else "🔴 Issue Detected (/services)"
    udp_summary = "🟢 8001/udp" if infra["auth_udp_8001"] else "🔴 8001/udp OFF"
    prom_summary = "🟢 :8889" if infra["prometheus_ok"] else "🟡 :8889 OFF"

    if val_data and val_data.get("val_id") is not None:
        stake = val_data["stake"]
        rewards = val_data["rewards"]
        uptime_pct = val_data["uptime_pct"]
        api_timeouts = val_data.get("timeout_count", 0)
        session_earned = rewards - initial_rewards if initial_rewards is not None else 0.0

        val_section = (
            "*🏆 Huginn Validator Stats*\n"
            f"🆔 *Val ID:* `#{val_data['val_id']}` | 🟢 *Uptime:* `{uptime_pct:.2f}%`\n"
            f"💰 *Rewards:* `{rewards:,.2f} MON`\n"
            f"📈 *Session Earned:* `+{session_earned:,.4f} MON`\n"
            f"💎 *Stake:* `{stake:,.2f} MON`\n"
            f"📉 *API Timeouts:* `{api_timeouts}` blocks\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
        )
    else:
        val_section = "*🏆 Validator Stats*\n⚠️ _Awaiting Huginn API Data_\n━━━━━━━━━━━━━━━━━━━━━\n"

    gas_formatted = f"{gas_sec / 1_000_000:.1f}M" if gas_sec > 0 else "0"
    nvme_section = f"{nvme_str}\n" if nvme_str else ""
    block_time_display = f"{block_time_ms:.0f} ms" if block_time_ms > 0 else "Calculating..."

    msg = (
        f"🛡️ *{VALIDATOR_MONIKER} | MONAD MAINNET WATCHDOG*\n"
        f"📅 `{now}` | 🏷️ `{infra['version']}`\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "*⛓️ Blockchain & Node*\n"
        f"🧱 *Local Block:* `{local_height}`\n"
        f"⏱️ *Block Time:* `{block_time_display}`\n"
        f"⚡ *Current TPS:* `{tps}`\n"
        f"🔥 *Gas/Sec:* `{gas_formatted}` | 💸 *Base Fee:* `{base_fee:.2f} gwei`\n"
        f"🔄 *Sync Status:* {sync_emoji} `{sync_status}`\n"
        f"🎯 *Epoch:* `{api_epoch}` | 🔁 *Round:* `{rnd}`\n"
        f"✍️ *Node Status:* {val_status}\n"
        f"🔧 *Services:* {svc_summary}\n"
        f"🔐 *Net/Metrics:* {udp_summary} | {prom_summary}\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        + val_section
        + "*🖥️ Server Health*\n"
        f"🧠 *CPU:* `{cpu}%` | 💾 *RAM:* `{ram}%`\n"
        f"🌡️ *Temp (Gen):* `{temp_str}`\n"
        + nvme_section
        + f"💽 *OS Disk:* `{disk_str}`\n"
        f"⚙️ *Disk I/O:* `{disk_io_str}`\n"
        f"🗄️ *TrieDB:* `{triedb_str}`\n"
        f"⏳ *Bot Uptime:* `{uptime}`\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "🤖 _Commands: /status | /services | /help_"
    )
    return msg


def heartbeat_sender():
    if not _is_configured(WATCHDOG_SERVER_IP) or "http" not in WATCHDOG_SERVER_IP:
        return
    print("💓 [INFO] Heartbeat Ping Thread started...")
    url = f"{WATCHDOG_SERVER_IP.rstrip('/')}/ping"
    headers = {"X-Heartbeat-Token": HEARTBEAT_SECRET} if HEARTBEAT_SECRET else {}
    while True:
        try:
            requests.post(url, headers=headers, timeout=4)
        except requests.RequestException:
            pass
        time.sleep(15)


def monitor_logs():
    global missed_block_counter
    print("🥷 [INFO] Ninja Log Reader started...")
    while True:
        try:
            process = subprocess.Popen(
                ["journalctl", "-u", "monad-bft", "-f", "-n", "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if not process.stdout:
                time.sleep(5)
                continue
            for line in process.stdout:
                line_lower = line.lower()
                if "consensus timeout" in line_lower or "failed to propose" in line_lower or "missed block" in line_lower:
                    missed_block_counter += 1
                elif "sending vote" in line_lower or "committed state" in line_lower:
                    missed_block_counter = 0
        except Exception as e:
            print(f"⚠️ [LOG READER ERROR] {e}")
        time.sleep(5)


def telegram_poller():
    if not _is_configured(TELEGRAM_BOT_TOKEN):
        return
    print("🤖 [INFO] Telegram Poller Listener Thread started...")
    last_update_id = None

    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            params = {"timeout": 5}
            if last_update_id:
                params["offset"] = last_update_id + 1

            response = requests.get(url, params=params, timeout=8)
            if response.status_code != 200:
                time.sleep(2)
                continue

            data = response.json()
            if not data.get("ok"):
                time.sleep(3)
                continue

            for result in data.get("result", []):
                last_update_id = result["update_id"]
                if "message" in result and "text" in result["message"]:
                    text = result["message"]["text"].strip()
                    chat_id = str(result["message"]["chat"]["id"])

                    # Security: Restrict commands strictly to authorized TELEGRAM_CHAT_ID
                    if _is_configured(TELEGRAM_CHAT_ID) and chat_id != str(TELEGRAM_CHAT_ID):
                        print(f"🚫 [AUTH BLOCKED] Unauthorized chat_id={chat_id}")
                        continue

                    if text == "/start" or text == "/help":
                        send_message(
                            chat_id,
                            "👋 *Monad Watchdog Commands:*\n"
                            "• `/status` — Full blockchain, validator & hardware dashboard\n"
                            "• `/services` — Systemd services, Auth UDP (8001/udp) & Prometheus status\n"
                            "• `/help` — Show this menu",
                        )
                    elif text.startswith("/status"):
                        send_message(chat_id, "🔄 Fetching dashboard...")
                        send_message(chat_id, create_status_message())
                    elif text.startswith("/services"):
                        send_message(chat_id, create_services_message())
        except Exception as e:
            print(f"❌ [POLLER EXCEPTION] {e}")
            time.sleep(2)


def main():
    global missed_block_counter, initial_rewards
    global cached_monad_details, cached_val_api_data, cached_epoch_details, cached_infra_checks

    print("🚀 [INFO] Monad MAINNET Watchdog v2.1 started...")

    cached_infra_checks = refresh_infra_checks()
    init_data = get_validator_api_details()
    if init_data and init_data.get("rewards"):
        initial_rewards = init_data["rewards"]

    threading.Thread(target=monitor_logs, daemon=True).start()
    threading.Thread(target=telegram_poller, daemon=True).start()
    threading.Thread(target=heartbeat_sender, daemon=True).start()

    last_height = 0
    stuck_counter = 0
    last_report_time = time.time()
    last_hardware_alert_time = 0.0
    last_tps_alert_time = 0.0
    last_gas_alert_time = 0.0
    last_fee_alert_time = 0.0
    last_api_lag_alert_time = 0.0
    last_jailed_alert_time = 0.0

    tps_breach_streak = 0
    gas_breach_streak = 0
    fee_breach_streak = 0

    last_monad_status_time = 0.0
    last_api_fetch_time = 0.0
    last_infra_check_time = time.time()
    api_down_alerted = False
    down_services_alerted = set()
    last_stake = init_data.get("stake") if init_data else None

    try:
        while True:
            current_height, current_tps, current_gas_sec, current_base_fee, _ = get_eth_block_details()
            cpu, ram, disk_percent, _, _, _, nvme_str = get_system_health()
            now_time = time.time()

            if now_time - last_monad_status_time > 30:
                cached_monad_details = get_monad_status_details()
                last_monad_status_time = now_time

            if now_time - last_api_fetch_time > 30:
                cached_val_api_data = get_validator_api_details()
                cached_epoch_details = get_epoch_details()
                last_api_fetch_time = now_time

            if now_time - last_infra_check_time > 30:
                cached_infra_checks = refresh_infra_checks()
                last_infra_check_time = now_time

                # Alert on core service failures / recoveries
                for svc, st in cached_infra_checks["services"].items():
                    if st != "active" and st != "unknown":
                        if svc not in down_services_alerted:
                            send_alert(f"🚨 *SERVICE DOWN ALERT* 🚨\nService `{svc}` status: `{st}`!")
                            down_services_alerted.add(svc)
                    elif st == "active" and svc in down_services_alerted:
                        send_alert(f"✅ *SERVICE RECOVERED:* `{svc}` is active again.")
                        down_services_alerted.discard(svc)

            triedb_percent = cached_monad_details.get("triedb_percent")
            val_api_data = cached_val_api_data

            if _is_configured(VALIDATOR_ADDRESS):
                if val_api_data is None:
                    if not api_down_alerted:
                        send_alert("⚠️ *API SILENCE WARNING* ⚠️\nHuginn API is unreachable!")
                        api_down_alerted = True
                else:
                    if api_down_alerted:
                        send_alert("✅ Huginn API connection restored.")
                        api_down_alerted = False

                    if current_height is not None and val_api_data.get("api_block_height") is not None:
                        lag = current_height - val_api_data["api_block_height"]
                        if lag > API_LAG_THRESHOLD and (now_time - last_api_lag_alert_time > 3600):
                            send_alert(f"⏳ *HUGINN API LAG WARNING* ⏳\nHuginn API is lagging `{lag:,}` blocks behind!")
                            last_api_lag_alert_time = now_time

                    if "stake" in val_api_data:
                        current_stake = val_api_data["stake"]
                        if last_stake is not None:
                            if current_stake < last_stake:
                                dropped = last_stake - current_stake
                                send_alert(
                                    f"⚠️ *STAKE DROP ALERT* ⚠️\n`{dropped:,.2f} MON` was unstaked!\nCurrent Stake: `{current_stake:,.2f} MON`"
                                )
                            elif current_stake > last_stake:
                                gained = current_stake - last_stake
                                send_alert(
                                    f"🎉 *STAKE INCREASE ALERT* 🎉\n`{gained:,.2f} MON` was delegated!\nCurrent Stake: `{current_stake:,.2f} MON`"
                                )
                        last_stake = current_stake

            if val_api_data and val_api_data.get("is_jailed") and (now_time - last_jailed_alert_time > ALERT_COOLDOWN_SECONDS):
                send_alert("🚨 *CRITICAL ALERT* 🚨\n\nYour validator has been *JAILED*!")
                last_jailed_alert_time = now_time

            if missed_block_counter >= ALERT_TIMEOUT_THRESHOLD:
                send_alert(f"🚨 *VALIDATOR ALERT* 🚨\nMissed `{missed_block_counter}` consecutive blocks locally!")
                missed_block_counter = 0

            if now_time - last_hardware_alert_time > ALERT_COOLDOWN_SECONDS:
                alert_msg = ""
                if cpu > ALERT_CPU_THRESHOLD:
                    alert_msg += f"⚠️ *HIGH CPU:* `{cpu}%`\n"
                if ram > ALERT_RAM_THRESHOLD:
                    alert_msg += f"⚠️ *HIGH RAM:* `{ram}%`\n"
                if disk_percent > ALERT_DISK_THRESHOLD:
                    alert_msg += f"💽 *OS DISK:* `{disk_percent}%`\n"
                if triedb_percent is not None and triedb_percent > ALERT_DISK_THRESHOLD:
                    alert_msg += f"🗄️ *TRIEDB:* `{triedb_percent}%`\n"
                if "🔴" in nvme_str:
                    alert_msg += "🔥 *NVME WEAR CRITICAL!* A drive has exceeded 100% wear! 💣\n"

                if alert_msg:
                    send_alert(f"🚨 *SYSTEM RESOURCE WARNING* 🚨\n\n{alert_msg}")
                    last_hardware_alert_time = now_time

            gas_breach_streak = gas_breach_streak + 1 if current_gas_sec >= ALERT_GAS_SEC_THRESHOLD else 0
            if gas_breach_streak >= SUSTAINED_BREACH_COUNT and (now_time - last_gas_alert_time > ALERT_COOLDOWN_SECONDS):
                send_alert(f"🔥 *HEAVY EXECUTION ALERT* 🔥\nNetwork burning `{current_gas_sec / 1_000_000:.1f}M` Gas/sec!")
                last_gas_alert_time = now_time
                gas_breach_streak = 0

            fee_breach_streak = fee_breach_streak + 1 if current_base_fee >= ALERT_BASE_FEE_THRESHOLD else 0
            if fee_breach_streak >= SUSTAINED_BREACH_COUNT and (now_time - last_fee_alert_time > ALERT_COOLDOWN_SECONDS):
                send_alert(f"💸 *BASE FEE SPIKE DETECTED* 💸\nFees skyrocketed to `{current_base_fee:.2f} gwei`!")
                last_fee_alert_time = now_time
                fee_breach_streak = 0

            tps_breach_streak = tps_breach_streak + 1 if current_tps >= ALERT_TPS_THRESHOLD else 0
            if tps_breach_streak >= SUSTAINED_BREACH_COUNT and (now_time - last_tps_alert_time > ALERT_COOLDOWN_SECONDS):
                send_alert(f"🚀 *HIGH TPS ALERT* 🚀\nNetwork reached estimated `{current_tps}` TPS!")
                last_tps_alert_time = now_time
                tps_breach_streak = 0

            if current_height is not None:
                if current_height != last_height:
                    stuck_counter = 0
                else:
                    stuck_counter += 1

                if stuck_counter >= 90:
                    send_alert(f"🛑 *ALERT: Node STUCK!*\nBlock: `{current_height}`\nNo new blocks for 3 minutes!")
                    stuck_counter = 0

                if now_time - last_report_time > AUTO_REPORT_INTERVAL:
                    msg = create_status_message()
                    send_message(TELEGRAM_CHAT_ID, "⏰ *AUTOMATIC REPORT*\n\n" + msg)
                    last_report_time = now_time

                last_height = current_height

            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        print("\n🛑 [INFO] Watchdog stopped by user.")


if __name__ == "__main__":
    main()
