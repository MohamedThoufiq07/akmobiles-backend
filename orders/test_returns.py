from datetime import timedelta
from unittest.mock import MagicMock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from orders.models import Order, OrderReturn
from orders.returns import (
    ReturnError,
    approve_return,
    cancel_return_request,
    clean_cod_details,
    mark_cod_refunded,
    receive_return,
    reject_return,
    request_return,
    retry_return_refund,
    schedule_return_pickup,
)
from orders.services import transition_order_status
from orders.test_cancellation import make_order, make_payment, make_product, rz_ok
from payments.models import Payment
from shipping.client import ShiprocketException
from shipping.services import ShipmentError, build_return_payload

User = get_user_model()

UPI = {"upiId": "ravi@okaxis"}
ADDRESS = {
    "name": "Ravi Kumar",
    "addressLine1": "12 Main Road",
    "city": "Chennai",
    "state": "Tamil Nadu",
    "postalCode": "600001",
    "phone": "9876543210",
}


def delivered(user, product, method="Razorpay", days_ago=1, **kw):
    order = make_order(
        user,
        product,
        method=method,
        status="Delivered",
        delivered_at=timezone.now() - timedelta(days=days_ago),
        **kw,
    )
    order.shipping_address = ADDRESS
    order.save(update_fields=["shipping_address"])
    return order


class ReturnBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="b@x.com", password="pw12345678", name="Buyer")
        self.other = User.objects.create_user(email="o@x.com", password="pw12345678", name="Other")
        self.admin = User.objects.create_user(
            email="a@x.com", password="pw12345678", name="Admin", role="admin"
        )
        self.product = make_product(stock=5, num_sold=3)


