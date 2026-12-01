"""
Returns: a customer sends back a delivered order and is refunded.

Flow:  Requested -> Approved -> (return pickup) -> Received -> Refunded
       Requested -> Rejected | Cancelled (by the customer)

Money rules (kept deliberately strict):
  * The refund is issued only AFTER the admin confirms the parcel was received.
  * Online (Razorpay) orders are refunded automatically to the original payment
    method, for the full amount, exactly once.
  * COD orders cannot be refunded through the gateway (the customer paid cash),
    so the customer gives a UPI id / bank account when requesting the return and
    the admin pays them and records the transfer reference.
"""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from orders.cancellation import issue_refund
from orders.models import RETURN_REASON_CHOICES, Order, OrderReturn
from orders.notifications import notify_return_event
from orders.services import transition_order_status
from products.models import Product

logger = logging.getLogger(__name__)

VALID_REASONS = {code for code, _ in RETURN_REASON_CHOICES}
_UPI_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,64}@[a-zA-Z]{2,32}$")
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


class ReturnError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- helpers
def _payment_of(order):
    try:
        return order.payment
    except Exception:
        return None


def is_online_order(order):
    return (order.payment_info or {}).get("method", "Razorpay") == "Razorpay"


def return_deadline(order):
    """End of the return window, or None if the order isn't delivered."""
    if order.order_status != "Delivered":
        return None
    delivered = order.delivered_at or order.updated_at
    return delivered + timedelta(days=settings.RETURN_WINDOW_DAYS)


def clean_cod_details(details):
    """Validate the customer's payout details for a COD refund. Returns a clean dict."""
    details = details or {}
    upi = str(details.get("upiId") or "").strip()
    if upi:
        if not _UPI_RE.match(upi):
            raise ReturnError("Please enter a valid UPI ID (for example name@bank).")
        return {"upiId": upi}

    name = str(details.get("accountName") or "").strip()
    number = re.sub(r"\s", "", str(details.get("accountNumber") or ""))
    ifsc = str(details.get("ifsc") or "").strip().upper()
    if not (name and number and ifsc):
        raise ReturnError(
            "For a Cash on Delivery order we need your UPI ID, or your bank account name, number and IFSC, to send the refund."
        )
    if not (number.isdigit() and 9 <= len(number) <= 18):
        raise ReturnError("Please enter a valid bank account number.")
    if not _IFSC_RE.match(ifsc):
        raise ReturnError("Please enter a valid IFSC code (for example SBIN0001234).")
    return {"accountName": name[:80], "accountNumber": number, "ifsc": ifsc}


def mask_details(details):
    """Hide most of the payout details for display to the customer."""
    details = details or {}
    if details.get("upiId"):
        user, _, handle = details["upiId"].partition("@")
        return {"upiId": f"{user[:2]}***@{handle}"}
    if details.get("accountNumber"):
        return {
            "accountName": details.get("accountName", ""),
            "accountNumber": "xxxx" + details["accountNumber"][-4:],
            "ifsc": details.get("ifsc", ""),
        }
    return {}


def _lock_return(order_id):
    order = Order.objects.select_for_update().select_related("user").filter(_id=order_id).first()
    if not order:
        raise ReturnError("Order not found.", status=404)
    ret = OrderReturn.objects.select_for_update().filter(order_id=order_id).first()
    return order, ret


def _need_return(ret):
    if not ret:
        raise ReturnError("No return request exists for this order.", status=404)
    return ret


def _restock_items(order):
    for item in order.order_items or []:
        pid, qty = item.get("product"), int(item.get("quantity") or 1)
        if pid:
            Product.objects.filter(_id=pid).update(
                stock=F("stock") + qty, num_sold=F("num_sold") - qty
            )
    Product.objects.filter(num_sold__lt=0).update(num_sold=0)


