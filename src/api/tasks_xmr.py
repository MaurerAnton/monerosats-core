"""
tasks_xmr.py
------------
Celery tasks for MoneroSats — replaces the Lightning-specific tasks in
api/tasks.py that deal with invoice/payment lifecycle.

These tasks are scheduled via Celery Beat and are long-running pollers.

Task map (Lightning original → Monero equivalent)
-------------------------------------------------
follow_send_payment          → follow_xmr_payout
payments_cleansing           → xmr_payments_cleansing
(no LN equivalent)           → follow_xmr_deposits   (polls incoming deposits)

Registration:
    Add to CELERY_BEAT_SCHEDULE in settings:

        "follow_xmr_deposits": {
            "task": "follow_xmr_deposits",
            "schedule": 30.0,   # seconds  (XMR_POLL_INTERVAL)
        },
        "xmr_payments_cleansing": {
            "task": "xmr_payments_cleansing",
            "schedule": crontab(hour="*/6"),
        },
"""

import logging
from datetime import timedelta
from decimal import Decimal

from asgiref.sync import async_to_sync
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from decouple import config
from django.utils import timezone

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# follow_xmr_deposits
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="follow_xmr_deposits", time_limit=120, soft_time_limit=115)
def follow_xmr_deposits():
    """
    Periodic task — poll all pending XMRPayments for incoming deposits.

    Runs every XMR_POLL_INTERVAL seconds (default 30s).

    For each WAITING or SEENIN XMRPayment:
    1. Query wallet-rpc for transfers to its deposit_address_index.
    2. If funds seen in mempool → set status = SEENIN.
    3. If required confirmations reached → set status = LOCKED.
    4. If deposit window expired with no funds → set status = EXPIRE.
    5. Trigger order state machine transitions via logics_xmr.
    """
    from api.models import XMRPayment, Order
    from api.monero.node import XMRNode
    from api.logics_xmr import XMRLogics

    pending = XMRPayment.objects.filter(
        status__in=[XMRPayment.Status.WAITNG, XMRPayment.Status.SEENIN]
    ).select_related()

    results = {"checked": 0, "locked": 0, "seen": 0, "expired": 0, "errors": 0}

    for payment in pending:
        results["checked"] += 1
        try:
            # Check if deposit window has expired
            if timezone.now() > payment.expires_at:
                payment.update_status(XMRPayment.Status.EXPIRE)
                results["expired"] += 1
                logger.info("XMRPayment %s expired (no deposit received)", payment.pk)
                # Trigger order expiry logic
                _handle_expired_payment(payment)
                continue

            locked, txid, confs = XMRNode.check_escrow_locked(
                address_index=payment.deposit_address_index,
                expected_xmr=payment.expected_amount,
            )

            if txid and payment.deposit_txid != txid:
                payment.deposit_txid = txid
                payment.confirmations = confs
                payment.save(update_fields=["deposit_txid", "confirmations"])

            if locked:
                payment.update_status(XMRPayment.Status.LOCKED)
                results["locked"] += 1
                logger.info(
                    "XMRPayment %s LOCKED (txid=%s, confs=%d)",
                    payment.pk,
                    txid,
                    confs,
                )
                # Trigger order state machine
                _handle_locked_payment(payment)

            elif txid and payment.status == XMRPayment.Status.WAITNG:
                # Funds seen but not yet confirmed enough
                payment.update_status(XMRPayment.Status.SEENIN)
                payment.confirmations = confs
                payment.save(update_fields=["confirmations"])
                results["seen"] += 1
                logger.info(
                    "XMRPayment %s seen in mempool/chain (confs=%d)", payment.pk, confs
                )

        except SoftTimeLimitExceeded:
            logger.warning("follow_xmr_deposits soft time limit reached")
            break
        except Exception as exc:
            results["errors"] += 1
            logger.error("Error checking XMRPayment %s: %s", payment.pk, exc)

    return results


def _handle_locked_payment(payment):
    """
    Advance the order state machine when a bond or escrow deposit is confirmed.
    Maps to what RoboSats' logics.py does after lock_htlc_order / settle_htlc.
    """
    from api.models import Order
    from api.logics_xmr import XMRLogics

    try:
        concept = payment.concept

        if concept == payment.Concepts.MAKEBOND:
            order = Order.objects.get(maker_bond=payment)
            XMRLogics.maker_bond_locked(order)

        elif concept == payment.Concepts.TAKEBOND:
            order = Order.objects.get(taker_bond=payment)
            XMRLogics.taker_bond_locked(order)

        elif concept == payment.Concepts.TRESCROW:
            order = Order.objects.get(trade_escrow=payment)
            XMRLogics.trade_escrow_locked(order)

    except Exception as exc:
        logger.error("_handle_locked_payment failed for %s: %s", payment.pk, exc)


