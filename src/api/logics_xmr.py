"""
logics_xmr.py
-------------
XMRLogics — Monero-adapted order state machine.

This replaces the Lightning-specific methods in api/logics.py:

    LN method                   → XMR equivalent
    ─────────────────────────   ─────────────────────────────────────────
    gen_maker_hodl_invoice      → gen_maker_deposit_address
    gen_taker_hodl_invoice      → gen_taker_deposit_address
    gen_escrow_hodl_invoice     → gen_escrow_deposit_address
    lock_htlc_order             → maker_bond_locked
    taker_htlc_order            → taker_bond_locked
    trade_escrow_locked         → trade_escrow_locked
    pay_buyer                   → trigger_xmr_payout
    cancel_order / return bond  → trigger_bond_return / trigger_bond_slash
"""

import logging
from decimal import Decimal

from decouple import config
from django.utils import timezone

logger = logging.getLogger(__name__)

# Trade size settings (read from .env)
MIN_TRADE_XMR = Decimal(config("MIN_TRADE_XMR", default="0.01"))
MAX_TRADE_XMR = Decimal(config("MAX_TRADE_XMR", default="10.0"))
COORDINATOR_FEE_PCT = Decimal(config("COORDINATOR_FEE_PCT", default="0.002"))  # 0.2%