# ---------------------------------------------------------------- customer
def request_return(order_id, actor, reason, note="", refund_details=None):
    """Customer asks to return a delivered order (owner only)."""
    if reason not in VALID_REASONS:
        raise ReturnError("Please choose a reason for the return.")

    with transaction.atomic():
        order, existing = _lock_return(order_id)
        if order.user_id != actor._id:
            raise ReturnError("Order not found.", status=404)
        if existing:
            raise ReturnError("A return has already been requested for this order.", status=409)
        if order.order_status != "Delivered":
            raise ReturnError("Only delivered orders can be returned.")
        if timezone.now() > return_deadline(order):
            raise ReturnError(
                f"The {settings.RETURN_WINDOW_DAYS}-day return window for this order has ended."
            )

        if is_online_order(order):
            payment = _payment_of(order)
            if not payment or payment.status != "Completed":
                raise ReturnError("This order has no completed payment to refund.")
            method, details = "Razorpay", {}
        else:
            method, details = "COD", clean_cod_details(refund_details)

        ret = OrderReturn.objects.create(
            order=order,
            user=order.user,
            reason=reason,
            reason_note=str(note or "").strip()[:1000],
            refund_method=method,
            refund_amount=float(order.total_price or 0),
            refund_details=details,
        )

    notify_return_event(ret, "Requested")
    return ret


def cancel_return_request(order_id, actor):
    """Customer withdraws a return that hasn't been approved yet."""
    with transaction.atomic():
        order, ret = _lock_return(order_id)
        if order.user_id != actor._id:
            raise ReturnError("Order not found.", status=404)
        _need_return(ret)
        if ret.status != "Requested":
            raise ReturnError("This return can no longer be cancelled.")
        ret.status = "Cancelled"
        ret.save(update_fields=["status", "updated_at"])
    return ret


# ------------------------------------------------------------------- admin
def approve_return(order_id, admin_note=""):
    with transaction.atomic():
        _, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.status != "Requested":
            raise ReturnError(f"A {ret.status.lower()} return can't be approved.")
        ret.status = "Approved"
        ret.approved_at = timezone.now()
        ret.admin_note = str(admin_note or "").strip()[:1000]
        ret.save(update_fields=["status", "approved_at", "admin_note", "updated_at"])
    notify_return_event(ret, "Approved")
    return ret


def reject_return(order_id, admin_note):
    note = str(admin_note or "").strip()
    if not note:
        raise ReturnError("Please give the customer a reason for rejecting the return.")
    with transaction.atomic():
        _, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.status != "Requested":
            raise ReturnError(f"A {ret.status.lower()} return can't be rejected.")
        ret.status = "Rejected"
        ret.admin_note = note[:1000]
        ret.save(update_fields=["status", "admin_note", "updated_at"])
    notify_return_event(ret, "Rejected")
    return ret


def schedule_return_pickup(order_id, client=None):
    """
    Book the courier pickup from the customer (Shiprocket reverse shipment).
    Retry-safe: once the Shiprocket return order exists its ids are kept, so a
    retry after a courier-assignment failure never creates a duplicate order.
    """
    from shipping.client import ShiprocketClient, ShiprocketException
    from shipping.services import ShipmentError, build_return_payload

    client = client or ShiprocketClient()
    awb_error = None

    with transaction.atomic():
        order, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.status != "Approved":
            raise ReturnError("Approve the return before booking the pickup.")
        if ret.return_awb_code:
            return ret

        if not ret.return_shipment_id:
            try:
                warehouse = client.get_pickup_address()
                created = client.create_return_order(build_return_payload(order, warehouse))
            except ShipmentError as exc:
                raise ReturnError(str(exc))
            except ShiprocketException as exc:
                raise ReturnError(f"Shiprocket could not create the return pickup: {exc}", status=502)
            shipment_id = created.get("shipment_id")
            if not shipment_id:
                raise ReturnError(created.get("message") or "Shiprocket did not return a shipment id.", status=502)
            ret.return_order_id = str(created.get("order_id") or "")
            ret.return_shipment_id = str(shipment_id)
            ret.save(update_fields=["return_order_id", "return_shipment_id", "updated_at"])

        try:
            data = client.assign_awb(ret.return_shipment_id, is_return=True)
            info = (data.get("response") or {}).get("data") or {}
            awb = info.get("awb_code")
            if not awb:
                raise ShiprocketException(
                    data.get("message")
                    or "Courier could not be assigned. Check your wallet balance and the customer's pincode."
                )
            ret.return_awb_code = str(awb)
            ret.return_courier_name = str(info.get("courier_name") or "")
            ret.return_tracking_url = f"https://shiprocket.co/tracking/{awb}"
            ret.save(
                update_fields=["return_awb_code", "return_courier_name", "return_tracking_url", "updated_at"]
            )
            try:
                client.schedule_pickup(ret.return_shipment_id)
            except ShiprocketException:
                logger.warning("Return pickup scheduling failed for order %s", order_id)
        except ShiprocketException as exc:
            awb_error = str(exc)

    if awb_error:
        raise ReturnError(
            f"Return order created, but courier assignment failed: {awb_error} Press the button again to retry.",
            status=502,
        )
    return ret


