#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# wallet-rpc-init.sh
# Initialise the coordinator wallet on first run.
# Run this ONCE before starting the wallet_rpc Docker container.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

WALLET_DIR="${WALLET_DIR:-/home/monero/wallet}"
WALLET_NAME="coordinator"
WALLET_FILE="${WALLET_DIR}/${WALLET_NAME}"
DAEMON_ADDRESS="${DAEMON_ADDRESS:-127.0.0.1:18081}"
WALLET_PASSWORD="${XMR_WALLET_PASSWORD:-wallet_password_change_me}"

mkdir -p "${WALLET_DIR}"

if [ -f "${WALLET_FILE}" ]; then
    echo "[INFO] Coordinator wallet already exists at ${WALLET_FILE}"
    echo "[INFO] Skipping creation. Delete wallet files to recreate."
    exit 0
fi

echo "[INFO] Creating new coordinator wallet: ${WALLET_FILE}"
echo "[WARN] BACK UP THE SEED PHRASE securely before putting funds in!"
echo ""

# monero-wallet-cli will create the wallet, print the seed, and exit
# We use --generate-new-wallet for non-interactive creation
monero-wallet-cli \
    --generate-new-wallet "${WALLET_FILE}" \
    --password "${WALLET_PASSWORD}" \
    --daemon-address "${DAEMON_ADDRESS}" \
    --log-level 1 \
    --command "seed" \
    2>&1 | tee "${WALLET_DIR}/wallet_creation.log"

echo ""
echo "═══════════════════════════════════════════════════════════════"
echo "  IMPORTANT: The 25-word seed phrase above is your MASTER KEY. "
echo "  Write it down and store it in cold storage IMMEDIATELY.       "
echo "  Anyone with this seed can steal all coordinator funds.        "
echo "═══════════════════════════════════════════════════════════════"
echo ""
echo "[INFO] Wallet created at ${WALLET_FILE}"
echo "[INFO] Now start the wallet-rpc container."
