"""
Order model — port of models/Order.js.

Embedded Mongo arrays/objects -> JSONField, preserving the exact response shape:
  orderItems[]    -> order_items   (list of { product, name, image, price, quantity })
  shippingAddress -> shipping_address
  paymentInfo     -> payment_info  ({ razorpayOrderId, razorpayPaymentId, razorpaySignature, status })
  statusHistory[] -> status_history (list of { status, date, description })
"""

from datetime import timedelta

from django.db import models
from django.utils import timezone

from common.utils import generate_object_id

ORDER_STATUS_CHOICES = (
    ("AwaitingPayment", "AwaitingPayment"),
    ("Placed", "Placed"),
    ("Processing", "Processing"),
    ("Packed", "Packed"),
    ("Shipped", "Shipped"),
    ("OutForDelivery", "OutForDelivery"),
    ("Delivered", "Delivered"),
    ("Cancelled", "Cancelled"),
    ("Returned", "Returned"),
)


class Order(models.Model):
    _id = models.CharField(primary_key=True, max_length=24, default=generate_object_id, editable=False)
    user = models.ForeignKey("accounts.User", related_name="orders", on_delete=models.CASCADE)

    order_items = models.JSONField(default=list)
    shipping_address = models.JSONField(default=dict)
    payment_info = models.JSONField(default=dict, blank=True)

    items_price = models.FloatField(default=0)
    tax_price = models.FloatField(default=0)
    shipping_price = models.FloatField(default=0)
    total_price = models.FloatField(default=0)

    order_status = models.CharField(max_length=25, choices=ORDER_STATUS_CHOICES, default="Placed")
    status_history = models.JSONField(default=list, blank=True)

    estimated_delivery = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    # Shipping (Shiprocket) — all optional until a shipment is created.
    shiprocket_order_id = models.CharField(max_length=50, blank=True, default="")
    shiprocket_shipment_id = models.CharField(max_length=50, blank=True, default="")
    awb_code = models.CharField(max_length=60, blank=True, default="", db_index=True)
    courier_name = models.CharField(max_length=100, blank=True, default="")
    tracking_url = models.CharField(max_length=500, blank=True, default="")
    shipping_status = models.CharField(max_length=60, blank=True, default="")
    shipment_created_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "orders"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["order_status"]),
            models.Index(fields=["-created_at"]),
        ]

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        if is_new:
            now = timezone.now()
            if not self.estimated_delivery:
                self.estimated_delivery = now + timedelta(days=5)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Order {self._id}"


RETURN_STATUS_CHOICES = (
    ("Requested", "Requested"),
    ("Approved", "Approved"),
    ("Rejected", "Rejected"),
    ("Received", "Received"),
    ("Refunded", "Refunded"),
    ("Cancelled", "Cancelled"),
)

RETURN_REASON_CHOICES = (
    ("Defective", "Defective or not working"),
    ("Damaged", "Damaged in transit"),
    ("WrongItem", "Wrong item received"),
    ("NotAsDescribed", "Not as described"),
    ("ChangedMind", "Changed my mind"),
    ("Other", "Other"),
)


class OrderReturn(models.Model):
    """
    A customer's request to return a delivered order (one per order).

    Requested -> Approved -> Received -> Refunded, or Rejected / Cancelled.
    The refund is only issued after the admin confirms the parcel was received.
    """

    _id = models.CharField(primary_key=True, max_length=24, default=generate_object_id, editable=False)
    order = models.OneToOneField(Order, related_name="return_request", on_delete=models.CASCADE)
    user = models.ForeignKey("accounts.User", related_name="returns", on_delete=models.CASCADE)

    status = models.CharField(max_length=20, choices=RETURN_STATUS_CHOICES, default="Requested")
    reason = models.CharField(max_length=30, choices=RETURN_REASON_CHOICES)
    reason_note = models.TextField(blank=True, default="")
    admin_note = models.TextField(blank=True, default="")

    # Refund snapshot taken when the return is requested.
    refund_method = models.CharField(max_length=20, default="Razorpay")  # Razorpay | COD
    refund_amount = models.FloatField(default=0)
    refund_details = models.JSONField(default=dict, blank=True)  # COD payout: UPI id or bank account
    refund_reference = models.CharField(max_length=100, blank=True, default="")  # refund id / UTR
    refund_error = models.CharField(max_length=300, blank=True, default="")

    restock = models.BooleanField(default=False)
    restocked = models.BooleanField(default=False)

    # Reverse (pickup from customer) shipment in Shiprocket.
    return_order_id = models.CharField(max_length=50, blank=True, default="")
    return_shipment_id = models.CharField(max_length=50, blank=True, default="")
    return_awb_code = models.CharField(max_length=60, blank=True, default="")
    return_courier_name = models.CharField(max_length=100, blank=True, default="")
    return_tracking_url = models.CharField(max_length=500, blank=True, default="")

    approved_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "order_returns"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "-created_at"])]

    def __str__(self):
        return f"Return {self._id} ({self.status}) for order {self.order_id}"
