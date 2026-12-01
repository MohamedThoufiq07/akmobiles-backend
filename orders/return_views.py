"""HTTP endpoints for returns. Business rules live in orders/returns.py."""

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from common.permissions import paginate_queryset
from .models import Order, OrderReturn
from .returns import (
    ReturnError,
    approve_return,
    cancel_return_request,
    mark_cod_refunded,
    receive_return,
    reject_return,
    request_return,
    retry_return_refund,
    schedule_return_pickup,
)
from .serializers import OrderSerializer, serialize_return

_ADMIN_ONLY = {"success": False, "message": "Access denied. Admin privileges required."}


def _is_admin(request):
    return request.user.is_authenticated and request.user.role == "admin"


def _body(request):
    data = request.data
    return data if hasattr(data, "get") else {}


def _error(exc):
    return Response({"success": False, "message": str(exc)}, status=exc.status)


def _order_payload(order_id):
    order = Order.objects.select_related("user").get(_id=order_id)
    return OrderSerializer(order).data


# ------------------------------------------------------------- customer
def _create(request, order_id):
    body = _body(request)
    try:
        ret = request_return(
            order_id,
            request.user,
            reason=str(body.get("reason") or ""),
            note=str(body.get("note") or ""),
            refund_details=body.get("refundDetails") if isinstance(body.get("refundDetails"), dict) else {},
        )
    except ReturnError as exc:
        return _error(exc)
    return Response(
        {"success": True, "return": serialize_return(ret), "order": _order_payload(order_id)}, status=201
    )


def _get(request, order_id):
    """Owner (masked payout details) or admin (full details)."""
    ret = OrderReturn.objects.select_related("order").filter(order_id=order_id).first()
    if not ret or (not _is_admin(request) and ret.user_id != request.user._id):
        return Response({"success": False, "message": "Return not found."}, status=404)
    return Response({"success": True, "return": serialize_return(ret, full=_is_admin(request))})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def cancel_return_view(request, order_id):
    try:
        ret = cancel_return_request(order_id, request.user)
    except ReturnError as exc:
        return _error(exc)
    return Response({"success": True, "return": serialize_return(ret), "order": _order_payload(order_id)})


# ---------------------------------------------------------------- admin
def _admin_action(request, order_id, action):
    """Run an admin action, answer with the full return + order."""
    if not _is_admin(request):
        return Response(_ADMIN_ONLY, status=403)
    try:
        result = action()
    except ReturnError as exc:
        return _error(exc)
    ret, refund = result if isinstance(result, tuple) else (result, None)
    ret.refresh_from_db()
    payload = {"success": True, "return": serialize_return(ret, full=True), "order": _order_payload(order_id)}
    if refund is not None:
        payload["refund"] = refund
    return Response(payload)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def approve_return_view(request, order_id):
    note = str(_body(request).get("note") or "")
    return _admin_action(request, order_id, lambda: approve_return(order_id, note))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def reject_return_view(request, order_id):
    note = str(_body(request).get("note") or "")
    return _admin_action(request, order_id, lambda: reject_return(order_id, note))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def return_pickup_view(request, order_id):
    return _admin_action(request, order_id, lambda: schedule_return_pickup(order_id))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def receive_return_view(request, order_id):
    restock = _body(request).get("restock") is True
    return _admin_action(request, order_id, lambda: receive_return(order_id, restock=restock))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def retry_return_refund_view(request, order_id):
    return _admin_action(request, order_id, lambda: retry_return_refund(order_id))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def cod_refund_view(request, order_id):
    reference = str(_body(request).get("reference") or "")
    return _admin_action(request, order_id, lambda: mark_cod_refunded(order_id, reference))


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_returns_view(request):
    """Admin: returns, newest first. ?status=Requested|Approved|Received|Refunded|Rejected|Cancelled|open"""
    if not _is_admin(request):
        return Response(_ADMIN_ONLY, status=403)
    q = request.query_params
    qs = OrderReturn.objects.select_related("order", "order__user")
    status = q.get("status")
    if status == "open":
        qs = qs.filter(status__in=["Requested", "Approved", "Received"])
    elif status:
        qs = qs.filter(status=status)
    items, page, pages, total = paginate_queryset(qs, q.get("page", 1), q.get("limit", 20))
    rows = []
    for ret in items:
        row = serialize_return(ret, full=True)
        order = ret.order
        row["order"] = {
            "_id": order._id,
            "totalPrice": order.total_price,
            "orderStatus": order.order_status,
            "customerName": (order.shipping_address or {}).get("name") or getattr(order.user, "name", ""),
            "customerEmail": getattr(order.user, "email", ""),
        }
        rows.append(row)
    return Response({"success": True, "returns": rows, "page": page, "pages": pages, "total": total})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def return_root_view(request, order_id):
    """POST: the customer requests a return. GET: read it (owner masked / admin full)."""
    if request.method == "POST":
        return _create(request, order_id)
    return _get(request, order_id)
