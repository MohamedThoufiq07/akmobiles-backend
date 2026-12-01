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

BRAND = "#2563eb"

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

# What happens next, shown under the headline.
_NEXT = {
    "Placed": "We will pack your order and hand it to the courier. You will get another e-mail with tracking details once it ships.",
    "Shipped": "You can follow your parcel any time with the tracking link below.",
    "OutForDelivery": "Please keep your phone switched on, and keep the payment ready if you chose Cash on Delivery.",
    "Delivered": "Need to send something back? You can request a return from your order page within the return window.",
    "Cancelled": "",
}

PACK_STEPS = (
    "Pack the product in its original box with all accessories (charger, cable, earphones, manual).",
    "Keep the invoice / bill and any freebies that came with it.",
    "For mobiles, keep the IMEI sticker and seal intact on the box.",
    "Wrap it tightly so it does not get damaged on the way.",
    "Keep the parcel ready before the courier arrives. Do not hand over loose items.",
)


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


def _first(d, *keys):
    for key in keys:
        value = (d or {}).get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _address_lines(order):
    addr = order.shipping_address or {}
    street = ", ".join(
        x
        for x in (
            _first(addr, "addressLine1", "address", "street", "line1"),
            _first(addr, "addressLine2", "landmark", "line2"),
        )
        if x
    )
    city = ", ".join(x for x in (_first(addr, "city"), _first(addr, "state")) if x)
    pin = _first(addr, "postalCode", "pincode", "zip")
    last = f"{city} - {pin}" if city and pin else (city or pin)
    return [x for x in (street, last) if x]


def _payment_label(order):
    method = (order.payment_info or {}).get("method", "Razorpay")
    return "Paid online (Razorpay)" if method == "Razorpay" else "Cash on Delivery"


# ------------------------------------------------------------ html building
def _card(inner, title=""):
    heading = (
        "<div style='font-size:12px;font-weight:bold;letter-spacing:.5px;color:#64748b;"
        f"text-transform:uppercase;margin-bottom:8px'>{escape(title)}</div>"
        if title
        else ""
    )
    return (
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='margin:14px 0'>"
        "<tr><td style='background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;"
        f"font-size:14px;line-height:1.6;color:#1e293b'>{heading}{inner}</td></tr></table>"
    )


def _button(url, label):
    return (
        "<table role='presentation' cellpadding='0' cellspacing='0' style='margin:18px 0 6px'><tr>"
        f"<td style='background:{BRAND};border-radius:8px'>"
        f"<a href='{escape(url)}' style='display:inline-block;padding:12px 24px;color:#ffffff;"
        f"font-weight:bold;font-size:15px;text-decoration:none'>{escape(label)}</a></td></tr></table>"
    )


def _layout(site, headline, name, line, body_html, cta_url, cta_label):
    """Shared branded e-mail shell (table based so Gmail / Outlook render it)."""
    return (
        "<div style='background:#f1f5f9;padding:24px 12px;font-family:Arial,Helvetica,sans-serif'>"
        "<table role='presentation' align='center' width='100%' cellpadding='0' cellspacing='0' "
        "style='max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;"
        "border:1px solid #e2e8f0'>"
        f"<tr><td style='background:{BRAND};padding:18px 24px;color:#ffffff;font-size:20px;font-weight:bold'>"
        f"{escape(site)}</td></tr>"
        "<tr><td style='padding:24px;color:#1e293b;font-size:15px;line-height:1.6'>"
        f"<h2 style='margin:0 0 12px;font-size:22px;color:#0f172a'>{escape(headline)}</h2>"
        f"<p style='margin:0 0 6px'>Hi {escape(name)},</p>"
        f"<p style='margin:0 0 6px'>{escape(line)}</p>"
        f"{body_html}{_button(cta_url, cta_label)}"
        "<p style='margin:20px 0 0;color:#64748b;font-size:13px'>Questions? Just reply to this e-mail "
        f"and we will help.<br>&mdash; Team {escape(site)}</p>"
        "</td></tr>"
        "<tr><td style='background:#f8fafc;padding:12px 24px;color:#94a3b8;font-size:12px;text-align:center'>"
        f"This is an automated message about your order with {escape(site)}.</td></tr>"
        "</table></div>"
    )


