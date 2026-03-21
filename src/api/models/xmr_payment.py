"""
models/xmr_payment.py
---------------------
XMRPayment — the Monero equivalent of LNPayment.

Escrow flow overview
--------------------
1. Coordinator calls XMRNode.generate_deposit_address() → new subaddress
2. XMRPayment is created with status=WAITNG
3. User sends XMR to that subaddress
4. Celery task `follow_xmr_escrow` polls wallet-rpc for incoming funds
5. Once REQUIRED_CONFIRMATIONS reached → status=LOCKED
6. On trade success → coordinator forwards funds to buyer → status=SETLED
7. On cancellation → coordinator returns funds to user → status=RETNED
8. On bond default → coordinator keeps funds → status=SLASHD
"""

from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.template.defaultfilters import truncatechars
from django.utils import timezone


class XMRPayment(models.Model):
    """
    Tracks a single XMR escrow deposit or payout.

    There is one XMRPayment per bond and one per trade escrow.
    The coordinator wallet subaddress is unique per XMRPayment.
    """

    # ── Payment purpose ───────────────────────────────────────────────────────

    class Concepts(models.IntegerChoices):
        MAKEBOND = 0, "Maker bond"
        TAKEBOND = 1, "Taker bond"
        TRESCROW = 2, "Trade escrow"
        PAYBUYER = 3, "Payment to buyer"
        WITHREWA = 4, "Withdraw rewards"

    # ── Lifecycle status ──────────────────────────────────────────────────────

    class Status(models.IntegerChoices):
        # Subaddress generated, waiting for user to send XMR
        WAITNG = 0, "Waiting for deposit"
        # Funds received but not yet fully confirmed
        SEENIN = 1, "Seen in mempool"
        # Required confirmations reached — funds are held by coordinator
        LOCKED = 2, "Locked"
        # Funds forwarded to buyer or returned to user (trade success)
        SETLED = 3, "Settled"
        # Funds returned to user (order cancelled / taker bond returned)
        RETNED = 4, "Returned"
        # Bond forfeited to coordinator (user defaulted)
        SLASHD = 5, "Slashed"
        # Deposit window expired with no funds received
        EXPIRE = 6, "Expired"
        # Payout to buyer succeeded
        SUCCED = 7, "Payout succeeded"
        # Payout to buyer failed (used for retry logic)
        FAILRO = 8, "Payout failed"

    # ── Payment fields ────────────────────────────────────────────────────────

    concept = models.PositiveSmallIntegerField(
        choices=Concepts.choices,
        null=False,
        default=Concepts.MAKEBOND,
    )
    status = models.PositiveSmallIntegerField(
        choices=Status.choices,
        null=False,
        default=Status.WAITNG,
    )

    # Coordinator wallet subaddress the user must deposit to.
    # Unique per payment — used as primary key for lookups.
    deposit_address = models.CharField(
        max_length=106,  # Monero subaddress length
        unique=True,
        null=False,
        db_index=True,
    )

    # Integer index of the subaddress within the coordinator wallet account.
    # Used for wallet-rpc subaddr_indices polling.
    deposit_address_index = models.PositiveIntegerField(
        null=False,
        default=0,
    )

    # Amount the user is expected to deposit (XMR with 12 decimal precision)
    expected_amount = models.DecimalField(
        max_digits=20,
        decimal_places=12,
        null=False,
        validators=[MinValueValidator(Decimal("0.000001"))],
    )

    # Actual amount received (piconero precision)
    received_amount = models.DecimalField(
        max_digits=20,
        decimal_places=12,
        null=True,
        blank=True,
        default=None,
    )

    # Transaction IDs observed (incoming deposit, outgoing payout, return)
    deposit_txid = models.CharField(max_length=64, null=True, blank=True, default=None)
    payout_txid = models.CharField(max_length=64, null=True, blank=True, default=None)
    return_txid = models.CharField(max_length=64, null=True, blank=True, default=None)

    # Blockchain confirmations at last check
    confirmations = models.PositiveIntegerField(default=0)

    # Recipient address (used for PAYBUYER and RETNED payouts)
    payout_address = models.CharField(max_length=106, null=True, blank=True, default=None)

    # Transaction proof (OutProof signature) for dispute evidence
    tx_proof = models.TextField(null=True, blank=True, default=None)

    # Timing
    created_at = models.DateTimeField(default=timezone.now)
    # Window during which the deposit must arrive
    expires_at = models.DateTimeField()
    # When the deposit was first seen in mempool
    seen_at = models.DateTimeField(null=True, blank=True, default=None)
    # When LOCKED status was reached
    locked_at = models.DateTimeField(null=True, blank=True, default=None)
    # Time of last payout routing attempt
    last_routing_time = models.DateTimeField(null=True, blank=True, default=None)

    # Coordinator fee deducted from trade (XMR)
    coordinator_fee = models.DecimalField(
        max_digits=20,
        decimal_places=12,
        default=Decimal("0"),
        null=False,
    )

    # Participants
    sender = models.ForeignKey(
        User,
        related_name="xmr_payments_sent",
        on_delete=models.SET_NULL,
        null=True,
        default=None,
    )
    receiver = models.ForeignKey(
        User,
        related_name="xmr_payments_received",
        on_delete=models.SET_NULL,
        null=True,
        default=None,
    )

    # Donated order (for dev-fund tracking)
    order_donated = models.ForeignKey(
        "api.Order",
        related_name="xmr_order_donated",
        null=True,
        on_delete=models.SET_NULL,
        default=None,
        blank=True,
    )

    class Meta:
        verbose_name = "XMR Payment"
        verbose_name_plural = "XMR Payments"

    def __str__(self) -> str:
        addr_short = truncatechars(self.deposit_address, 12)
        concept = self.Concepts(self.concept).label
        status = self.Status(self.status).label
        return f"XMR-{addr_short}: {concept} - {status}"

    # ── Convenience properties ────────────────────────────────────────────────

    @property
    def is_locked(self) -> bool:
        return self.status == self.Status.LOCKED

    @property
    def is_pending(self) -> bool:
        return self.status in (self.Status.WAITNG, self.Status.SEENIN)

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            self.Status.SETLED,
            self.Status.RETNED,
            self.Status.SLASHD,
            self.Status.EXPIRE,
            self.Status.SUCCED,
            self.Status.FAILRO,
        )

    def update_status(self, new_status: int) -> None:
        self.status = new_status
        if new_status == self.Status.SEENIN and self.seen_at is None:
            self.seen_at = timezone.now()
        if new_status == self.Status.LOCKED and self.locked_at is None:
            self.locked_at = timezone.now()
        self.save()