class XMRLogics:
    """
    Stateless class containing all XMR order lifecycle logic.

    Methods are called by:
    - API views (when users interact with orders)
    - Celery tasks (when on-chain events are detected)
    """

    # ── Bond generation ────────────────────────────────────────────────────────

    @classmethod
    def gen_maker_deposit_address(cls, order) -> bool:
        """
        Generate a coordinator subaddress for the maker's bond deposit.
        Equivalent to gen_maker_hodl_invoice() in logics.py.

        Called when a new order is created.
        Returns True on success.
        """
        from api.models import XMRPayment
        from api.monero.node import XMRNode

        if order.maker_bond:
            return True  # Already generated

        try:
            bond_xmr = cls._calc_bond_amount(order)
            label = f"maker_bond:order_{order.id}"
            address, addr_index = XMRNode.generate_deposit_address(label)

            expires_at = timezone.now() + timezone.timedelta(
                seconds=config("EXP_MAKER_BOND_INVOICE", cast=int, default=300)
            )

            payment = XMRPayment.objects.create(
                concept=XMRPayment.Concepts.MAKEBOND,
                status=XMRPayment.Status.WAITNG,
                deposit_address=address,
                deposit_address_index=addr_index,
                expected_amount=bond_xmr,
                sender=order.maker,
                expires_at=expires_at,
            )
            order.maker_bond = payment
            order.save(update_fields=["maker_bond"])
            order.log(f"Maker bond deposit address generated: {address[:20]}…")
            return True

        except Exception as exc:
            logger.error("gen_maker_deposit_address failed for order %s: %s", order.id, exc)
            return False

    @classmethod
    def gen_taker_deposit_address(cls, order) -> bool:
        """
        Generate a coordinator subaddress for the taker's bond deposit.
        Equivalent to gen_taker_hodl_invoice() in logics.py.

        Called when a taker takes an order.
        Returns True on success.
        """
        from api.models import XMRPayment
        from api.monero.node import XMRNode

        if order.taker_bond:
            return True

        try:
            bond_xmr = cls._calc_bond_amount(order)
            label = f"taker_bond:order_{order.id}"
            address, addr_index = XMRNode.generate_deposit_address(label)

            expires_at = timezone.now() + timezone.timedelta(
                seconds=config("EXP_TAKER_BOND_INVOICE", cast=int, default=150)
            )

            payment = XMRPayment.objects.create(
                concept=XMRPayment.Concepts.TAKEBOND,
                status=XMRPayment.Status.WAITNG,
                deposit_address=address,
                deposit_address_index=addr_index,
                expected_amount=bond_xmr,
                sender=order.taker,
                expires_at=expires_at,
            )
            order.taker_bond = payment
            order.update_status(order.Status.TAK)
            order.save(update_fields=["taker_bond"])
            order.log(f"Taker bond deposit address generated: {address[:20]}…")
            return True

        except Exception as exc:
            logger.error("gen_taker_deposit_address failed for order %s: %s", order.id, exc)
            return False

    @classmethod
    def gen_escrow_deposit_address(cls, order) -> bool:
        """
        Generate a coordinator subaddress for the seller's trade escrow.
        Equivalent to gen_escrow_hodl_invoice() in logics.py.

        Called after both bonds are locked, for the seller to deposit trade XMR.
        Returns True on success.
        """
        from api.models import XMRPayment, Order
        from api.monero.node import XMRNode

        if order.trade_escrow:
            return True

        try:
            trade_xmr = cls._calc_trade_amount(order)
            label = f"trade_escrow:order_{order.id}"
            address, addr_index = XMRNode.generate_deposit_address(label)

            expires_at = timezone.now() + timezone.timedelta(seconds=order.escrow_duration)

            payment = XMRPayment.objects.create(
                concept=XMRPayment.Concepts.TRESCROW,
                status=XMRPayment.Status.WAITNG,
                deposit_address=address,
                deposit_address_index=addr_index,
                expected_amount=trade_xmr,
                sender=order.seller,
                expires_at=expires_at,
            )
            order.trade_escrow = payment

            # Transition order status to WF2 (waiting for escrow + buyer address)
            if not order.payout_address:
                order.update_status(Order.Status.WF2)
            else:
                order.update_status(Order.Status.WFE)

            order.save(update_fields=["trade_escrow"])
            order.log(f"Trade escrow deposit address generated: {address[:20]}…")
            return True

        except Exception as exc:
            logger.error("gen_escrow_deposit_address for order %s: %s", order.id, exc)
            return False

    # ── State machine transitions (called by Celery tasks) ────────────────────

    @classmethod
    def maker_bond_locked(cls, order) -> None:
        """
        Called when the maker's bond deposit is confirmed on-chain.
        Transitions order from WFB → PUB.
        """
        from api.models import Order
        from api.tasks import send_notification, nostr_send_order_event

        order.update_status(Order.Status.PUB)
        order.log("Maker bond LOCKED → order is now PUBLIC")
        send_notification.delay(order_id=order.id, message="order_published")
        nostr_send_order_event.delay(order_id=order.id)

    @classmethod
    def taker_bond_locked(cls, order) -> None:
        """
        Called when the taker's bond deposit is confirmed.
        Transitions order from TAK → WF2/WFE/WFI and generates escrow address.
        """
        from api.models import Order
        from api.tasks import send_notification

        order.log("Taker bond LOCKED")
        send_notification.delay(order_id=order.id, message="order_taken_confirmed")
        cls.gen_escrow_deposit_address(order)

    @classmethod
    def trade_escrow_locked(cls, order) -> None:
        """
        Called when the seller's trade escrow deposit is confirmed.
        If buyer has also submitted their payout address → CHA (fiat chat begins).
        """
        from api.models import Order
        from api.tasks import send_notification

        if order.payout_address:
            order.update_status(Order.Status.CHA)
            order.log("Trade escrow LOCKED → fiat exchange begins")
            send_notification.delay(order_id=order.id, message="fiat_exchange_starts")
        else:
            order.update_status(Order.Status.WFI)
            order.log("Trade escrow LOCKED → waiting for buyer address")

    # ── Payout (send XMR to buyer) ────────────────────────────────────────────

    @classmethod
    def trigger_xmr_payout(cls, order) -> bool:
        """
        Initiate the XMR payout to the buyer after fiat is confirmed.
        Creates the payout XMRPayment and queues the Celery task.

        Called when buyer confirms fiat received (or by dispute resolution).
        """
        from api.models import XMRPayment, Order
        from api.tasks_xmr import follow_xmr_payout

        buyer = order.buyer
        if not order.payout_address:
            logger.error("trigger_xmr_payout: order %s has no payout_address", order.id)
            return False

        trade_xmr = cls._calc_trade_amount(order)
        coordinator_fee = trade_xmr * COORDINATOR_FEE_PCT
        payout_xmr = trade_xmr - coordinator_fee

        expires_at = timezone.now() + timezone.timedelta(days=2)

        payout = XMRPayment.objects.create(
            concept=XMRPayment.Concepts.PAYBUYER,
            status=XMRPayment.Status.WAITNG,
            deposit_address=order.payout_address,  # reuse field as destination
            deposit_address_index=0,
            expected_amount=payout_xmr,
            coordinator_fee=coordinator_fee,
            payout_address=order.payout_address,
            receiver=buyer,
            expires_at=expires_at,
        )

        order.payout = payout
        order.proceeds = int(coordinator_fee * Decimal("1e12"))  # pico
        order.update_status(Order.Status.PAY)
        order.save(update_fields=["payout", "proceeds"])
        order.log(f"Payout queued: {payout_xmr} XMR → {order.payout_address[:20]}…")

        follow_xmr_payout.delay(xmr_payment_pk=payout.pk)
        return True

    # ── Bond cancellation / slashing ──────────────────────────────────────────

    @classmethod
    def cancel_order_return_bonds(cls, order) -> None:
        """
        Return bonds to both parties on collaborative cancel or expiry.
        """
        from api.tasks_xmr import return_xmr_bond
        from api.models import Order

        if order.maker_bond and order.maker_bond.is_locked:
            # We need the maker's return address — stored on their Robot profile
            maker_addr = _get_robot_return_address(order.maker)
            if maker_addr:
                return_xmr_bond.delay(
                    xmr_payment_pk=order.maker_bond.pk,
                    return_address=maker_addr,
                )
                order.log("Maker bond return queued")

        if order.taker_bond and order.taker_bond.is_locked:
            taker_addr = _get_robot_return_address(order.taker)
            if taker_addr:
                return_xmr_bond.delay(
                    xmr_payment_pk=order.taker_bond.pk,
                    return_address=taker_addr,
                )
                order.log("Taker bond return queued")

    @classmethod
    def slash_defaulter_bond(cls, order, defaulter: str) -> None:
        """
        Slash the bond of a user who defaulted.
        defaulter: 'maker' or 'taker'
        """
        from api.tasks_xmr import slash_xmr_bond, return_xmr_bond

        if defaulter == "maker":
            if order.maker_bond and order.maker_bond.is_locked:
                slash_xmr_bond.delay(xmr_payment_pk=order.maker_bond.pk)
            # Return taker's bond (taker is innocent)
            if order.taker_bond and order.taker_bond.is_locked:
                taker_addr = _get_robot_return_address(order.taker)
                if taker_addr:
                    return_xmr_bond.delay(
                        xmr_payment_pk=order.taker_bond.pk,
                        return_address=taker_addr,
                    )

        elif defaulter == "taker":
            if order.taker_bond and order.taker_bond.is_locked:
                slash_xmr_bond.delay(xmr_payment_pk=order.taker_bond.pk)
            # Return maker's bond
            if order.maker_bond and order.maker_bond.is_locked:
                maker_addr = _get_robot_return_address(order.maker)
                if maker_addr:
                    return_xmr_bond.delay(
                        xmr_payment_pk=order.maker_bond.pk,
                        return_address=maker_addr,
                    )

    # ── Validation ────────────────────────────────────────────────────────────

    @classmethod
    def validate_payout_address(cls, address: str) -> tuple:
        """
        Validate a user-supplied Monero payout address.
        Returns (is_valid, error_message).
        """
        from api.monero.node import XMRNode

        if not address:
            return False, "Payout address is required"
        if len(address) not in (95, 106):
            return False, "Invalid Monero address length"
        if not XMRNode.validate_address(address):
            return False, "Invalid Monero address"
        return True, None

    @classmethod
    def validate_trade_amount(cls, amount_xmr: Decimal) -> tuple:
        """Returns (is_valid, error_message)."""
        if amount_xmr < MIN_TRADE_XMR:
            return False, f"Minimum trade is {MIN_TRADE_XMR} XMR"
        if amount_xmr > MAX_TRADE_XMR:
            return False, f"Maximum trade is {MAX_TRADE_XMR} XMR"
        return True, None

    # ── Internal helpers ──────────────────────────────────────────────────────

    @classmethod
    def _calc_bond_amount(cls, order) -> Decimal:
        """Calculate maker/taker bond in XMR from order bond_size %."""
        trade_xmr = cls._calc_trade_amount(order)
        bond_pct = Decimal(str(order.bond_size)) / Decimal("100")
        return (trade_xmr * bond_pct).quantize(Decimal("0.000000000001"))

    @classmethod
    def _calc_trade_amount(cls, order) -> Decimal:
        """
        Return the XMR trade amount.
        In the XMR fork, order.amount is denominated in XMR (not fiat).
        Market-priced orders use a live XMR/fiat rate from the currency cache.
        """
        if order.is_explicit:
            # Explicit XMR amount
            return Decimal(str(order.amount))
        else:
            # Market-relative: fetch XMR price and apply premium
            from api.models import Currency
            try:
                xmr_currency = Currency.objects.get(currency=17)  # XMR in currency dict
                xmr_rate = Decimal(str(xmr_currency.exchange_rate))
                premium = Decimal(str(order.premium or 0)) / Decimal("100")
                fiat_amount = Decimal(str(order.amount))
                xmr_amount = fiat_amount / xmr_rate * (1 + premium)
                return xmr_amount.quantize(Decimal("0.000000000001"))
            except Exception:
                return Decimal("0")


def _get_robot_return_address(user) -> str:
    """
    Fetch the return Monero address from a Robot profile.
    The Robot model needs a `xmr_return_address` field added.
    """
    try:
        return user.robot.xmr_return_address or ""
    except Exception:
        return ""
