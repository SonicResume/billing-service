import time

from ava_plans import AVA_PLANS


def calculate_access(plan, payment, now=None):
    now = int(time.time()) if now is None else now

    result = {
        "app": "ava-workspace",
        "plan": "free",
        "active": False,
        "expires_at": None,
    }

    if plan not in AVA_PLANS:
        return result

    expected = AVA_PLANS[plan]

    if payment.get("price_id") != expected["price_id"]:
        return result

    if plan == "day":
        paid_at = payment.get("paid_at")

        if (
            payment.get("payment_status") != "paid"
            or not isinstance(paid_at, int)
            or not 0 < paid_at <= now
            or payment.get("refunded")
            or payment.get("disputed")
        ):
            return result

        expires_at = paid_at + 86400

        if now < expires_at:
            result.update(
                plan="day",
                active=True,
                expires_at=expires_at,
            )

    elif payment.get("subscription_status") == "active":
        result.update(
            plan=plan,
            active=True,
        )

    return result
