"""
Customer e-mail notifications for order / shipping milestones.

Sending never raises: a mail problem must not break payment, checkout or the
courier webhook. Each milestone mail is sent at most once per status change,
because callers only invoke this when the order status actually changed.
"""

import logging
from html import escape

from django.conf import settings
from django.core.mail import EmailMultiAlternatives

from common.utils import sanitize_image_url

logger = logging.getLogger(__name__)

# status -> (subject suffix, headline, body line)
_EVENTS = {
    "Placed": (
        "Order confirmed",
        "Thank you! Your order is confirmed.",
        "We have received your order and will pack it shortly.",
    ),
    "Shipped": (
        "Your order has shipped",
        "Your order is on its way!",
        "It has been handed over to the courier.",
    ),
    "OutForDelivery": (
        "Out for delivery",
        "Your order is out for delivery.",
        "The courier will reach you today. Please keep your phone handy.",
    ),
    "Delivered": (
        "Order delivered",
        "Your order has been delivered.",
        "We hope you love it. Thank you for shopping with us!",
    ),
    "Cancelled": (
        "Order cancelled",
        "Your order has been cancelled.",
        "If you already paid, the refund will reach your account as per your bank's timeline.",
    ),
}


def _money(value):
    try:
        return f"₹{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


def _email_image(item):
    """Absolute https product image URL for e-mail, or "" (mail clients can't use
    localhost, relative paths or the SVG placeholder)."""
    url = sanitize_image_url(item.get("image", ""), item.get("name", "Product"))
    if url.startswith("https://") and "placehold.co" not in url:
        return url
    return ""


def _recipient(order):
    addr = order.shipping_address or {}
    return (getattr(order.user, "email", "") or addr.get("email") or "").strip()


def build_email(order, event):
    """Return (subject, text, html) for a milestone, or None if unknown."""
    if event not in _EVENTS:
        return None
    subject_tail, headline, line = _EVENTS[event]
    site = settings.SITE_NAME
    order_ref = str(order._id)[-8:].upper()
    name = (order.shipping_address or {}).get("name") or getattr(order.user, "name", "") or "Customer"
    order_url = f"{settings.SITE_URL}/orders/{order._id}"

    tracking_lines = []
    if order.awb_code and event in ("Shipped", "OutForDelivery", "Delivered"):
        tracking_lines.append(f"Courier: {order.courier_name or 'Courier partner'}")
        tracking_lines.append(f"Tracking number (AWB): {order.awb_code}")
        if order.tracking_url:
            tracking_lines.append(f"Track your parcel: {order.tracking_url}")

    items = "\n".join(
        f"  - {i.get('name', 'Item')} x {i.get('quantity', 1)}" for i in (order.order_items or [])
    )

    text = (
        f"Hi {name},\n\n{headline}\n{line}\n\n"
        f"Order: #{order_ref}\nTotal: {_money(order.total_price)}\n"
        + (f"Items:\n{items}\n" if items else "")
        + ("\n" + "\n".join(tracking_lines) + "\n" if tracking_lines else "")
        + f"\nView your order: {order_url}\n\n— {site}"
    )

    track_html = ""
    if tracking_lines:
        link = (
            f'<p><a href="{escape(order.tracking_url)}">Track your parcel</a></p>'
            if order.tracking_url
            else ""
        )
        track_html = (
            f"<p><b>Courier:</b> {escape(order.courier_name or 'Courier partner')}<br>"
            f"<b>Tracking number (AWB):</b> {escape(order.awb_code)}</p>{link}"
        )
    rows = []
    for i in order.order_items or []:
        img = _email_image(i)
        img_cell = (
            f"<td width='72' style='padding:6px 12px 6px 0'>"
            f"<img src='{escape(img)}' alt='{escape(str(i.get('name', 'Item')))}' width='64' height='64' "
            f"style='display:block;width:64px;height:64px;object-fit:contain;border:1px solid #e2e8f0;border-radius:8px'></td>"
            if img
            else ""
        )
        rows.append(
            f"<tr>{img_cell}<td style='padding:6px 0;vertical-align:middle'>"
            f"<b>{escape(str(i.get('name', 'Item')))}</b><br>"
            f"<span style='color:#64748b'>Qty {escape(str(i.get('quantity', 1)))} · "
            f"{escape(_money(i.get('price', 0)))}</span></td></tr>"
        )
    items_html = "".join(rows)
    html = (
        f"<div style='font-family:Arial,sans-serif;max-width:560px'>"
        f"<h2>{escape(headline)}</h2><p>Hi {escape(name)},</p><p>{escape(line)}</p>"
        f"<p><b>Order:</b> #{escape(order_ref)}<br><b>Total:</b> {escape(_money(order.total_price))}</p>"
        f"{('<table cellpadding=0 cellspacing=0 style="margin:8px 0">' + items_html + '</table>') if items_html else ''}{track_html}"
        f"<p><a href='{escape(order_url)}'>View your order</a></p>"
        f"<p style='color:#64748b'>— {escape(site)}</p></div>"
    )
    return f"{site}: {subject_tail} (#{order_ref})", text, html


