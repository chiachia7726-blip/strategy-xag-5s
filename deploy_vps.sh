#!/usr/bin/env bash
# 1-Click Ubuntu/Debian VPS Deployment Script for XAG-5S-Silver (1,000 U Paper Trading Bot)
# Zero external pip dependencies required (pure Python 3 stdlib)!
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(whoami)}"
PYTHON_BIN="$(command -v python3)"

echo "============================================================"
echo "  【白銀・XAG-5S】5-Engine + 兩段式回踩 — 模擬盤 VPS 一鍵部署"
echo "  Dir    : ${INSTALL_DIR}"
echo "  User   : ${RUN_USER}"
echo "  Python : $(${PYTHON_BIN} --version)"
echo "============================================================"

echo "[1/3] Preparing directories & .env..."
mkdir -p "${INSTALL_DIR}/data" "${INSTALL_DIR}/logs"
if [[ ! -f "${INSTALL_DIR}/.env" ]]; then
  cp "${INSTALL_DIR}/.env.example" "${INSTALL_DIR}/.env"
  echo "  -> Created ${INSTALL_DIR}/.env (之後貼上 XAG5S_DISCORD_WEBHOOK_URL 即可推播)"
fi
chmod +x "${INSTALL_DIR}/bot_daemon.py" "${INSTALL_DIR}/market_fetcher.py" "${INSTALL_DIR}/strategy_engine.py" "${INSTALL_DIR}/discord_notifier.py"

echo "[2/3] Running live Bitget XAGUSDT smoke test..."
"${PYTHON_BIN}" -u "${INSTALL_DIR}/bot_daemon.py" --once

echo "[3/3] Generating systemd unit file..."
SERVICE_FILE="${INSTALL_DIR}/xag-5s-bot.service"
sed \
  -e "s|__USER__|${RUN_USER}|g" \
  -e "s|__INSTALL_DIR__|${INSTALL_DIR}|g" \
  -e "s|__PYTHON_BIN__|${PYTHON_BIN}|g" \
  "${INSTALL_DIR}/xag-5s-bot.service.template" > "${SERVICE_FILE}"

echo ""
echo "============================================================"
echo "  Smoke Test PASSED! 接下來執行以下步驟即可啟動 24H 模擬盤："
echo "============================================================"
echo "  1. 編輯 .env 貼上白銀專屬 Discord Webhook："
echo "     nano ${INSTALL_DIR}/.env"
echo ""
echo "  2. 測試 Discord 推播卡片："
echo "     python3 -u ${INSTALL_DIR}/bot_daemon.py --test-discord"
echo ""
echo "  3. 啟用 systemd 24 小時常駐："
echo "     sudo cp ${SERVICE_FILE} /etc/systemd/system/xag-5s-bot.service"
echo "     sudo systemctl daemon-reload"
echo "     sudo systemctl enable --now xag-5s-bot"
echo "     sudo systemctl status xag-5s-bot"
echo ""
echo "  常用指令："
echo "     即時日誌：tail -f ${INSTALL_DIR}/logs/bot.log"
echo "     查看帳況：python3 ${INSTALL_DIR}/bot_daemon.py --status"
echo "     交易明細：${INSTALL_DIR}/data/trades.csv"
echo "============================================================"
