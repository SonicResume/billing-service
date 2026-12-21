AVA_PRODUCT_ID = "prod_VqixOrgPNJuuK0"

AVA_PLANS = {
    "day": {
        "price_id": "price_1Up1V7PE4wCsfg73HLWiHl9l",
        "amount": 499,
        "mode": "payment",
        "duration_hours": 24,
    },
    "monthly": {
        "price_id": "price_1Up1cpPE4wCsfg73A2ry5t9Z",
        "amount": 1999,
        "mode": "subscription",
        "interval": "month",
    },
    "annual": {
        "price_id": "price_1Up1cpPE4wCsfg73V91rCIp6",
        "amount": 19999,
        "mode": "subscription",
        "interval": "year",
    },
}


def validate_price(plan_key, price):
    plan = AVA_PLANS[plan_key]

    if (
        price["id"] != plan["price_id"]
        or price["product"] != AVA_PRODUCT_ID
        or price["currency"] != "cad"
        or price["unit_amount"] != plan["amount"]
        or not price["active"]
    ):
        raise ValueError("Incorrect AVA Stripe price configuration")

    recurring = price.get("recurring")

    if plan["mode"] == "payment":
        if price["type"] != "one_time" or recurring:
            raise ValueError("Day pass must be a one-time payment")
    else:
        if (
            price["type"] != "recurring"
            or not recurring
            or (
                (recurring["interval"], recurring["interval_count"])
                not in (
                    {("year", 1), ("month", 12)}
                    if plan_key == "annual"
                    else {("month", 1)}
                )
            )
        ):
            raise ValueError("Incorrect AVA subscription interval")

    return plan