class RequestReturnTests(ReturnBase):
    def test_online_order_return_is_requested(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        ret = request_return(order._id, self.user, "Defective", "screen dead")
        self.assertEqual(ret.status, "Requested")
        self.assertEqual(ret.refund_method, "Razorpay")
        self.assertEqual(ret.refund_amount, 200.0)
        self.assertEqual(mail.outbox[-1].to, ["b@x.com"])
        self.assertIn("Return request received", mail.outbox[-1].subject)

    def test_only_delivered_orders(self):
        order = make_order(self.user, self.product, status="Shipped")
        with self.assertRaises(ReturnError):
            request_return(order._id, self.user, "Defective")

    def test_return_window_enforced(self):
        order = delivered(self.user, self.product, days_ago=8)
        make_payment(order, self.user)
        with self.assertRaises(ReturnError) as ctx:
            request_return(order._id, self.user, "Defective")
        self.assertIn("window", str(ctx.exception))

    @override_settings(RETURN_WINDOW_DAYS=30)
    def test_window_is_configurable(self):
        order = delivered(self.user, self.product, days_ago=20)
        make_payment(order, self.user)
        self.assertEqual(request_return(order._id, self.user, "ChangedMind").status, "Requested")

    def test_only_one_return_per_order(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        request_return(order._id, self.user, "Defective")
        with self.assertRaises(ReturnError) as ctx:
            request_return(order._id, self.user, "Defective")
        self.assertEqual(ctx.exception.status, 409)

    def test_other_customer_cannot_return(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        with self.assertRaises(ReturnError) as ctx:
            request_return(order._id, self.other, "Defective")
        self.assertEqual(ctx.exception.status, 404)

    def test_reason_is_validated(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        with self.assertRaises(ReturnError):
            request_return(order._id, self.user, "because")

    def test_online_order_needs_a_completed_payment(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user, status="Pending")
        with self.assertRaises(ReturnError):
            request_return(order._id, self.user, "Defective")

    def test_cod_needs_payout_details(self):
        order = delivered(self.user, self.product, method="COD")
        with self.assertRaises(ReturnError):
            request_return(order._id, self.user, "Defective")
        ret = request_return(order._id, self.user, "Defective", refund_details=UPI)
        self.assertEqual(ret.refund_method, "COD")
        self.assertEqual(ret.refund_details, UPI)

    def test_cod_details_validation(self):
        self.assertEqual(clean_cod_details({"upiId": " a.b@okhdfc "}), {"upiId": "a.b@okhdfc"})
        good = {"accountName": "Ravi", "accountNumber": "1234 5678 9012", "ifsc": "sbin0001234"}
        self.assertEqual(clean_cod_details(good)["ifsc"], "SBIN0001234")
        for bad in (
            {},
            {"upiId": "not-a-upi"},
            {"accountName": "R", "accountNumber": "12", "ifsc": "SBIN0001234"},
            {"accountName": "R", "accountNumber": "123456789", "ifsc": "BADIFSC"},
            {"accountName": "", "accountNumber": "123456789", "ifsc": "SBIN0001234"},
        ):
            with self.assertRaises(ReturnError):
                clean_cod_details(bad)

    def test_customer_can_cancel_only_before_approval(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        request_return(order._id, self.user, "ChangedMind")
        self.assertEqual(cancel_return_request(order._id, self.user).status, "Cancelled")

        order2 = delivered(self.user, self.product)
        make_payment(order2, self.user)
        request_return(order2._id, self.user, "ChangedMind")
        approve_return(order2._id)
        with self.assertRaises(ReturnError):
            cancel_return_request(order2._id, self.user)


class ApproveRejectTests(ReturnBase):
    def setUp(self):
        super().setUp()
        self.order = delivered(self.user, self.product)
        make_payment(self.order, self.user)
        request_return(self.order._id, self.user, "WrongItem")

    def test_approve_emails_customer(self):
        ret = approve_return(self.order._id, "send it back")
        self.assertEqual(ret.status, "Approved")
        self.assertIsNotNone(ret.approved_at)
        self.assertIn("Return approved", mail.outbox[-1].subject)

    def test_reject_needs_a_reason(self):
        with self.assertRaises(ReturnError):
            reject_return(self.order._id, "  ")
        ret = reject_return(self.order._id, "Used item")
        self.assertEqual(ret.status, "Rejected")
        self.assertIn("Used item", mail.outbox[-1].body)

    def test_cannot_approve_twice_or_after_reject(self):
        approve_return(self.order._id)
        with self.assertRaises(ReturnError):
            approve_return(self.order._id)
        with self.assertRaises(ReturnError):
            reject_return(self.order._id, "late")


class ReceiveAndRefundTests(ReturnBase):
    def online(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        request_return(order._id, self.user, "Defective")
        approve_return(order._id)
        return order

    def test_online_refund_happens_only_after_receipt(self):
        order = self.online()
        self.assertEqual(Payment.objects.get(order=order).status, "Completed")  # nothing refunded yet
        rz = rz_ok()
        ret, refund = receive_return(order._id, restock=False, rz_client=rz)

        self.assertEqual(refund["status"], "Refunded")
        rz.payment.refund.assert_called_once()
        args = rz.payment.refund.call_args.args
        self.assertEqual((args[0], args[1]["amount"]), ("pay_ABC123", 20000))
        self.assertEqual(ret.status, "Refunded")
        self.assertEqual(ret.refund_reference, "rfnd_1")
        self.assertEqual(Payment.objects.get(order=order).status, "Refunded")
        self.assertEqual(Order.objects.get(_id=order._id).order_status, "Returned")
        self.assertIn("Refund initiated", mail.outbox[-1].subject)

    def test_restock_only_when_the_admin_says_so(self):
        order = self.online()
        receive_return(order._id, restock=False, rz_client=rz_ok())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.num_sold), (5, 3))

        order2 = self.online()
        receive_return(order2._id, restock=True, rz_client=rz_ok())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.num_sold), (7, 1))
        self.assertTrue(OrderReturn.objects.get(order=order2).restocked)

    def test_receive_twice_refunds_once(self):
        order = self.online()
        rz = rz_ok()
        receive_return(order._id, rz_client=rz)
        with self.assertRaises(ReturnError):
            receive_return(order._id, rz_client=rz)
        self.assertEqual(rz.payment.refund.call_count, 1)

    def test_cannot_receive_a_return_that_is_not_approved(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        request_return(order._id, self.user, "Defective")
        with self.assertRaises(ReturnError):
            receive_return(order._id, rz_client=rz_ok())

    def test_refund_failure_keeps_received_and_can_be_retried(self):
        order = self.online()
        bad = MagicMock()
        bad.payment.refund.side_effect = RuntimeError("gateway down")
        ret, refund = receive_return(order._id, rz_client=bad)
        self.assertEqual(refund["status"], "Failed")
        self.assertEqual(ret.status, "Received")
        self.assertIn("gateway down", ret.refund_error)
        self.assertEqual(Order.objects.get(_id=order._id).order_status, "Returned")

        ret, refund = retry_return_refund(order._id, rz_client=rz_ok())
        self.assertEqual(refund["status"], "Refunded")
        self.assertEqual(ret.status, "Refunded")
        self.assertEqual(ret.refund_error, "")

    def test_cod_return_is_not_sent_through_razorpay(self):
        order = delivered(self.user, self.product, method="COD")
        request_return(order._id, self.user, "Defective", refund_details=UPI)
        approve_return(order._id)
        rz = rz_ok()
        ret, refund = receive_return(order._id, rz_client=rz)
        self.assertEqual(refund["status"], "ManualRequired")
        self.assertEqual(ret.status, "Received")
        rz.payment.refund.assert_not_called()
        self.assertIn("UPI / bank", mail.outbox[-1].body)

        with self.assertRaises(ReturnError):
            mark_cod_refunded(order._id, "  ")
        done = mark_cod_refunded(order._id, "UTR123456")
        self.assertEqual((done.status, done.refund_reference), ("Refunded", "UTR123456"))
        self.assertIn("Refund sent", mail.outbox[-1].subject)

    def test_cod_refund_cannot_be_recorded_for_online_orders(self):
        order = self.online()
        receive_return(order._id, rz_client=bad_gateway())
        with self.assertRaises(ReturnError):
            mark_cod_refunded(order._id, "UTR1")
        cod = delivered(self.user, self.product, method="COD")
        request_return(cod._id, self.user, "Defective", refund_details=UPI)
        approve_return(cod._id)
        with self.assertRaises(ReturnError):  # not received yet
            mark_cod_refunded(cod._id, "UTR1")

    def test_cod_retry_refund_endpoint_rejected(self):
        cod = delivered(self.user, self.product, method="COD")
        request_return(cod._id, self.user, "Defective", refund_details=UPI)
        approve_return(cod._id)
        receive_return(cod._id, rz_client=rz_ok())
        with self.assertRaises(ReturnError):
            retry_return_refund(cod._id, rz_client=rz_ok())


def bad_gateway():
    bad = MagicMock()
    bad.payment.refund.side_effect = RuntimeError("down")
    return bad


class ReturnPickupTests(ReturnBase):
    def setUp(self):
        super().setUp()
        self.order = delivered(self.user, self.product)
        make_payment(self.order, self.user)
        request_return(self.order._id, self.user, "Defective")
        approve_return(self.order._id)
        self.client_sr = MagicMock()
        self.client_sr.get_pickup_address.return_value = {
            "pickup_location": "work",
            "name": "AK Mobiles",
            "address": "2nd Floor, Junction Road",
            "city": "Cuddalore",
            "state": "Tamil Nadu",
            "pin_code": "606001",
            "phone": "6389961844",
            "email": "shop@x.com",
        }
        self.client_sr.create_return_order.return_value = {"order_id": 901, "shipment_id": 902}
        self.client_sr.assign_awb.return_value = {
            "response": {"data": {"awb_code": "RET777", "courier_name": "Delhivery"}}
        }

    def test_pickup_is_booked(self):
        ret = schedule_return_pickup(self.order._id, client=self.client_sr)
        self.assertEqual((ret.return_awb_code, ret.return_courier_name), ("RET777", "Delhivery"))
        self.client_sr.assign_awb.assert_called_once_with("902", is_return=True)
        self.client_sr.schedule_pickup.assert_called_once_with("902")

    def test_pickup_is_idempotent(self):
        schedule_return_pickup(self.order._id, client=self.client_sr)
        schedule_return_pickup(self.order._id, client=self.client_sr)
        self.client_sr.create_return_order.assert_called_once()

    def test_awb_failure_keeps_ids_and_retry_does_not_duplicate(self):
        self.client_sr.assign_awb.side_effect = ShiprocketException("low wallet")
        with self.assertRaises(ReturnError) as ctx:
            schedule_return_pickup(self.order._id, client=self.client_sr)
        self.assertEqual(ctx.exception.status, 502)
        ret = OrderReturn.objects.get(order=self.order)
        self.assertEqual((ret.return_shipment_id, ret.return_awb_code), ("902", ""))

        self.client_sr.assign_awb.side_effect = None
        ret = schedule_return_pickup(self.order._id, client=self.client_sr)
        self.assertEqual(ret.return_awb_code, "RET777")
        self.client_sr.create_return_order.assert_called_once()

    def test_pickup_needs_an_approved_return(self):
        order = delivered(self.user, self.product)
        make_payment(order, self.user)
        request_return(order._id, self.user, "Defective")
        with self.assertRaises(ReturnError):
            schedule_return_pickup(order._id, client=self.client_sr)

    def test_return_payload_picks_up_from_customer_and_delivers_to_shop(self):
        payload = build_return_payload(self.order, self.client_sr.get_pickup_address.return_value)
        self.assertEqual(payload["pickup_customer_name"], "Ravi")
        self.assertEqual(payload["pickup_pincode"], 600001)
        self.assertEqual(payload["pickup_phone"], 9876543210)
        self.assertEqual(payload["shipping_city"], "Cuddalore")
        self.assertEqual(payload["shipping_pincode"], 606001)
        self.assertEqual(payload["payment_method"], "PREPAID")
        self.assertEqual(payload["order_id"], f"R-{self.order._id}")

    def test_return_payload_rejects_incomplete_customer_address(self):
        self.order.shipping_address = {"name": "X"}
        with self.assertRaises(ShipmentError):
            build_return_payload(self.order, self.client_sr.get_pickup_address.return_value)


class OrderStatusRuleTests(ReturnBase):
    def test_delivered_can_become_returned_but_nothing_else(self):
        order = delivered(self.user, self.product)
        transition_order_status(order, "Processing")
        self.assertEqual(Order.objects.get(_id=order._id).order_status, "Delivered")
        transition_order_status(order, "Cancelled")
        self.assertEqual(Order.objects.get(_id=order._id).order_status, "Delivered")
        transition_order_status(order, "Returned")
        self.assertEqual(Order.objects.get(_id=order._id).order_status, "Returned")


class ReturnApiTests(ReturnBase):
    def setUp(self):
        super().setUp()
        self.api = APIClient()
        self.order = delivered(self.user, self.product, method="COD")

    def test_customer_requests_and_sees_masked_details(self):
        self.api.force_authenticate(self.user)
        res = self.api.post(
            f"/api/orders/{self.order._id}/return",
            {"reason": "Defective", "note": "dead", "refundDetails": {"upiId": "ravikumar@okaxis"}},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["return"]["refundDetails"], {"upiId": "ra***@okaxis"})

        order_json = self.api.get(f"/api/orders/{self.order._id}").json()["order"]
        self.assertEqual(order_json["returnRequest"]["status"], "Requested")
        self.assertIsNotNone(order_json["returnDeadline"])

    def test_owner_sees_masked_admin_sees_full(self):
        request_return(self.order._id, self.user, "Defective", refund_details={"upiId": "ravikumar@okaxis"})
        self.api.force_authenticate(self.user)
        self.assertEqual(
            self.api.get(f"/api/orders/{self.order._id}/return").json()["return"]["refundDetails"],
            {"upiId": "ra***@okaxis"},
        )
        self.api.force_authenticate(self.admin)
        self.assertEqual(
            self.api.get(f"/api/orders/{self.order._id}/return").json()["return"]["refundDetails"],
            {"upiId": "ravikumar@okaxis"},
        )
        self.api.force_authenticate(self.other)
        self.assertEqual(self.api.get(f"/api/orders/{self.order._id}/return").status_code, 404)

    def test_admin_actions_are_admin_only(self):
        request_return(self.order._id, self.user, "Defective", refund_details=UPI)
        self.api.force_authenticate(self.user)
        for action in ("approve", "reject", "pickup", "receive", "refund", "cod-refund"):
            res = self.api.post(f"/api/orders/{self.order._id}/return/{action}", {}, format="json")
            self.assertEqual(res.status_code, 403, action)
        self.assertEqual(self.api.get("/api/orders/returns").status_code, 403)

    def test_admin_full_cod_flow_over_http(self):
        request_return(self.order._id, self.user, "Defective", refund_details=UPI)
        self.api.force_authenticate(self.admin)
        base = f"/api/orders/{self.order._id}/return"
        self.assertEqual(self.api.post(f"{base}/approve", {"note": "ok"}, format="json").status_code, 200)
        res = self.api.post(f"{base}/receive", {"restock": True}, format="json")
        self.assertEqual(res.json()["return"]["status"], "Received")
        self.assertEqual(res.json()["order"]["orderStatus"], "Returned")
        res = self.api.post(f"{base}/cod-refund", {"reference": "UTR99"}, format="json")
        self.assertEqual(res.json()["return"]["status"], "Refunded")

        listing = self.api.get("/api/orders/returns?status=Refunded").json()
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["returns"][0]["order"]["customerEmail"], "b@x.com")

    def test_errors_are_reported_cleanly(self):
        self.api.force_authenticate(self.admin)
        res = self.api.post(f"/api/orders/{self.order._id}/return/approve", {}, format="json")
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.json()["success"])

    def test_open_returns_filter_on_order_list(self):
        request_return(self.order._id, self.user, "Defective", refund_details=UPI)
        self.api.force_authenticate(self.admin)
        res = self.api.get("/api/orders?returns=open")
        self.assertEqual(res.status_code, 200)
        self.assertEqual([o["_id"] for o in res.json()["orders"]], [self.order._id])
