"""Runs inside the shop's image (set_demo_password.sh). Prints user names only."""

import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django.setup()

from django.conf import settings  # noqa: E402
from shopping.models.user import User  # noqa: E402

DEMO = "probe_buyer"  # probes/shop_duplicate_return.py
OTHERS = ("probe_buyer2", "eval_customer")  # tests/integration, evals/seed_real_shop.py

# The server's compose file calls the database "db"; the original is on another network.
if settings.DATABASES["default"]["HOST"] != "db":
    sys.exit("not the copied database")

user = User.objects.get(username=DEMO)
user.set_password(os.environ["DEMO_SHOP_PASSWORD"])
user.save(update_fields=["password"])
print(f"{DEMO}: new password")
for user in User.objects.filter(username__in=OTHERS):
    user.set_unusable_password()
    user.save(update_fields=["password"])
    print(f"{user.username}: no login")
