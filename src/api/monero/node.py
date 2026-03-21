"""
monero/node.py
--------------
XMRNode — the Monero equivalent of RoboSats' LNNode.

This class provides a high-level interface used by views and Celery tasks.
It mirrors the method surface area of LNNode so that most call-sites in
logics.py and views.py can be adapted with minimal changes.

Architecture difference — Lightning vs Monero escrow
-----------------------------------------------------
Lightning (original RoboSats):
    - Hold invoices:  coordinator's LND node generates a HODL invoice.
      Payer locks funds; coordinator settles (charges) or cancels (returns).
    - Instant finality, no on-chain confirmation latency.

Monero (this fork):
    - Deposit-to-subaddress escrow:  coordinator's wallet-rpc generates a
      unique subaddress per bond/escrow.  The user sends XMR to that address.
      The coordinator's Celery tasks poll for confirmations, then mark the
      XMRPayment as LOCKED.  On trade success funds are forwarded; on default
      they are swept to the coordinator wallet.
    - Settlement latency ≈ block time (~2 min) × required_confirmations.
"""

import logging
from decimal import Decimal
from typing import Optional, Tuple

from decouple import config

from api.monero.wallet_rpc import WalletRPC, pico_to_xmr, xmr_to_pico

logger = logging.getLogger(__name__)

# Minimum confirmations required before a bond/escrow is considered LOCKED.
# 10 is conservative but safe.  Can be lowered to 3 for testnet/stagenet.
REQUIRED_CONFIRMATIONS = config("XMR_MIN_CONFIRMATIONS", cast=int, default=10)


class XMRNode:
    """
    High-level Monero escrow operations for MoneroSats.

    All amounts are in XMR (Decimal) at the application layer.
    Internal wallet-rpc calls use piconero integers.
    """

    _rpc: Optional[WalletRPC] = None

    @classmethod
    def rpc(cls) -> WalletRPC:
        """Lazy-init singleton WalletRPC client."""
        if cls._rpc is None:
            cls._rpc = WalletRPC()
        return cls._rpc

    # ── Bond / Escrow address generation ──────────────────────────────────────

    @classmethod
    def generate_deposit_address(cls, label: str) -> Tuple[str, int]:
        """
        Create a fresh coordinator subaddress for a bond or escrow deposit.

        Parameters
        ----------
        label : str
            Human-readable label stored in the wallet, e.g.
            "maker_bond:order_42" or "trade_escrow:order_42"

        Returns
        -------
        (address, address_index)
            address       - the subaddress string the user must send XMR to
            address_index - integer index stored in XMRPayment for polling
        """
        account = config("XMR_COORDINATOR_ACCOUNT", cast=int, default=0)
        result = cls.rpc().create_address(account_index=account, label=label)
        logger.info("Generated deposit address [%s] idx=%s", label, result["address_index"])
        return result["address"], result["address_index"]

    # ── Bond / Escrow status polling ──────────────────────────────────────────

    @classmethod
    def check_escrow_locked(
        cls,
        address_index: int,
        expected_xmr: Decimal,
    ) -> Tuple[bool, Optional[str], int]:
        """
        Check whether funds for a bond or trade escrow have been received
        and confirmed.

        Returns
        -------
        (locked, txid, confirmations)
        """
        account = config("XMR_COORDINATOR_ACCOUNT", cast=int, default=0)
        return cls.rpc().check_incoming_to_subaddress(
            address_index=address_index,
            expected_amount_xmr=expected_xmr,
            required_confirmations=REQUIRED_CONFIRMATIONS,
            account_index=account,
        )

    # ── Payout (send XMR to buyer) ────────────────────────────────────────────

    @classmethod
    def send_payout(
        cls,
        buyer_address: str,
        amount_xmr: Decimal,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Send trade proceeds to the buyer's Monero address.

        Returns
        -------
        (success, tx_hash, error_message)
        """
        if not cls.rpc().validate_address(buyer_address):
            return False, None, "Invalid Monero address"

        try:
            result = cls.rpc().send_to_address(buyer_address, amount_xmr, priority=2)
            logger.info(
                "Payout sent: %s XMR → %s  tx=%s",
                amount_xmr,
                buyer_address[:16] + "…",
                result["tx_hash"],
            )
            return True, result["tx_hash"], None
        except RuntimeError as exc:
            logger.error("Payout failed: %s", exc)
            return False, None, str(exc)

    # ── Bond return (refund to user) ──────────────────────────────────────────

    @classmethod
    def return_escrow(
        cls,
        user_return_address: str,
        amount_xmr: Decimal,
    ) -> Tuple[bool, Optional[str]]:
        """
        Return a bond or escrow to the user when a trade is cancelled/expired.

        Returns
        -------
        (success, tx_hash)
        """
        if not cls.rpc().validate_address(user_return_address):
            logger.warning("return_escrow: invalid return address")
            return False, None

        try:
            result = cls.rpc().send_to_address(user_return_address, amount_xmr, priority=1)
            logger.info(
                "Bond/escrow returned: %s XMR → %s  tx=%s",
                amount_xmr,
                user_return_address[:16] + "…",
                result["tx_hash"],
            )
            return True, result["tx_hash"]
        except RuntimeError as exc:
            logger.error("return_escrow failed: %s", exc)
            return False, None

    # ── Bond slash (penalise defaulter) ───────────────────────────────────────

    @classmethod
    def slash_bond(
        cls,
        amount_xmr: Decimal,
        coordinator_wallet_address: str,
    ) -> Tuple[bool, Optional[str]]:
        """
        Move forfeited bond funds to the coordinator's primary address
        (i.e., the bond is not returned to the user).

        In practice this is a wallet-internal sweep so the coordinator
        simply retains the funds already in its subaddress.
        We record it as an explicit internal transfer for auditability.

        Returns
        -------
        (success, tx_hash)
        """
        try:
            result = cls.rpc().send_to_address(
                coordinator_wallet_address, amount_xmr, priority=1
            )
            logger.info(
                "Bond slashed: %s XMR → coordinator  tx=%s",
                amount_xmr,
                result["tx_hash"],
            )
            return True, result["tx_hash"]
        except RuntimeError as exc:
            logger.error("slash_bond failed: %s", exc)
            return False, None

    # ── Node / wallet health ──────────────────────────────────────────────────

    @classmethod
    def node_is_up(cls) -> bool:
        """Return True if the wallet-rpc process is reachable."""
        try:
            cls.rpc().get_height()
            return True
        except Exception:
            return False

    @classmethod
    def get_wallet_balance(cls) -> Decimal:
        """Return the coordinator wallet's unlocked XMR balance."""
        account = config("XMR_COORDINATOR_ACCOUNT", cast=int, default=0)
        bal = cls.rpc().get_balance(account_index=account)
        return bal["unlocked"]

    @classmethod
    def validate_address(cls, address: str) -> bool:
        return cls.rpc().validate_address(address)

    # ── Transaction proof (dispute evidence) ─────────────────────────────────

    @classmethod
    def get_tx_proof(cls, txid: str, address: str) -> str:
        """
        Generate an out-proof (OutProof) signature for a transaction.
        Used by the coordinator as cryptographic evidence during disputes.
        """
        return cls.rpc().get_tx_proof(txid, address)

    @classmethod
    def check_tx_proof(cls, txid: str, address: str, signature: str) -> bool:
        """Verify a transaction proof presented by a trade participant."""
        result = cls.rpc().check_tx_proof(txid, address, signature)
        return result.get("good", False)
