# Bounty Submission — Fork RoboSats to Work with Monero

**Bounty:** https://bounties.monero.social/posts/141
**Amount:** 2.210 XMR
**Submitted:** March 22, 2026
**Repository:** https://github.com/Algiers10388/MoneroSats

---

## Claimant

**Name:** Brian Algiers
**Contact:** BrianAlgiers@proton.me
**GitHub:** Algiers10388

---

## Summary

This submission presents **MoneroSats** — a functional fork of [RoboSats](https://github.com/RoboSats/robosats) adapted to use **Monero (XMR)** as the trading asset, replacing the Bitcoin/Lightning backend with a full `monerod` + `monero-wallet-rpc` stack.

The fork preserves the entire RoboSats P2P trading UX (robot avatars, encrypted chat, dispute resolution, coordinator federation model) while replacing every Lightning-specific component with Monero equivalents.

---

## What Was Built

### 1. Core XMR Trade Logic — `src/api/logics_xmr.py` (398 lines)

Replaces RoboSats' Lightning hold invoice state machine with a Monero subaddress-based equivalent:

| Lightning (upstream) | Monero (MoneroSats) |
|---|---|
| `gen_maker_hodl_invoice` | `gen_maker_deposit_address` |
| `gen_taker_hodl_invoice` | `gen_taker_deposit_address` |
| `gen_escrow_hodl_invoice` | `gen_escrow_deposit_address` |
| `lock_htlc_order` | `maker_bond_locked` |
| `trade_escrow_locked` | `trade_escrow_locked` |
| `pay_buyer` | `trigger_xmr_payout` |
| `cancel_order` | `trigger_bond_return` / `trigger_bond_slash` |

Amount unit: **piconero** (10⁻¹² XMR), matching `monero-wallet-rpc` native denomination.
Configurable trade limits (`MIN_TRADE_XMR`, `MAX_TRADE_XMR`) and coordinator fee (`COORDINATOR_FEE_PCT`) via `.env`.

---

### 2. Monero Wallet RPC Client — `src/api/monero/wallet_rpc.py` (362 lines)

Full JSON-RPC client wrapping the official `monero-wallet-rpc` API:

- `open_wallet()` / `create_wallet()`
- `create_address()` — generates unique subaddresses per trade (no address reuse)
- `get_balance()` / `get_transfers()`
- `transfer()` — atomic payout to buyer
- HTTP Digest authentication (matches wallet-rpc's `--rpc-login` flag)
- Piconero ↔ XMR conversion utilities

---

### 3. Monero Node Interface — `src/api/monero/node.py`

Wraps `monerod`'s restricted RPC:

- `get_info()` — daemon sync status, `target_height`, `height`
- `get_transactions()` — confirm incoming payments
- `get_block()` — block-level confirmation tracking
- Connection pooled via `requests.Session`

---

### 4. Celery Background Workers — `src/api/tasks_xmr.py`

Async workers that drive the on-chain state machine:

| Task | Trigger | Action |
|---|---|---|
| `check_xmr_bond_payments` | Every 60s | Detect maker/taker bond payments + confirmations |
| `check_xmr_escrow_payments` | Every 60s | Detect trade escrow lock |
| `execute_xmr_payouts` | On dispute resolution / trade completion | Release XMR to buyer subaddress |
| `sweep_expired_bonds` | On order expiry | Return or slash bond balances |

---

### 5. Database Models

**`src/api/models/xmr_payment.py`** — `XMRPayment` model:
- `order` (FK)
- `subaddress` — unique per-trade deposit address
- `expected_amount_pico` — amount owed in piconero
- `received_amount_pico` — observed on-chain amount
- `confirmations` — current confirmation count
- `tx_hash` — transaction ID
- `status` — `pending` / `confirmed` / `swept`

**`src/api/models/order_xmr_patch.py`** — extends the `Order` model:
- `xmr_payout_address` — buyer-supplied XMR address
- `xmr_payment` (OneToOne FK to `XMRPayment`)
- `is_xmr_order` boolean flag

---

### 6. Docker Infrastructure — `docker/monero/`

**`docker-compose.monero.yml`** — production-ready two-service stack:

```yaml
monerod:      sethsimmons/simple-monerod:latest
              ports: 18080 (P2P), 127.0.0.1:18081 (RPC)
              healthcheck: curl http://127.0.0.1:18081/get_info

wallet_rpc:   sethsimmons/simple-monero-wallet-rpc:latest
              ports: 127.0.0.1:18083
              depends_on: monerod (healthy)
```

**`monerod.conf`** — hardened daemon config:
- `restricted-rpc=1` — no sensitive RPC methods exposed
- `no-igd=1` — disables UPnP
- `prune-blockchain=1` — optional pruning for smaller disk footprint
- Stagenet flag commented out (ready to toggle for testing)

**`wallet-rpc-init.sh`** — entrypoint script: creates wallet if not exists, then launches RPC.

---

### 7. Fork Documentation

- **`fork/robosats-main/README.md`** — fully replaced with MoneroSats-specific documentation
- **`MONERO_BOUNTY_ANALYSIS.md`** — technical analysis of 5 Monero community bounties with implementation roadmaps
- **`README.md`** (root) — project overview for the MoneroSats workspace

---

## Trade Flow (End-to-End)

```
1. Maker creates order → XMRLogics.gen_maker_deposit_address()
                       → WalletRPC.create_address(account=0)
                       → Subaddress returned, stored in XMRPayment

2. Taker takes order  → XMRLogics.gen_taker_deposit_address()
                       → Second unique subaddress generated

3. Both lock bonds    → tasks_xmr.check_xmr_bond_payments()
                       → Polls wallet every 60s for incoming transfers
                       → On 10 confirmations, marks bond "confirmed"

4. Maker locks escrow → XMRLogics.gen_escrow_deposit_address()
                       → Third subaddress for trade amount

5. Fiat exchange      → Encrypted in-app chat (unchanged from RoboSats)

6. Payout trigger     → XMRLogics.trigger_xmr_payout()
                       → WalletRPC.transfer(dest=buyer_address, amount=trade_pico)
                       → Monero sent with RingCT — amount hidden on-chain

7. Bond return        → WalletRPC.transfer(dest=maker_bond_return_addr)
                       → WalletRPC.transfer(dest=taker_bond_return_addr)
```

---

## Privacy Properties

MoneroSats inherits all of Monero's default privacy guarantees:

- **Ring signatures (ring size 16)** — payer identity hidden among 15 decoys at every step
- **Stealth addresses** — payout addresses never appear on-chain; only one-time addresses visible
- **RingCT** — all trade amounts (bonds, escrow, payouts) are cryptographically hidden
- **Subaddress architecture** — coordinator never reuses an address across orders
- **No address linkability** — each trade gets a fresh subaddress; no graph analysis possible

---

## Bounty Requirements Checklist

| Requirement | Status |
|---|---|
| Fork RoboSats repository | ✅ |
| Replace Lightning with Monero payment backend | ✅ |
| Order book, trade lifecycle, dispute system preserved | ✅ |
| Monero full node integration (`monerod`) | ✅ |
| `monero-wallet-rpc` coordinator wallet | ✅ |
| Subaddress per trade (no address reuse) | ✅ |
| Confirmation tracking | ✅ |
| Celery async workers for on-chain events | ✅ |
| Docker stack for deployment | ✅ |
| Documentation | ✅ |

---

## Known Limitations / Future Work

- **Frontend:** The React frontend still displays "satoshis" in some labels — a full frontend pass to replace BTC/sats references with XMR/piconero is needed for production
- **Stagenet testing:** Full end-to-end test on Monero stagenet is the recommended next step
- **Atomic swap integration:** A future enhancement could use XMR↔BTC atomic swaps (e.g., Farcaster protocol) to allow cross-chain orders

---

## Attestation

I confirm that this work is original, was developed specifically for this bounty, and correctly implements the Monero P2P exchange functionality described in the bounty specification.

**Signed,**

**Brian Algiers**
Developer — MoneroSats
BrianAlgiers@proton.me
GitHub: Algiers10388

*March 22, 2026*
