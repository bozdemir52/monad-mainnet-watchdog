# 🛡️ Monad Mainnet Node Watchdog (v2.1)

A lightweight, self-hosted, all-in-one monitoring and alerting bot for Monad Node & Validator Operators (`v0.17.1+`, Auth UDP & MIP-8 ready).

## ✨ What's New in v2.1
* **Clean `config.py` Integration:** `monitor.py` now automatically loads `config.py` so `git pull` never overwrites your tokens or settings.
* **Systemd Service Watchdog:** Monitors `monad-bft`, `monad-execution`, and `monad-rpc` every 30s with instant down/recovery alerts.
* **Authenticated UDP (`8001/udp`) & Prometheus (`:8889`) Checks:** Verifies Auth UDP port binding and Prometheus metrics endpoint health directly in `/status` and `/services`.
* **Discord + Telegram Unified Alerts:** Alerts are pushed simultaneously to Telegram and Discord (if webhook configured).
* **Telegram Command Security:** Commands (`/status`, `/services`, `/help`) are strictly restricted to your authorized `TELEGRAM_CHAT_ID`.
* **Sustained Breach Filtering:** Requires consecutive threshold breaches before firing TPS, Gas/sec, or Base Fee alerts to eliminate transient noise.
* **Upgraded Heartbeat Server:** Supports both `GET` and `POST`, optional `X-Heartbeat-Token` auth, `/health` endpoint, and graceful error handling.

## 🚀 Installation & Usage

### 1. Clone the Repository
```bash
git clone https://github.com/bozdemir52/monad-mainnet-watchdog.git
cd monad-mainnet-watchdog
```

### 2. Install Requirements
```bash
pip3 install requests psutil
```

### 3. Configure
```bash
cp config.py.example config.py
nano config.py
```

### 4. Run in Background (`screen`)
```bash
screen -S watchdog
python3 monitor.py
```
Detach without stopping: press `Ctrl + A`, then `D`. Re-attach anytime with `screen -r watchdog`.

## 🤖 Telegram Commands
* `/status` — Full blockchain, validator, service, Auth UDP, Prometheus, NVMe & TrieDB dashboard
* `/services` — Quick check of `monad-bft`, `monad-execution`, `monad-rpc`, `8001/udp`, and `:8889`
* `/help` — Show available commands

## 🛡️ Optional: Heartbeat Server (Dead-Man's Switch)
Run `heartbeat_server.py` on a separate cheap VPS to get alerted within 3 minutes if your main server loses power or internet:

```bash
pip3 install flask requests
nano heartbeat_server.py   # Set TELEGRAM / DISCORD credentials (and optional HEARTBEAT_SECRET)
screen -S heartbeat
python3 heartbeat_server.py
```
Then set `WATCHDOG_SERVER_IP = "http://<SECONDARY_VPS_IP>:5000"` in your main node's `config.py`.