def _handle_expired_payment(payment):
    """Handle order cleanup when a deposit window expires."""
    from api.models import Order

    try:
        if payment.concept == payment.Concepts.MAKEBOND:
            order = Order.objects.get(maker_bond=payment)
            order.update_status(Order.Status.EXP)
        elif payment.concept == payment.Concepts.TAKEBOND:
            order = Order.objects.get(taker_bond=payment)
            order.update_status(Order.Status.EXP)
    except Exception as exc:
        logger.error("_handle_expired_payment failed for %s: %s", payment.pk, exc)


# ─────────────────────────────────────────────────────────────────────────────
# follow_xmr_payout
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="follow_xmr_payout", time_limit=300, soft_time_limit=280)
def follow_xmr_payout(xmr_payment_pk: int):
    """
    Send XMR to the buyer after fiat confirmation.

    This is the XMR equivalent of `follow_send_payment` in tasks.py.

    Called once per successful trade after both parties confirm fiat sent/received.
    Retries up to MAX_PAYOUT_RETRIES times before marking the order as FAI.
    """
    from api.models import XMRPayment, Order
    from api.monero.node import XMRNode
    from api.tasks import send_notification

    MAX_RETRIES = config("XMR_MAX_PAYOUT_RETRIES", cast=int, default=5)

    try:
        payment = XMRPayment.objects.get(pk=xmr_payment_pk)
    except XMRPayment.DoesNotExist:
        logger.error("follow_xmr_payout: XMRPayment %s not found", xmr_payment_pk)
        return

    # Find the associated order
    try:
        order = Order.objects.get(payout=payment)
    except Order.DoesNotExist:
        logger.error("follow_xmr_payout: no Order for XMRPayment %s", xmr_payment_pk)
        return

    if not payment.payout_address:
        logger.error("follow_xmr_payout: no payout_address on XMRPayment %s", xmr_payment_pk)
        order.update_status(Order.Status.FAI)
        return

    payment.last_routing_time = timezone.now()
    payment.save(update_fields=["last_routing_time"])

    amount_xmr = payment.expected_amount - payment.coordinator_fee

    success, tx_hash, error = XMRNode.send_payout(
        buyer_address=payment.payout_address,
        amount_xmr=amount_xmr,
    )

    if success:
        payment.payout_txid = tx_hash
        payment.update_status(XMRPayment.Status.SUCCED)
        order.update_status(Order.Status.SUC)
        order.contract_finalization_time = timezone.now()
        order.save(update_fields=["contract_finalization_time"])
        logger.info(
            "Payout SUCCESS for order %s: %s XMR → %s tx=%s",
            order.id,
            amount_xmr,
            payment.payout_address[:16] + "…",
            tx_hash,
        )
        send_notification.delay(order_id=order.id, message="trade_successful")
        # Trigger optional dev fund donation
        _donate_to_devfund.delay(order_id=order.id)
    else:
        logger.warning(
            "Payout FAILED for order %s (attempt): %s", order.id, error
        )
        # Schedule retry if under max attempts
        routing_attempts = (payment.routing_attempts or 0) + 1
        payment.routing_attempts = routing_attempts
        payment.save(update_fields=["routing_attempts"])

        if routing_attempts >= MAX_RETRIES:
            payment.update_status(XMRPayment.Status.FAILRO)
            order.update_status(Order.Status.FAI)
            send_notification.delay(order_id=order.id, message="lightning_failed")
        else:
            # Retry after 5 minutes
            follow_xmr_payout.apply_async(
                args=[xmr_payment_pk],
                countdown=300,
            )

    return {"success": success, "tx_hash": tx_hash, "error": error}


# ─────────────────────────────────────────────────────────────────────────────
# return_xmr_bond
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="return_xmr_bond", time_limit=180, soft_time_limit=170)
def return_xmr_bond(xmr_payment_pk: int, return_address: str):
    """
    Return a maker or taker bond to the user on order cancellation / expiry.

    Parameters
    ----------
    xmr_payment_pk : int
        Primary key of the XMRPayment bond to return.
    return_address : str
        The Monero address to send the bond back to.
        (Submitted by the user during order creation or cancellation.)
    """
    from api.models import XMRPayment
    from api.monero.node import XMRNode

    try:
        payment = XMRPayment.objects.get(pk=xmr_payment_pk)
    except XMRPayment.DoesNotExist:
        logger.error("return_xmr_bond: XMRPayment %s not found", xmr_payment_pk)
        return

    if payment.status != XMRPayment.Status.LOCKED:
        logger.warning(
            "return_xmr_bond: XMRPayment %s is not LOCKED (status=%s), skip",
            xmr_payment_pk,
            payment.status,
        )
        return

    success, tx_hash = XMRNode.return_escrow(
        user_return_address=return_address,
        amount_xmr=payment.expected_amount,
    )

    if success:
        payment.return_txid = tx_hash
        payment.update_status(XMRPayment.Status.RETNED)
        logger.info(
            "Bond returned: XMRPayment %s → %s tx=%s",
            xmr_payment_pk,
            return_address[:16] + "…",
            tx_hash,
        )
    else:
        logger.error("return_xmr_bond FAILED for XMRPayment %s", xmr_payment_pk)

    return {"success": success, "tx_hash": tx_hash}