def notify_order_event(order, event):
    """Send the milestone e-mail. Returns True if a message was handed to the mail backend."""
    try:
        built = build_email(order, event)
        to = _recipient(order)
        if not built or not to:
            return False
        subject, text, html = built
        msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to])
        msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Failed to send %s e-mail for order %s", event, getattr(order, "_id", "?"))
        return False


# ------------------------------------------------------------------ returns
def _return_event_text(ret, event):
    amount = _money(ret.refund_amount)
    online = ret.refund_method == "Razorpay"
    if event == "Requested":
        return (
            "Return request received",
            "We have received your return request.",
            "Our team will review it and email you shortly. You do not need to do anything else right now.",
        )
    if event == "Approved":
        extra = (
            f" Courier {ret.return_courier_name} will collect the parcel (tracking: {ret.return_awb_code})."
            if ret.return_awb_code
            else " We will arrange the pickup and let you know."
        )
        return (
            "Return approved",
            "Your return has been approved.",
            "Please pack the item with all its accessories and the original box." + extra,
        )
    if event == "Rejected":
        reason = f" Reason: {ret.admin_note}" if ret.admin_note else ""
        return ("Return not approved", "We could not approve your return request.", "Sorry about that." + reason)
    if event == "Received":
        if online:
            return (
                "Return received",
                "We have received your returned item.",
                f"Your refund of {amount} is being processed and will go to your original payment method.",
            )
        return (
            "Return received",
            "We have received your returned item.",
            f"Your refund of {amount} will be sent to your UPI / bank account within 2 working days.",
        )
    if event == "Refunded":
        if online:
            return (
                "Refund initiated",
                f"Your refund of {amount} has been initiated.",
                "It will reach your original payment method in 5-7 working days.",
            )
        ref = f" (reference: {ret.refund_reference})" if ret.refund_reference else ""
        return (
            "Refund sent",
            f"We have sent your refund of {amount}.",
            f"It was paid to your UPI / bank account{ref}.",
        )
    return None


def notify_return_event(ret, event):
    """E-mail the customer about a return milestone (and alert the admin on a new request)."""
    try:
        text_parts = _return_event_text(ret, event)
        order = ret.order
        to = _recipient(order)
        if text_parts and to:
            subject_tail, headline, line = text_parts
            site = settings.SITE_NAME
            ref = str(order._id)[-8:].upper()
            order_url = f"{settings.SITE_URL}/orders/{order._id}"
            name = (order.shipping_address or {}).get("name") or getattr(order.user, "name", "") or "Customer"
            body = f"Hi {name},\n\n{headline}\n{line}\n\nOrder: #{ref}\nView your order: {order_url}\n\n— {site}"
            html = (
                f"<div style='font-family:Arial,sans-serif;max-width:560px'>"
                f"<h2>{escape(headline)}</h2><p>Hi {escape(name)},</p><p>{escape(line)}</p>"
                f"<p><b>Order:</b> #{escape(ref)}</p>"
                f"<p><a href='{escape(order_url)}'>View your order</a></p>"
                f"<p style='color:#64748b'>— {escape(site)}</p></div>"
            )
            msg = EmailMultiAlternatives(f"{site}: {subject_tail} (#{ref})", body, settings.DEFAULT_FROM_EMAIL, [to])
            msg.attach_alternative(html, "text/html")
            msg.send(fail_silently=False)

        admin_to = getattr(settings, "ADMIN_NOTIFY_EMAIL", "")
        if event == "Requested" and admin_to:
            EmailMultiAlternatives(
                f"{settings.SITE_NAME}: new return request (#{str(order._id)[-8:].upper()})",
                f"A customer requested a return.\nReason: {ret.get_reason_display()}\n{ret.reason_note}\n"
                f"Open the admin panel to review it.",
                settings.DEFAULT_FROM_EMAIL,
                [admin_to],
            ).send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Failed to send return %s e-mail for order %s", event, getattr(ret, "order_id", "?"))
        return False
