"""Fills the website with made-up shops and workers, for a demo. Safe to run again.

Their numbers cannot exist, so nobody is ever rung on them: DEMO_SHOP_PHONE rings instead, and whoever
answers it plays the shop. Without DEMO_SHOP_PHONE they are listed and never rung.

    uv run --env-file .env python -m scripts.demo_shops [areas]
"""

import secrets
import sys

from app import clock, db
from app.config import DEMO_SHOPS
from app.web.auth import hash_password

AREAS = "Kochi, Ernakulam, Aluva, Kakkanad, Edappally"
SHOPS = {
    "groceries": [
        ("Morning Basket Supermarket", "Every day, 7 to 10"),
        ("Green Leaf Vegetables", "Every day, 6 to 9"),
        ("Corner Kirana Store", "Every day, 7 to 9"),
        ("Fresh Fold Supermarket", "Every day, 8 to 10"),
        ("Daily Milk and Bread", "Every day, 5 to 9"),
    ],
    "pharmacy": [
        ("Blue Lane Pharmacy", "Every day, 8 to 10"),
        ("Night Lamp Medicals", "Open all night"),
        ("Good Hope Pharmacy", "Every day, 8 to 9"),
        ("Riverside Medicals", "Monday to Saturday, 9 to 9"),
    ],
    "electrician": [
        ("Bright Spark Electricals", "Every day, 8 to 8"),
        ("Switch and Wire Works", "Monday to Saturday, 9 to 7"),
        ("Home Current Services", "Every day, 9 to 9"),
    ],
    "plumber": [
        ("Clear Flow Plumbing", "Every day, 8 to 8"),
        ("Tap and Pipe Services", "Monday to Saturday, 8 to 6"),
        ("Quick Fix Plumbers", "Every day, 7 to 9"),
    ],
    "clinic": [
        ("Hill View Family Clinic", "Monday to Saturday, 9 to 6"),
        ("Gentle Smile Dental Clinic", "Monday to Saturday, 10 to 7"),
        ("Clear Sight Eye Clinic", "Monday to Friday, 9 to 5"),
    ],
    "salon": [
        ("Home Visit Hair Salon", "Every day, 9 to 7"),
        ("Neat Cut Barbers", "Tuesday to Sunday, 8 to 8"),
    ],
    "taxi": [
        ("Easy Seat Taxi", "Open all night"),
        ("Backwater Cabs", "Every day, 5 to 11"),
        ("Town Auto Service", "Every day, 6 to 10"),
    ],
    "cook": [
        ("Home Meals Kitchen", "Every day, 6 to 8"),
        ("Tidy House Cleaning", "Monday to Saturday, 8 to 5"),
        ("Kind Hands Home Help", "Every day, 7 to 7"),
    ],
    "repairs": [
        ("Fridge and Washer Repair", "Monday to Saturday, 9 to 7"),
        ("Old Radio and TV Repair", "Monday to Saturday, 10 to 6"),
        ("Mixer and Fan Workshop", "Every day, 9 to 6"),
    ],
    "other": [
        ("Little Post Courier", "Monday to Saturday, 9 to 6"),
        ("Garden Care Services", "Every day, 7 to 5"),
        ("Gas Cylinder Delivery", "Monday to Saturday, 8 to 6"),
    ],
}


def add(tx: db.Tx, areas: str = AREAS) -> int:
    """How many were not there yet. They count as greeted: there is nobody to say hello to."""
    nobody_knows = hash_password(secrets.token_urlsafe(32))
    shops = [(kind, *shop) for kind, of_kind in SHOPS.items() for shop in of_kind]
    return sum(
        tx.execute(
            "insert into providers (name, kind, phone, areas, hours, greeted_at, password_hash)"
            " values (%s, %s, %s, %s, %s, %s, %s) on conflict (phone) do nothing",
            [name, kind, f"{DEMO_SHOPS}{n:02}", areas, hours, clock.now(), nobody_knows],
        ).rowcount
        for n, (kind, name, hours) in enumerate(shops)
    )


if __name__ == "__main__":
    with db.transaction() as tx:
        print("added", add(tx, *sys.argv[1:2]), "made-up shops")