def _items_html(order):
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
    return "".join(rows)


def _summary_card(order, order_ref):
    inner = (
        f"<b>Order:</b> #{escape(order_ref)}<br>"
        f"<b>Total:</b> {escape(_money(order.total_price))}<br>"
        f"<b>Payment:</b> {escape(_payment_label(order))}"
    )
    items = _items_html(order)
    if items:
        inner += f"<table cellpadding='0' cellspacing='0' style='margin-top:10px'>{items}</table>"
    lines = _address_lines(order)
    if lines:
        inner += "<div style='margin-top:10px'><b>Delivery address:</b><br>" + "<br>".join(escape(x) for x in lines) + "</div>"
    return _card(inner, "Order summary")


def _checklist_card(title="How to pack your return"):
    lis = "".join(f"<li style='margin:4px 0'>{escape(step)}</li>" for step in PACK_STEPS)
    return _card(f"<ol style='margin:0;padding-left:20px'>{lis}</ol>", title)


def _checklist_text():
    return "How to pack your return:\n" + "\n".join(f"  {n}. {step}" for n, step in enumerate(PACK_STEPS, 1)) + "\n"


# ------------------------------------------------------------ order mails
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
    address = "\n".join(_address_lines(order))
    nxt = _NEXT.get(event, "")
    refund_note = ""
    if event == "Cancelled" and (order.payment_info or {}).get("method", "Razorpay") != "Razorpay":
        refund_note = "No payment was taken for this Cash on Delivery order, so there is nothing to refund."

    text = (
        f"Hi {name},\n\n{headline}\n{line}\n"
        + (f"{nxt}\n" if nxt else "")
        + (f"{refund_note}\n" if refund_note else "")
        + f"\nOrder: #{order_ref}\nTotal: {_money(order.total_price)}\nPayment: {_payment_label(order)}\n"
        + (f"Items:\n{items}\n" if items else "")
        + (f"Delivery address:\n{address}\n" if address else "")
        + ("\n" + "\n".join(tracking_lines) + "\n" if tracking_lines else "")
        + f"\nView your order: {order_url}\n\n— {site}"
    )

    body = ""
    if nxt:
        body += f"<p style='margin:10px 0 0'>{escape(nxt)}</p>"
    if refund_note:
        body += f"<p style='margin:10px 0 0'>{escape(refund_note)}</p>"
    body += _summary_card(order, order_ref)
    if tracking_lines:
        link = (
            f"<br><a href='{escape(order.tracking_url)}' style='color:{BRAND}'>Track your parcel</a>"
            if order.tracking_url
            else ""
        )
        body += _card(
            f"<b>Courier:</b> {escape(order.courier_name or 'Courier partner')}<br>"
            f"<b>Tracking number (AWB):</b> {escape(order.awb_code)}{link}",
            "Tracking",
        )
    html = _layout(site, headline, name, line, body, order_url, "View your order")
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
            "Our team will review it and e-mail you shortly. Meanwhile, please get the item packed using the steps below.",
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

            show_pack = event in ("Requested", "Approved")
            details = [f"Order: #{ref}", f"Reason: {ret.get_reason_display()}"]
            details.append(f"Refund amount: {_money(ret.refund_amount)}")
            details.append(
                "Refund method: Original payment method (Razorpay)"
                if ret.refund_method == "Razorpay"
                else "Refund method: UPI / bank transfer"
            )
            if ret.return_awb_code:
                details.append(f"Pickup courier: {ret.return_courier_name or 'Courier partner'}")
                details.append(f"Return tracking number (AWB): {ret.return_awb_code}")

            body = (
                f"Hi {name},\n\n{headline}\n{line}\n\n"
                + "\n".join(details)
                + "\n"
                + ("\n" + _checklist_text() if show_pack else "")
                + f"\nView your order: {order_url}\n\n— {site}"
            )
            html = _layout(
                site,
                headline,
                name,
                line,
                _card("<br>".join(escape(x) for x in details), "Return details")
                + (_checklist_card() if show_pack else ""),
                order_url,
                "View your order",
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