# ─────────────────────────────────────────────────────────────────────────────
# Patch Order model FK fields
# ─────────────────────────────────────────────────────────────────────────────
# In the forked Order model (api/models/order.py), replace:
#
#   maker_bond = models.OneToOneField("api.LNPayment", ...)
#   taker_bond = models.OneToOneField("api.LNPayment", ...)
#   trade_escrow = models.OneToOneField("api.LNPayment", ...)
#   payout = models.OneToOneField("api.LNPayment", ...)
#
# With:
#
#   maker_bond = models.OneToOneField("api.XMRPayment",
#       related_name="order_made", on_delete=models.SET_NULL,
#       null=True, default=None, blank=True)
#   taker_bond = models.OneToOneField("api.XMRPayment",
#       related_name="order_taken", on_delete=models.SET_NULL,
#       null=True, default=None, blank=True)
#   trade_escrow = models.OneToOneField("api.XMRPayment",
#       related_name="order_escrow", on_delete=models.SET_NULL,
#       null=True, default=None, blank=True)
#   payout = models.OneToOneField("api.XMRPayment",
#       related_name="order_paid_XMR", on_delete=models.SET_NULL,
#       null=True, default=None, blank=True)
#
# Also remove the payout_tx / OnchainPayment FK — Monero has no separate
# on-chain layer (XMR is always on-chain).