# ─────────────────────────────────────────────────────────────────────────────
# slash_xmr_bond
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="slash_xmr_bond", time_limit=180, soft_time_limit=170)
def slash_xmr_bond(xmr_payment_pk: int):
    """
    Forfeit a bond to the coordinator when a user defaults.

    Invoked when:
    - Maker cancels a taken order (taker's bond is slashed)
    - Taker abandons (maker's bond returned, taker's bond slashed)
    - Coordinator rules against a party in a dispute
    """
    from api.models import XMRPayment
    from api.monero.node import XMRNode

    coordinator_address = config("XMR_COORDINATOR_ADDRESS", default="")

    try:
        payment = XMRPayment.objects.get(pk=xmr_payment_pk)
    except XMRPayment.DoesNotExist:
        logger.error("slash_xmr_bond: XMRPayment %s not found", xmr_payment_pk)
        return

    if not coordinator_address:
        logger.error("slash_xmr_bond: XMR_COORDINATOR_ADDRESS not set")
        return

    success, tx_hash = XMRNode.slash_bond(
        amount_xmr=payment.expected_amount,
        coordinator_wallet_address=coordinator_address,
    )

    if success:
        payment.update_status(XMRPayment.Status.SLASHD)
        logger.info(
            "Bond slashed: XMRPayment %s tx=%s", xmr_payment_pk, tx_hash
        )
    else:
        logger.error("slash_xmr_bond FAILED for XMRPayment %s", xmr_payment_pk)

    return {"success": success, "tx_hash": tx_hash}


# ─────────────────────────────────────────────────────────────────────────────
# xmr_payments_cleansing
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="xmr_payments_cleansing", time_limit=600)
def xmr_payments_cleansing():
    """
    Periodic cleanup — delete expired WAITNG payments for orders that expired
    more than 3 days ago.  Mirrors payments_cleansing() from tasks.py.
    """
    from api.models import XMRPayment
    from django.db.models import Q

    cutoff = timezone.now() - timedelta(days=3)

    queryset = XMRPayment.objects.filter(
        Q(status=XMRPayment.Status.EXPIRE),
        Q(order_made__expires_at__lt=cutoff)
        | Q(order_taken__expires_at__lt=cutoff)
        | Q(order_escrow__expires_at__lt=cutoff),
    )

    deleted = []
    for payment in queryset:
        try:
            name = str(payment)
            payment.delete()
            deleted.append(name)
        except Exception as exc:
            logger.warning("Could not delete XMRPayment %s: %s", payment.pk, exc)

    return {"num_deleted": len(deleted), "deleted": deleted}


# ─────────────────────────────────────────────────────────────────────────────
# _donate_to_devfund  (internal)
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="_donate_to_devfund", time_limit=120)
def _donate_to_devfund(order_id: int):
    """
    Optionally donate a fraction of coordinator proceeds to the MoneroSats
    development fund after a successful trade.

    DEVFUND env var controls the fraction (0.0–1.0, default 0.1 = 10%).
    DEVFUND_ADDRESS must be set to the development fund Monero address.
    """
    from api.models import Order
    from api.monero.node import XMRNode

    devfund_fraction = config("DEVFUND", cast=float, default=0.1)
    devfund_address = config("DEVFUND_ADDRESS", default="")

    if not devfund_address or devfund_fraction <= 0:
        return

    try:
        order = Order.objects.get(id=order_id)
    except Order.DoesNotExist:
        return

    if not order.proceeds:
        return

    # order.proceeds is stored in piconero in the XMR fork
    from api.monero.wallet_rpc import pico_to_xmr
    donation_xmr = pico_to_xmr(int(order.proceeds)) * Decimal(str(devfund_fraction))

    if donation_xmr < Decimal("0.000001"):  # skip dust
        return

    try:
        success, tx_hash, _ = XMRNode.send_payout(
            buyer_address=devfund_address,
            amount_xmr=donation_xmr,
        )
        if success:
            logger.info(
                "Dev fund donation: %s XMR for order %s tx=%s",
                donation_xmr,
                order_id,
                tx_hash,
            )
    except Exception as exc:
        logger.warning("Dev fund donation failed for order %s: %s", order_id, exc)
