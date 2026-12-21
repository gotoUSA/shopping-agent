"""Runs inside the shop's image (common.orders): create orders the way its API does.

    python - <count> <per second> <product id,product id,...>  < shop_orders.py

Each order takes one of each product. ``queued`` is false when the order was saved but
its Celery job could not be published. Stops at the first error, which is what the
drill waits for when it cuts the power.
"""

import json
import os
import sys
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django.setup()

from shopping.models.cart import Cart, CartItem  # noqa: E402
from shopping.models.user import User  # noqa: E402
from shopping.services.order_service import OrderService  # noqa: E402

count, per_second = int(sys.argv[1]), float(sys.argv[2])
products = [int(p) for p in sys.argv[3].split(",")]
user = User.objects.get(username="probe_buyer")
SHIPPING = {
    "shipping_name": "프로브",
    "shipping_phone": "010-0000-0000",
    "shipping_postal_code": "12345",
    "shipping_address": "부산시 테스트로 1",
    "shipping_address_detail": "101호",
    "order_memo": "drill",
}

first = time.monotonic()
for i in range(count):
    time.sleep(max(0.0, first + i / per_second - time.monotonic()))
    try:
        cart, _ = Cart.objects.get_or_create(user=user, is_active=True)
        cart.items.all().delete()
        for product in products:
            CartItem.objects.create(cart=cart, product_id=product, quantity=1)
        order, job = OrderService.create_order_hybrid(user, cart, **SHIPPING)
    except Exception as exc:
        print(json.dumps({"stopped": type(exc).__name__, "at": time.time()}), flush=True)
        break
    print(json.dumps({"order": order.id, "queued": job is not None, "at": time.time()}), flush=True)
    if job is None:
        break
