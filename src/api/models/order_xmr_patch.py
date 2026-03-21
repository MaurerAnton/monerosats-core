"""
models/order_xmr_patch.py
--------------------------
A drop-in replacement for the Order model's payment FK fields.
Apply this as a mixin or paste into api/models/order.py when forking.

Also contains the Order.Status redefinition for Monero-specific wording
(e.g. "Sending XMR to buyer" instead of "Sending satoshis to buyer").
"""

from django.db import models


# ─────────────────────────────────────────────────────────────────────────────
# Order status — Monero-flavoured labels
# ─────────────────────────────────────────────────────────────────────────────

class XMROrderStatus(models.IntegerChoices):
    WFB = 0,  "Waiting for maker bond"
    PUB = 1,  "Public"
    PAU = 2,  "Paused"
    TAK = 3,  "Waiting for taker bond"
    UCA = 4,  "Cancelled"
    EXP = 5,  "Expired"
    WF2 = 6,  "Waiting for trade escrow and buyer address"
    WFE = 7,  "Waiting only for seller trade escrow"
    WFI = 8,  "Waiting only for buyer address"
    CHA = 9,  "Sending fiat - In chatroom"
    FSE = 10, "Fiat sent - In chatroom"
    DIS = 11, "In dispute"
    CCA = 12, "Collaboratively cancelled"
    PAY = 13, "Sending XMR to buyer"          # was "Sending satoshis to buyer"
    SUC = 14, "Successful trade"
    FAI = 15, "Failed XMR routing"            # was "Failed lightning network routing"
    WFR = 16, "Wait for dispute resolution"
    MLD = 17, "Maker lost dispute"
    TLD = 18, "Taker lost dispute"


# ─────────────────────────────────────────────────────────────────────────────
# Mixin: paste these fields into the Order class
# ─────────────────────────────────────────────────────────────────────────────

class OrderXMRPaymentFieldsMixin:
    """
    Replace the Lightning FK fields in Order with XMR equivalents.
    (Not a real mixin Django model — use as a reference patch.)

    In the forked order.py, replace the LNPayment FK block with:

        # XMR bonds and escrow
        maker_bond = models.OneToOneField(
            "api.XMRPayment",
            related_name="order_made",
            on_delete=models.SET_NULL,
            null=True, default=None, blank=True,
        )
        taker_bond = models.OneToOneField(
            "api.XMRPayment",
            related_name="order_taken",
            on_delete=models.SET_NULL,
            null=True, default=None, blank=True,
        )
        trade_escrow = models.OneToOneField(
            "api.XMRPayment",
            related_name="order_escrow",
            on_delete=models.SET_NULL,
            null=True, default=None, blank=True,
        )
        # Buyer receives XMR to their self-custodied Monero address.
        # No separate on-chain payment model is needed.
        payout_address = models.CharField(
            max_length=106, null=True, blank=True, default=None
        )
        payout = models.OneToOneField(
            "api.XMRPayment",
            related_name="order_paid_XMR",
            on_delete=models.SET_NULL,
            null=True, default=None, blank=True,
        )

    Also update __str__ to say "XMR" instead of "BTC" and update all
    references to `satoshis` → `piconero` or `xmr_amount` as appropriate.
    """
    pass


# ─────────────────────────────────────────────────────────────────────────────
# Settings additions (paste into settings.py or .env)
# ─────────────────────────────────────────────────────────────────────────────

XMR_SETTINGS_REFERENCE = """
# ── MoneroSats coordinator settings ───────────────────────────────────────────

# monero-wallet-rpc endpoint
XMR_WALLET_RPC_URL=http://127.0.0.1:18083/json_rpc
XMR_WALLET_RPC_USER=coordinator
XMR_WALLET_RPC_PASS=change_me_in_production

# Wallet account index used for bond/escrow subaddresses (0 = primary)
XMR_COORDINATOR_ACCOUNT=0

# Trade size limits (XMR)
MIN_TRADE_XMR=0.01
MAX_TRADE_XMR=10.0
MIN_BOND_PERCENT=2
MAX_BOND_PERCENT=15
DEFAULT_BOND_PERCENT=3

# Confirmations required before a deposit is considered LOCKED
XMR_MIN_CONFIRMATIONS=10     # mainnet
# XMR_MIN_CONFIRMATIONS=3   # stagenet / testnet

# How often Celery polls for deposit confirmations (seconds)
XMR_POLL_INTERVAL=30

# Network: mainnet | stagenet | testnet
XMR_NETWORK=mainnet

# Coordinator's primary receive address (for slashed bonds)
XMR_COORDINATOR_ADDRESS=<your_primary_address_here>

# Dev fund (percent of coordinator proceeds donated to MoneroSats OSS)
DEVFUND=0.1
DEVFUND_ADDRESS=<monero_devfund_address>
"""
