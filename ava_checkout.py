import os
import hmac
import time
import uuid
import hashlib

from fastapi import HTTPException, Request
from pydantic import BaseModel
from ava_plans import AVA_PLANS, validate_price
from ava_entitlements import calculate_access


class AccountRequest(BaseModel):
    user_id: str


class CheckoutRequest(AccountRequest):
    email: str
    plan: str
    request_id: str = ""


def authorize(request):
    secret = os.getenv("AVA_BILLING_SECRET", "")
    supplied = request.headers.get("X-AVA-Billing-Key", "")

    if len(secret) < 32 or not hmac.compare_digest(secret, supplied):
        raise HTTPException(401, "Unauthorized billing request")


def register_ava_checkout(app, stripe, db, firestore):

    def account_ref(uid):
        return db.collection("app_subscriptions").document(
            uid
        ).collection("apps").document("ava-workspace")

    def account_id(user_id):
        if not user_id or len(user_id) > 200:
            raise HTTPException(400, "Invalid account")
        return "ava-" + hashlib.sha256(user_id.encode()).hexdigest()

    @firestore.transactional
    def reserve(transaction, ref, previous, record):
        current = ref.get(transaction=transaction).to_dict() or {}

        if (
            current.get("attempt") != previous.get("attempt")
            or current.get("session") != previous.get("session")
        ):
            raise HTTPException(409, "Checkout changed. Please retry.")

        transaction.set(ref, record)
        return record

    @firestore.transactional
    def bind(transaction, ref, attempt, session_id):
        current = ref.get(transaction=transaction).to_dict() or {}

        if current.get("attempt") != attempt:
            return False

        if current.get("session") not in (None, session_id):
            raise HTTPException(409, "Checkout mismatch")

        transaction.update(ref, {"session": session_id})
        return True

    def inspect_payment(uid, record):
        empty = calculate_access("", {})

        if not record.get("session"):
            return empty, None, not record.get("attempt")

        session = stripe.checkout.Session.retrieve(record["session"])
        metadata = session.get("metadata") or {}
        plan = record["requestedPlan"]

        if (
            metadata.get("app") != "ava-workspace"
            or metadata.get("uid") != uid
            or metadata.get("attempt") != record["attempt"]
            or metadata.get("plan") != plan
            or session.mode != AVA_PLANS[plan]["mode"]
        ):
            raise HTTPException(409, "Invalid checkout ownership")

        if session.status == "expired":
            return empty, session, True

        if session.status != "complete":
            return empty, session, False

        items = stripe.checkout.Session.list_line_items(
            session.id, limit=2
        ).data

        if (
            len(items) != 1
            or items[0].quantity != 1
            or items[0].price.id != AVA_PLANS[plan]["price_id"]
        ):
            raise HTTPException(409, "Invalid payment price")

        payment = {"price_id": items[0].price.id}

        if plan == "day":
            if session.payment_status != "paid":
                return empty, session, False

            intent = stripe.PaymentIntent.retrieve(
                session.payment_intent,
                expand=["latest_charge"]
            )
            charge = intent.latest_charge

            if not charge or not charge.paid or not charge.captured:
                return empty, session, False

            payment.update(
                payment_status="paid",
                paid_at=charge.created,
                refunded=bool(charge.amount_refunded),
                disputed=bool(charge.disputed),
            )

            access = calculate_access(plan, payment)

            return access, session, not access["active"]

        subscription = stripe.Subscription.retrieve(
            session.subscription
        )

        sub_items = subscription["items"]["data"]

        if (
            len(sub_items) != 1
            or sub_items[0]["price"]["id"] != payment["price_id"]
        ):
            raise HTTPException(409, "Invalid subscription price")

        payment["subscription_status"] = subscription.status

        access = calculate_access(plan, payment)
        access["cancelAtPeriodEnd"] = bool(
            subscription.get("cancel_at_period_end")
        )
        access["subscriptionStatus"] = subscription.status

        replaceable = subscription.status in (
            "canceled", "incomplete_expired"
        )
        return access, session, replaceable

    @app.post("/ava/v1/status")
    def status(data: AccountRequest, request: Request):
        authorize(request)

        uid = account_id(data.user_id)
        record = account_ref(uid).get().to_dict() or {}
        access, _, _ = inspect_payment(uid, record)

        return access

    @app.post("/ava/v1/checkout")
    def checkout(data: CheckoutRequest, request: Request):
        authorize(request)

        if os.getenv("AVA_BILLING_ENABLED") != "1":
            raise HTTPException(503, "AVA checkout not enabled")

        if data.plan not in AVA_PLANS:
            raise HTTPException(400, "Unknown AVA plan")

        if "@" not in data.email or len(data.email) > 254:
            raise HTTPException(400, "Account email required")

        plan = AVA_PLANS[data.plan]
        price = stripe.Price.retrieve(plan["price_id"])

        try:
            validate_price(data.plan, price)
        except ValueError:
            raise HTTPException(503, "Invalid AVA pricing")

        live_allowed = os.getenv("AVA_STRIPE_LIVE") == "1"
        if bool(price.livemode) != live_allowed:
            raise HTTPException(503, "Stripe mode mismatch")

        uid = account_id(data.user_id)
        ref = account_ref(uid)
        record = ref.get().to_dict() or {}

        access, session, replaceable = inspect_payment(uid, record)

        if access["active"]:
            raise HTTPException(409, "You already have paid access")

        if session and session.status == "open":
            if record["requestedPlan"] == data.plan:
                return {"url": session.url}
            raise HTTPException(409, "Complete your pending checkout first")

        if record.get("attempt") and not record.get("session"):
            if record["requestedPlan"] != data.plan:
                raise HTTPException(409, "A checkout is pending")

            if time.time() - record["created"] > 1500:
                raise HTTPException(
                    409, "Pending checkout requires reconciliation"
                )

        elif replaceable:
            public_url = os.getenv("AVA_PUBLIC_URL", "").rstrip("/")

            if public_url not in (
                "https://ava-workspace.vercel.app",
                "https://chat.justiceoncall.ca",
            ):
                raise HTTPException(503, "AVA return URL not configured")

            record = reserve(
                db.transaction(),
                ref,
                record,
                {
                    "app": "ava-workspace",
                    "attempt": uuid.uuid4().hex,
                    "created": int(time.time()),
                    "requestedPlan": data.plan,
                    "email": data.email,
                    "returnUrl": public_url,
                    "session": None,
                },
            )
        else:
            raise HTTPException(409, "Existing payment requires attention")

        metadata = {
            "app": "ava-workspace",
            "uid": uid,
            "attempt": record["attempt"],
            "plan": data.plan,
        }

        options = (
            {"subscription_data": {"metadata": metadata}}
            if plan["mode"] == "subscription"
            else {"payment_intent_data": {"metadata": metadata}}
        )

        session = stripe.checkout.Session.create(
            idempotency_key="ava-" + record["attempt"],
            mode=plan["mode"],
            payment_method_types=["card"],
            customer_email=record["email"],
            client_reference_id=uid,
            line_items=[{
                "price": plan["price_id"],
                "quantity": 1,
            }],
            metadata=metadata,
            expires_at=record["created"] + 3600,
            success_url=record["returnUrl"] + "/pricing?checkout=success",
            cancel_url=record["returnUrl"] + "/pricing",
            **options,
        )

        if not bind(db.transaction(), ref, record["attempt"], session.id):
            raise HTTPException(409, "Checkout reservation changed")

        return {"url": session.url}


    @firestore.transactional
    def consume_free(transaction, ref):
        record = ref.get(transaction=transaction).to_dict() or {}
        used = int(record.get("messagesUsed", 0))

        if used >= 10:
            raise HTTPException(402, "Free message limit reached")

        transaction.set(
            ref,
            {"messagesUsed": used + 1},
            merge=True
        )

        return 9 - used

    @app.post("/ava/v1/consume")
    def consume(data: AccountRequest, request: Request):
        authorize(request)

        uid = account_id(data.user_id)
        record = account_ref(uid).get().to_dict() or {}

        access, _, _ = inspect_payment(uid, record)

        if access["active"]:
            return {"allowed": True, "plan": access["plan"]}

        ref = db.collection("ava_usage").document(uid)
        remaining = consume_free(db.transaction(), ref)

        return {
            "allowed": True,
            "plan": "free",
            "remaining": remaining
        }


    @app.post("/ava/v1/cancel")
    def cancel(data: AccountRequest, request: Request):
        authorize(request)

        uid = account_id(data.user_id)
        record = account_ref(uid).get().to_dict() or {}
        access, session, _ = inspect_payment(uid, record)

        if not session or session.mode != "subscription":
            raise HTTPException(409, "No recurring subscription")

        if not session.subscription:
            raise HTTPException(409, "No subscription found")

        subscription = stripe.Subscription.modify(
            session.subscription,
            cancel_at_period_end=True
        )

        return {
            "ok": True,
            "cancelAtPeriodEnd": subscription.cancel_at_period_end
        }

    def handle_ava_event(event):
        obj = event.data.object
        metadata = obj.get("metadata") or {}

        if metadata.get("app") != "ava-workspace":
            return False

        if event.type in (
            "checkout.session.completed",
            "checkout.session.expired",
        ):
            uid = metadata.get("uid", "")
            attempt = metadata.get("attempt")

            if uid.startswith("ava-") and len(uid) == 68 and attempt:
                bind(
                    db.transaction(),
                    account_ref(uid),
                    attempt,
                    obj.id,
                )

        return True

    return handle_ava_event