def receive_return(order_id, restock=False, rz_client=None):
    """
    Admin confirms the returned parcel arrived (and was checked).
    Marks the order Returned, optionally restocks, then refunds online orders.
    Returns (return, refund_info).
    """
    with transaction.atomic():
        order, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.status != "Approved":
            raise ReturnError(
                "Only an approved return can be marked as received."
                if ret.status != "Requested"
                else "Approve the return first."
            )
        ret.status = "Received"
        ret.received_at = timezone.now()
        ret.restock = bool(restock)
        ret.save(update_fields=["status", "received_at", "restock", "updated_at"])

        transition_order_status(order, "Returned", description="Return received from the customer")

        if restock and not ret.restocked:
            _restock_items(order)
            ret.restocked = True
            ret.save(update_fields=["restocked", "updated_at"])

    return _finish_refund(order_id, rz_client)


def _finish_refund(order_id, rz_client=None):
    """Refund an online order for a Received return; COD waits for the admin's manual payout."""
    ret = OrderReturn.objects.select_related("order").get(order_id=order_id)

    if ret.refund_method != "Razorpay":
        notify_return_event(ret, "Received")
        return ret, {"status": "ManualRequired"}

    refund = issue_refund(order_id, rz_client=rz_client)
    ret.refresh_from_db()
    if refund["status"] in ("Refunded", "AlreadyRefunded"):
        ret.status = "Refunded"
        ret.refunded_at = timezone.now()
        ret.refund_reference = refund.get("refundId", ret.refund_reference) or ""
        ret.refund_error = ""
        ret.save(update_fields=["status", "refunded_at", "refund_reference", "refund_error", "updated_at"])
        notify_return_event(ret, "Refunded")
    else:
        ret.refund_error = str(refund.get("message") or "Refund failed.")[:300]
        ret.save(update_fields=["refund_error", "updated_at"])
        notify_return_event(ret, "Received")
    return ret, refund


def retry_return_refund(order_id, rz_client=None):
    """Admin: retry the Razorpay refund of a Received return after a gateway error."""
    with transaction.atomic():
        _, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.refund_method != "Razorpay":
            raise ReturnError("This is a Cash on Delivery return. Pay the customer and record the transfer instead.")
        if ret.status != "Received":
            raise ReturnError("Only a received return that has not been refunded can be retried.")
    return _finish_refund(order_id, rz_client)


def mark_cod_refunded(order_id, reference):
    """Admin: record that the COD refund was paid to the customer's UPI/bank."""
    reference = str(reference or "").strip()
    if not reference:
        raise ReturnError("Enter the UPI / bank transfer reference (UTR) of the payment you sent.")
    with transaction.atomic():
        _, ret = _lock_return(order_id)
        _need_return(ret)
        if ret.refund_method != "COD":
            raise ReturnError("Online payments are refunded automatically through Razorpay.")
        if ret.status != "Received":
            raise ReturnError("Mark the return as received before recording the refund.")
        ret.status = "Refunded"
        ret.refunded_at = timezone.now()
        ret.refund_reference = reference[:100]
        ret.save(update_fields=["status", "refunded_at", "refund_reference", "updated_at"])
    notify_return_event(ret, "Refunded")
    return ret
