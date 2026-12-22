"""Runs inside the shop's image (slow_toss.py): pay for orders the way its API does.

    python - <seconds between payments> <order id,order id,...>  < shop_payments.py

The payments are created first, then confirmed one by one at a steady pace. The API
allows only a few a minute; the service call behind it is the same. Prints one JSON line
when it is about to start and one for each payment.
"""

import json
import os
import sys
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django.setup()

from django.conf import settings  # noqa: E402
from shopping.models.order import Order  # noqa: E402
from shopping.services.payment_service import PaymentService  # noqa: E402

if settings.TOSS_BASE_URL != "http://mock:8400":
    raise SystemExit("this is not the fake Toss")
every, ids = float(sys.argv[1]), [int(i) for i in sys.argv[2].split(",")]
orders = Order.objects.select_related("user").in_bulk(ids)
payments = [(orders[i], PaymentService.create_payment(orders[i])) for i in ids]

print(json.dumps({"ready": time.time()}), flush=True)
first = time.monotonic()
for n, (order, payment) in enumerate(payments):
    time.sleep(max(0.0, first + n * every - time.monotonic()))
    at = time.time()
    PaymentService.confirm_payment_async(payment, f"drill_b6_{payment.id}", order.id, int(payment.amount), order.user)
    print(json.dumps({"order": order.id, "key": f"drill_b6_{payment.id}", "sent": at}), flush=True)
