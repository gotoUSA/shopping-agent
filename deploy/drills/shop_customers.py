"""Runs inside the shop's image (chats.py): the drill's customers, one order each.

    python - <count>  < shop_customers.py

Only in the copied database: the server's compose file calls it ``db``, and the original
is on another network. The passwords are new every time and printed once, on stdout.
"""

import json
import os
import secrets
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django.setup()

from django.conf import settings  # noqa: E402
from shopping.models.cart import Cart, CartItem  # noqa: E402
from shopping.models.order import Order  # noqa: E402
from shopping.models.user import User  # noqa: E402
from shopping.services.order_service import OrderService  # noqa: E402

if settings.DATABASES["default"]["HOST"] != "db":
    sys.exit("not the copied database")

PRODUCT = 52
SHIPPING = {
    "shipping_name": "드릴",
    "shipping_phone": "010-0000-0000",
    "shipping_postal_code": "12345",
    "shipping_address": "부산시 테스트로 1",
    "shipping_address_detail": "101호",
    "order_memo": "drill B1",
}

customers = []
for i in range(1, int(sys.argv[1]) + 1):
    name = f"drill_b1_{i:02}"
    user, _ = User.objects.get_or_create(username=name, defaults={"email": f"{name}@drill.local"})
    password = secrets.token_urlsafe(16)
    user.is_email_verified = user.is_active = True
    user.set_password(password)
    user.save()
    if not Order.objects.filter(user=user).exists():
        cart, _ = Cart.objects.get_or_create(user=user, is_active=True)
        cart.items.all().delete()
        CartItem.objects.create(cart=cart, product_id=PRODUCT, quantity=1)
        OrderService.create_order_hybrid(user, cart, **SHIPPING)
    orders = list(Order.objects.filter(user=user).values_list("id", flat=True))
    customers.append({"username": name, "password": password, "id": user.id, "orders": orders})
print("CUSTOMERS " + json.dumps(customers))
