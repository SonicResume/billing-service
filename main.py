from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import stripe
import os
import json

import firebase_admin
from firebase_admin import credentials, firestore
from dotenv import load_dotenv


# -----------------------------
# INIT
# -----------------------------
load_dotenv()

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET")


# -----------------------------
# FIREBASE INIT
# -----------------------------
firebase_key = os.getenv("FIREBASE_SERVICE_ACCOUNT")

if not firebase_key:
    raise RuntimeError(
        "Missing FIREBASE_SERVICE_ACCOUNT environment variable"
    )

try:
    firebase_credentials = json.loads(firebase_key)
except json.JSONDecodeError:
    raise RuntimeError(
        "FIREBASE_SERVICE_ACCOUNT must be valid JSON"
    )


if not firebase_admin._apps:
    cred = credentials.Certificate(firebase_credentials)
    firebase_admin.initialize_app(cred)


db = firestore.client()


# -----------------------------
# PLANS
# -----------------------------
WRITER_PRICE_MAP = {
    "price_1UrV2xPE4wCsfg73GYyUFa8F": {"plan": "pro", "credits": 150},
    "price_1UrV6yPE4wCsfg73v2btA5Le": {"plan": "business", "credits": 500},
    "price_1UrV84PE4wCsfg73BufS9XQj": {"plan": "premium", "credits": 999999}
}

PRICE_MAP = {
    "price_1UkJyaPE4wCsfg735ub4BPlF": {"plan": "pro", "credits": 150},

    "price_1TbF9BPE4wCsfg732ScUJfmc": {
        "plan": "pro",
        "credits": 150
    },

    "price_1TnzrFPE4wCsfg73xSOMZNuH": {
        "plan": "business",
        "credits": 500
    },

    "price_1TGwAJPE4wCsfg73gMQlv8Ph": {
        "plan": "premium",
        "credits": 999999
    }
}


# -----------------------------
# HEALTH
# -----------------------------
@app.get("/")
def root():
    return {
        "status": "billing service running"
    }


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "billing-service"
    }


# -----------------------------
# PRICES
# -----------------------------
@app.get("/prices")
def prices():
    return PRICE_MAP


# -----------------------------
# FIRESTORE HELPERS
# -----------------------------
def get_user_ref(email):

    users = (
        db.collection("users")
        .where("email", "==", email)
        .stream()
    )

    for user in users:
        return user.reference

    return db.collection("users").document()


def update_user_plan(email, plan, credits):

    ref = get_user_ref(email)

    ref.set(
        {
            "email": email,
            "plan": plan,
            "credits": credits,
            "updatedAt": firestore.SERVER_TIMESTAMP
        },
        merge=True
    )


def event_exists(event_id):

    return (
        db.collection("stripe_events")
        .document(event_id)
        .get()
        .exists
    )


def save_event(event_id):

    db.collection("stripe_events").document(event_id).set(
        {
            "done": True,
            "createdAt": firestore.SERVER_TIMESTAMP
        }
    )

# -----------------------------
# STRIPE WEBHOOK
# -----------------------------

from ava_checkout import register_ava_checkout

handle_ava_event = register_ava_checkout(app, stripe, db, firestore)


@app.post("/stripe-webhook")
async def stripe_webhook(request: Request):

    payload = await request.body()
    signature = request.headers.get("stripe-signature")

    import logging
    logger = logging.getLogger("uvicorn.error")

    event = None

    if not signature:
        logger.warning("Stripe webhook: missing signature header")
        raise HTTPException(400, "Missing Stripe signature")

    for name, secret in (
        ("PRIMARY", WEBHOOK_SECRET),
        ("NOAH", os.getenv("NOAH_STRIPE_WEBHOOK_SECRET"))
    ):
        if not secret:
            logger.warning("Stripe webhook: %s secret missing", name)
            continue

        try:
            event = stripe.Webhook.construct_event(
                payload, signature, secret.strip()
            )
            logger.info(
                "Stripe webhook verified: %s event=%s type=%s",
                name, event.id, event.type
            )
            break

        except stripe.SignatureVerificationError:
            logger.warning(
                "Stripe webhook: %s signature mismatch", name
            )
            continue

        except ValueError:
            logger.warning("Stripe webhook: invalid payload")
            raise HTTPException(400, "Invalid webhook payload")

    if event is None:
        logger.error("Stripe webhook: all signature checks failed")
        raise HTTPException(400, "Invalid Stripe signature")

    if handle_ava_event(event):
        return {"ok": True}

    if handle_app_event(event):
        return {"ok": True}

    event_id = event.id


    if event_exists(event_id):
        return {
            "status": "duplicate"
        }


    if event.type == "checkout.session.completed":

        session = event.data.object

        email = None

        if session.customer_details:
            email = session.customer_details.email

        if not email:
            email = session.customer_email


        metadata = session.metadata

        price_id = None

        if metadata:
            try:
                price_id = metadata["price_id"]
            except KeyError:
                save_event(event_id)
                return {
                    "error": "Missing price_id"
                }


        if email and price_id in PRICE_MAP:

            plan_data = PRICE_MAP[price_id]

            update_user_plan(
                email,
                plan_data["plan"],
                plan_data["credits"]
            )


    save_event(event_id)


    return {
        "ok": True
    }

# -----------------------------
# CREATE CHECKOUT
# -----------------------------
@app.post("/create-checkout")
async def create_checkout(request: Request):

    data = await request.json()

    price_id = data.get("price_id")
    email = data.get("email")

    if not price_id or not email:
        raise HTTPException(
            status_code=400,
            detail="missing data"
        )

    if price_id not in PRICE_MAP:
        raise HTTPException(
            status_code=400,
            detail="invalid price"
        )

    success_url = data.get(
        "success_url",
        "https://language.sonicresume.com/success"
    )

    cancel_url = data.get(
        "cancel_url",
        "https://language.sonicresume.com/pricing"
    )

    session = stripe.checkout.Session.create(

        mode="subscription",

        payment_method_types=[
            "card"
        ],

        line_items=[
            {
                "price": price_id,
                "quantity": 1
            }
        ],

        customer_email=email,

        metadata={
            "price_id": price_id,
            "plan": PRICE_MAP[price_id]["plan"],
            "email": email
        },

        success_url=
        f"{success_url}?session_id={{CHECKOUT_SESSION_ID}}",

        cancel_url=cancel_url
    )

    return {
        "url": session.url
    }
# -----------------------------
# USER STATUS
# -----------------------------
@app.get("/user/{email}")
def user_status(email: str):


    users = (
        db.collection("users")
        .where("email", "==", email)
        .stream()
    )


    for user in users:

        return user.to_dict()


    return {

        "email": email,

        "plan": "free",

        "credits": 0

    }

# -----------------------------
# VERIFY PAYMENT
# -----------------------------
@app.get("/verify-payment")
def verify_payment(session_id: str):

    try:
        session = stripe.checkout.Session.retrieve(
            session_id
        )

        if session.payment_status == "paid":

            email = None

            if session.customer_details:
                email = session.customer_details.email

            if not email:
                email = session.customer_email


            metadata = session.metadata

            if metadata and metadata.get("app"):
                return {
                    "success": False,
                    "message": "Use authenticated app subscription status"
                }


            price_id = metadata.get("price_id")

            if email and price_id in PRICE_MAP:

                plan_data = PRICE_MAP[price_id]

                update_user_plan(
                    email,
                    plan_data["plan"],
                    plan_data["credits"]
                )


            return {
                "success": True,
                "message": "Payment verified"
            }


        return {
            "success": False,
            "message": "Payment not completed"
        }


    except Exception as e:

        return {
            "success": False,
            "message": str(e)
        }

# NOAH APP SUBSCRIPTIONS
from firebase_admin import auth as firebase_auth

APP_URLS = {
    "noah-ai-writer": "https://writer.sonicresume.com",
    "noah-resume": "https://noah-resume.vercel.app",
    "scamcheck": "https://srg-scam-check-u12f.vercel.app",
    "noah-workspace": "https://noah.sonicresume.com",
    "noah-commerce": "https://noah-commerce.vercel.app",
    "noah-translate": "https://noah-translations.vercel.app"
}


def authenticated_user(request: Request):
    header = request.headers.get("Authorization", "")

    if not header.startswith("Bearer "):
        raise HTTPException(401, "Authentication required")

    try:
        return firebase_auth.verify_id_token(
            header[7:], check_revoked=True
        )
    except Exception:
        raise HTTPException(401, "Invalid authentication")


def require_admin(request: Request):
    user = authenticated_user(request)
    allowed = {
        uid.strip()
        for uid in os.getenv("ADMIN_UIDS", "").split(",")
        if uid.strip()
    }

    email_admin = (
        user.get("email_verified") is True
        and str(user.get("email", "")).strip().lower()
        == "lubeliafrag@gmail.com"
    )

    if user.get("uid") not in allowed and not email_admin:
        raise HTTPException(403, "Administrator access required")

    return user


def app_subscription_ref(uid, app_id):
    if app_id == "noah-workspace":
        app_id = "noah-resume"
    return (
        db.collection("app_subscriptions")
        .document(uid)
        .collection("apps")
        .document(app_id)
    )



@firestore.transactional
def consume_scamcheck_credit(transaction, ref):
    data = ref.get(transaction=transaction).to_dict() or {}

    if data.get("accountDeleted") or data.get("deletionPending"):
        raise HTTPException(403, "Account closed")

    if data.get("subscriptionStatus") in ("active", "trialing"):
        return {"allowed": True, "unlimited": True}

    used = int(data.get("freeAuditsUsed", 0))

    if used >= 20:
        raise HTTPException(
            402,
            "Your 20 free checks are exhausted. Upgrade to continue."
        )

    transaction.set(
        ref,
        {"freeAuditsUsed": used + 1},
        merge=True
    )

    return {
        "allowed": True,
        "unlimited": False,
        "remaining": 19 - used
    }


@app.post("/apps/scamcheck/consume-credit")
def scamcheck_consume_credit(request: Request):
    user = authenticated_user(request)
    ref = app_subscription_ref(user["uid"], "scamcheck")
    return consume_scamcheck_credit(db.transaction(), ref)



@firestore.transactional
def consume_writer_credit(transaction, ref, request_id, action, daily_limit=5):
    import time

    operation = ref.collection("writerOperations").document(request_id)
    data = ref.get(transaction=transaction).to_dict() or {}
    previous = operation.get(transaction=transaction).to_dict()

    if action == "refund":
        if not previous:
            return {"refunded": False}

        if previous.get("status") == "refunded":
            return {"refunded": True}

        if previous.get("status") != "reserved":
            raise HTTPException(409, "Operation already finalized")

        free = previous.get("creditKind") == "free"
        period_key = "writerFreeCreditDay" if free else "writerCreditPeriod"
        used_key = "writerFreeCreditsUsed" if free else "writerCreditsUsed"

        if data.get(period_key) == previous.get("period"):
            transaction.update(ref, {
                used_key: max(0, int(data.get(used_key, 0)) - 1)
            })

        transaction.update(operation, {"status": "refunded"})
        return {"refunded": True}

    if action == "commit":
        if not previous:
            raise HTTPException(404, "Reservation not found")

        if previous.get("status") == "refunded":
            raise HTTPException(409, "Reservation refunded")

        transaction.update(operation, {"status": "committed"})
        return {"committed": True}

    if data.get("accountDeleted") or data.get("deletionPending"):
        raise HTTPException(403, "Account unavailable")

    if data.get("subscriptionStatus") not in ("active", "trialing"):
        if (
            data.get("app", "noah-ai-writer") != "noah-ai-writer"
            or data.get("checkoutReservation")
            or data.get("plan", "free") != "free"
            or data.get("stripeSubscriptionId")
            or data.get("subscriptionStatus", "inactive") != "inactive"
        ):
            raise HTTPException(403, "Invalid free membership")

        day = int(time.time()) // 86400
        limit = daily_limit
        used = (
            max(0, int(data.get("writerFreeCreditsUsed", 0)))
            if data.get("writerFreeCreditDay") == day else 0
        )

        if previous:
            if (
                previous.get("status") != "reserved"
                or previous.get("creditKind") != "free"
                or previous.get("period") != day
            ):
                raise HTTPException(409, "Operation already finalized")

            return {
                "allowed": True,
                "limit": limit,
                "remaining": max(0, limit - used)
            }

        if used >= limit:
            raise HTTPException(402, "Daily free AI credits exhausted")

        transaction.set(ref, {
            "writerFreeCreditDay": day,
            "writerFreeCreditsUsed": used + 1
        }, merge=True)

        transaction.set(operation, {
            "status": "reserved",
            "creditKind": "free",
            "period": day,
            "createdAt": firestore.SERVER_TIMESTAMP
        })

        return {
            "allowed": True,
            "limit": limit,
            "remaining": limit - used - 1
        }

    membership = WRITER_PRICE_MAP.get(data.get("priceId"), {})

    if (
        data.get("app") != "noah-ai-writer"
        or data.get("checkoutReservation")
        or not data.get("stripeSubscriptionId")
        or membership.get("plan") != data.get("plan")
    ):
        raise HTTPException(403, "Invalid Writer subscription")

    limit = membership.get("credits")

    if limit is None:
        raise HTTPException(403, "Invalid membership")

    start = int(data.get("currentPeriodStart") or 0)
    end = int(data.get("currentPeriodEnd") or 0)

    if not start or not start <= time.time() < end:
        raise HTTPException(503, "Billing period requires synchronization")

    used = 0
    if data.get("writerCreditPeriod") == start:
        used = int(data.get("writerCreditsUsed", 0))

    if previous:
        if (
            previous.get("status") != "reserved"
            or previous.get("period") != start
            or previous.get("creditKind", "paid") != "paid"
        ):
            raise HTTPException(409, "Operation already finalized")

        return {
            "allowed": True,
            "remaining": max(0, limit - used)
        }

    if used >= limit:
        raise HTTPException(402, "Monthly AI credits exhausted")

    transaction.set(ref, {
        "writerCreditPeriod": start,
        "writerCreditsUsed": used + 1
    }, merge=True)

    transaction.set(operation, {
        "status": "reserved",
        "period": start,
        "createdAt": firestore.SERVER_TIMESTAMP
    })

    return {
        "allowed": True,
        "limit": limit,
        "remaining": limit - used - 1
    }


def require_writer_service(request: Request):
    import re
    import hashlib

    key = request.headers.get("X-NOAH-Writer-API-Key", "")

    if not re.fullmatch(r"noah_[a-f0-9]{64}", key):
        raise HTTPException(401, "Writer API key required")

    digest = hashlib.sha256(key.encode()).hexdigest()

    docs = db.collection("noah_api_keys").where(
        "hash", "==", digest
    ).limit(1).stream()

    for doc in docs:
        data = doc.to_dict()

        if (
            data.get("active") is True
            and data.get("name", "").strip().rstrip(".") == "NOAH AI Writer"
        ):
            return

    raise HTTPException(403, "Invalid Writer API key")


@firestore.transactional
def save_writer_period(transaction, ref, expected, start, end):
    current = ref.get(transaction=transaction).to_dict() or {}

    for field in (
        "stripeSubscriptionId", "priceId", "plan",
        "subscriptionStatus", "currentPeriodStart",
        "currentPeriodEnd", "updatedAt"
    ):
        if current.get(field) != expected.get(field):
            raise HTTPException(503, "Subscription changed; retry")

    if (
        current.get("accountDeleted")
        or current.get("deletionPending")
        or current.get("checkoutReservation")
    ):
        raise HTTPException(403, "Account unavailable")

    transaction.update(ref, {
        "currentPeriodStart": start,
        "currentPeriodEnd": end
    })


def ensure_writer_period(ref, uid):
    import time

    data = ref.get().to_dict() or {}

    if (
        data.get("accountDeleted")
        or data.get("deletionPending")
        or data.get("checkoutReservation")
    ):
        raise HTTPException(403, "Account unavailable")

    if data.get("subscriptionStatus") not in ("active", "trialing"):
        raise HTTPException(403, "Active subscription required")

    if (
        data.get("app") != "noah-ai-writer"
        or data.get("uid") != uid
        or not data.get("stripeSubscriptionId")
        or WRITER_PRICE_MAP.get(data.get("priceId"), {}).get("plan") != data.get("plan")
    ):
        raise HTTPException(403, "Invalid Writer subscription")

    start = int(data.get("currentPeriodStart") or 0)
    end = int(data.get("currentPeriodEnd") or 0)

    if start and start <= time.time() < end:
        return

    sid = data.get("stripeSubscriptionId")

    if not sid:
        raise HTTPException(403, "Subscription unavailable")

    try:
        sub = stripe_dict(stripe.Subscription.retrieve(sid))
    except Exception:
        raise HTTPException(503, "Stripe synchronization unavailable")

    metadata = sub.get("metadata") or {}
    items = sub.get("items", {}).get("data", [])

    if (
        sub.get("id") != sid
        or metadata.get("uid") != uid
        or metadata.get("app") != "noah-ai-writer"
        or sub.get("status") not in ("active", "trialing")
        or len(items) != 1
    ):
        raise HTTPException(403, "Subscription verification failed")

    price = items[0]["price"]["id"]

    if (
        price != data.get("priceId")
        or WRITER_PRICE_MAP.get(price, {}).get("plan") != data.get("plan")
    ):
        raise HTTPException(503, "Subscription requires synchronization")

    start = int(
        items[0].get("current_period_start")
        or sub.get("current_period_start") or 0
    )

    end = int(
        items[0].get("current_period_end")
        or sub.get("current_period_end") or 0
    )

    if not start or not start <= time.time() < end:
        raise HTTPException(503, "Invalid billing period")

    save_writer_period(
        db.transaction(), ref, data, start, end
    )


def recover_writer_reservations(ref):
    from datetime import datetime, timezone, timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)

    operations = (
        ref.collection("writerOperations")
        .where("status", "==", "reserved")
        .limit(100)
        .stream()
    )

    for operation in operations:
        data = operation.to_dict()
        created = data.get("createdAt")

        if created and created < cutoff:
            try:
                consume_writer_credit(
                    db.transaction(),
                    ref,
                    operation.id,
                    "refund"
                )
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise


@app.post("/apps/noah-writer/consume-credit")
def writer_consume_credit(request: Request):
    import re

    require_writer_service(request)
    user = authenticated_user(request)

    request_id = request.headers.get("X-Writer-Request-ID", "")
    action = request.headers.get("X-Writer-Action", "")

    if not re.fullmatch(r"[a-f0-9-]{36}", request_id):
        raise HTTPException(400, "Invalid request ID")

    if action not in ("reserve", "refund", "commit"):
        raise HTTPException(400, "Invalid credit action")

    ref = app_subscription_ref(user["uid"], "noah-ai-writer")

    if action == "reserve":
        data = ref.get().to_dict() or {}

        if data.get("subscriptionStatus") in ("active", "trialing"):
            ensure_writer_period(ref, user["uid"])

        recover_writer_reservations(ref)

    owner = (
        user.get("email_verified") is True
        and str(user.get("email", "")).strip().lower()
        == "lubeliafrag@gmail.com"
    )

    return consume_writer_credit(
        db.transaction(), ref, request_id, action,
        daily_limit=100 if owner else 5
    )


@app.get("/apps/{app_id}/subscription")
def app_subscription(app_id: str, request: Request):
    user = authenticated_user(request)

    if app_id not in APP_URLS:
        raise HTTPException(400, "Unknown application")

    doc = app_subscription_ref(
        user["uid"], app_id
    ).get()

    if app_id == "noah-ai-writer":
        import time

        data = doc.to_dict() or {}

        if data.get("accountDeleted") or data.get("deletionPending"):
            raise HTTPException(403, "Account unavailable")

        membership = WRITER_PRICE_MAP.get(data.get("priceId"), {})
        status = data.get("subscriptionStatus", "inactive")

        active = (
            status in ("active", "trialing")
            and data.get("app") == app_id
            and data.get("uid") == user["uid"]
            and bool(data.get("stripeSubscriptionId"))
            and not data.get("checkoutReservation")
            and bool(membership)
            and membership.get("plan") == data.get("plan")
        )

        start = int(data.get("currentPeriodStart") or 0)
        end = int(data.get("currentPeriodEnd") or 0)
        period_valid = bool(start and start <= time.time() < end)

        limit = membership.get("credits", 0) if active else 0

        used = (
            max(0, int(data.get("writerCreditsUsed", 0)))
            if data.get("writerCreditPeriod") == start
            else 0
        )

        remaining = max(0, limit - used) if period_valid else 0

        if not active:
            if (
                status != "inactive"
                or data.get("app", app_id) != app_id
                or data.get("uid", user["uid"]) != user["uid"]
                or data.get("plan", "free") != "free"
                or data.get("stripeSubscriptionId")
                or data.get("checkoutReservation")
            ):
                raise HTTPException(403, "Membership unavailable")

            day = int(time.time()) // 86400
            free_used = (
                max(0, int(data.get("writerFreeCreditsUsed", 0)))
                if data.get("writerFreeCreditDay") == day else 0
            )
            owner = (
                user.get("email_verified") is True
                and str(user.get("email", "")).strip().lower()
                == "lubeliafrag@gmail.com"
            )
            daily_limit = 100 if owner else 5
            free_remaining = max(0, daily_limit - free_used)

            return {
                "app": app_id,
                "plan": "free",
                "subscriptionStatus": "inactive",
                "credits": free_remaining,
                "dailyCreditLimit": daily_limit,
                "monthlyCreditLimit": 0,
                "creditsUsed": free_used,
                "creditsRemaining": free_remaining,
                "freeCreditsRemaining": free_remaining,
                "billingPeriodValid": True,
                "currentPeriodEnd": (day + 1) * 86400,
                "cancelAtPeriodEnd": False
            }

        return {
            "app": app_id,
            "plan": membership["plan"] if active else "free",
            "subscriptionStatus": status if active else "inactive",
            "credits": remaining,
            "monthlyCreditLimit": limit,
            "creditsUsed": used if active and period_valid else 0,
            "creditsRemaining": remaining,
            "billingPeriodValid": period_valid,
            "currentPeriodEnd": end,
            "cancelAtPeriodEnd": bool(data.get("cancelAtPeriodEnd"))
        }

    if app_id == "scamcheck":
        data = doc.to_dict() or {}
        data.setdefault("app", app_id)
        data.setdefault("plan", "free")
        data.setdefault("subscriptionStatus", "inactive")
        data["freeCreditsRemaining"] = max(
            0, 20 - int(data.get("freeAuditsUsed", 0))
        )
        return data

    if app_id == "noah-translate":
        data = doc.to_dict() or {}

        if data.get("accountDeleted") or data.get("deletionPending"):
            raise HTTPException(403, "Account unavailable")

        if not doc.exists:
            email = user.get("email")

            if email and user.get("email_verified"):
                records = list(
                    db.collection("users")
                    .where("email", "==", email)
                    .limit(2)
                    .stream()
                )

                if len(records) > 1:
                    raise HTTPException(
                        409, "Account records require reconciliation"
                    )

                if records:
                    legacy = records[0].to_dict() or {}

                    for field in (
                        "plan", "credits", "dailyScans",
                        "dailyLimit", "remaining",
                        "subscriptionStatus"
                    ):
                        if field in legacy:
                            data[field] = legacy[field]

        data.setdefault("app", app_id)
        data.setdefault("plan", "free")
        data.setdefault("credits", 0)
        data.setdefault("subscriptionStatus", "unknown")
        return data

    if app_id == "noah-commerce":
        data = doc.to_dict() or {}

        if data.get("accountDeleted") or data.get("deletionPending"):
            raise HTTPException(403, "Account unavailable")

        data.setdefault("app", app_id)
        data.setdefault("plan", "free")
        data.setdefault("subscriptionStatus", "inactive")
        data["uid"] = user["uid"]
        data.pop("credits", None)
        return data

    if doc.exists:
        return doc.to_dict()

    return {
        "app": app_id,
        "plan": "free",
        "credits": 0,
        "subscriptionStatus": "inactive"
    }


@firestore.transactional
def reserve_app_checkout(transaction, ref, price_id):
    import uuid
    import time

    snapshot = ref.get(transaction=transaction)
    data = snapshot.to_dict() or {}

    if data.get("accountDeleted") or data.get("deletionPending"):
        raise HTTPException(409, "Account closed or deletion pending")

    if data.get("subscriptionStatus") in (
        "active", "trialing", "past_due",
        "unpaid", "incomplete", "paused"
    ):
        raise HTTPException(409, "Subscription already exists")

    if data.get("checkoutReservation"):
        if data.get("pendingPriceId") != price_id:
            raise HTTPException(
                409,
                "Please complete your existing checkout before selecting another plan."
            )

        return data["checkoutReservation"]

    key = uuid.uuid4().hex

    transaction.set(ref, {
        "checkoutReservation": key,
        "pendingPriceId": price_id,
        "checkoutReservedAt": int(time.time())
    }, merge=True)

    return key


@firestore.transactional
def release_checkout(transaction, ref, reservation):
    snapshot = ref.get(transaction=transaction)
    data = snapshot.to_dict() or {}

    if data.get("checkoutReservation") != reservation:
        return False

    transaction.update(ref, {
        "checkoutReservation": firestore.DELETE_FIELD,
        "checkoutSessionId": firestore.DELETE_FIELD,
        "pendingPriceId": firestore.DELETE_FIELD,
        "checkoutReservedAt": firestore.DELETE_FIELD
    })

    return True



@app.post("/apps/{app_id}/cancel")
def cancel_app_subscription(app_id: str, request: Request):
    user = authenticated_user(request)

    if app_id not in ("scamcheck", "noah-commerce"):
        raise HTTPException(400, "Unsupported application")

    ref = app_subscription_ref(user["uid"], app_id)
    saved = ref.get().to_dict() or {}
    subscription_id = saved.get("stripeSubscriptionId")

    if not subscription_id:
        raise HTTPException(404, "No subscription found")

    subscription = stripe_dict(
        stripe.Subscription.retrieve(subscription_id)
    )

    metadata = subscription.get("metadata") or {}

    if (
        metadata.get("uid") != user["uid"]
        or metadata.get("app") != app_id
    ):
        raise HTTPException(403, "Ownership verification failed")

    if subscription.get("status") not in (
        "active", "trialing", "past_due"
    ):
        raise HTTPException(409, "Subscription is not cancellable")

    if not subscription.get("cancel_at_period_end"):
        subscription = stripe_dict(
            stripe.Subscription.modify(
                subscription_id,
                cancel_at_period_end=True
            )
        )

    ref.update({"cancelAtPeriodEnd": True})

    return {
        "status": subscription.get("status"),
        "cancelAtPeriodEnd": True,
        "message": "Cancellation scheduled."
    }



@firestore.transactional
def reserve_account_deletion(transaction, ref):
    saved = ref.get(transaction=transaction).to_dict() or {}

    if saved.get("accountDeleted"):
        return saved

    if saved.get("checkoutReservation"):
        raise HTTPException(409, "Resolve pending checkout first")

    transaction.set(ref, {
        "deletionPending": True
    }, merge=True)

    return saved


@app.post("/apps/scamcheck/close-account")
def close_scamcheck_account(request: Request):
    import time

    user = authenticated_user(request)

    if time.time() - user.get("auth_time", 0) > 300:
        raise HTTPException(403, "Please sign in again")

    ref = app_subscription_ref(user["uid"], "scamcheck")

    email = (user.get("email") or "").strip().lower()

    if not email or not user.get("email_verified"):
        raise HTTPException(
            403, "Verify your email before closing your account"
        )

    existing = ref.get().to_dict() or {}

    for doc in db.collection("scamcheck_guest_payments").where(
        "email", "==", email
    ).stream():
        payment = doc.to_dict() or {}
        guest_id = payment.get("subscriptionId")

        if not guest_id:
            raise HTTPException(
                409, "Unresolved payment. Contact billing support."
            )

        guest = stripe_dict(
            stripe.Subscription.retrieve(guest_id)
        )

        metadata = guest.get("metadata") or {}

        if metadata.get("app") != "scamcheck":
            continue

        if guest.get("status") in ("canceled", "incomplete_expired"):
            continue

        if (
            guest_id == existing.get("stripeSubscriptionId")
            and metadata.get("uid") == user["uid"]
        ):
            continue

        raise HTTPException(
            409,
            "Unresolved subscription. Contact billing support before closing your account."
        )

    saved = reserve_account_deletion(db.transaction(), ref)

    if saved.get("accountDeleted"):
        return {"success": True}

    subscription_id = saved.get("stripeSubscriptionId")

    if subscription_id:
        subscription = stripe_dict(
            stripe.Subscription.retrieve(subscription_id)
        )

        metadata = subscription.get("metadata") or {}

        if (
            metadata.get("uid") != user["uid"]
            or metadata.get("app") != "scamcheck"
        ):
            raise HTTPException(403, "Ownership verification failed")

        if subscription.get("status") != "canceled":
            stripe.Subscription.modify(subscription_id, cancel_at_period_end=True)

    ref.set({
        "accountDeleted": True,
        "deletionPending": False,
        "subscriptionStatus": "canceled",
        "plan": "free",
        "credits": 0,
        "deletedAt": firestore.SERVER_TIMESTAMP
    }, merge=True)

    return {"success": True}


@app.post("/apps/{app_id}/checkout")
async def create_app_checkout(app_id: str, request: Request):

    user = authenticated_user(request)

    if app_id not in APP_URLS:
        print("CHECKOUT REJECTED: Unknown application", flush=True)
        raise HTTPException(400, "Unknown application")

    data = await request.json()
    price_id = data.get("price_id")
    if (
        data.get("client") == "noah-ai-writer"
        and app_id != "noah-ai-writer"
    ):
        print("CHECKOUT REJECTED: Use dedicated Writer checkout", flush=True)
        raise HTTPException(400, "Use dedicated Writer checkout")

    writer_checkout = app_id == "noah-ai-writer"

    if app_id == "noah-commerce":
        price_id = "price_1UkJyaPE4wCsfg735ub4BPlF"
    elif price_id == "price_1UkJyaPE4wCsfg735ub4BPlF":
        print("CHECKOUT REJECTED: Price not available for this application", flush=True)
        raise HTTPException(400, "Price not available for this application")

    price_map = WRITER_PRICE_MAP if app_id == "noah-ai-writer" else PRICE_MAP

    if price_id not in price_map:
        print("CHECKOUT REJECTED: Invalid subscription price", flush=True)
        raise HTTPException(400, "Invalid subscription price")

    if (
        app_id == "noah-commerce"
        and price_id != "price_1UkJyaPE4wCsfg735ub4BPlF"
    ):
        raise HTTPException(
            400,
            "NOAH Commerce offers the $19 monthly Pro membership."
        )

    email = user.get("email")
    uid = user["uid"]

    if not email and app_id != "noah-commerce":
        print("CHECKOUT REJECTED: Account email required", flush=True)
        raise HTTPException(400, "Account email required")

    if app_id != "noah-commerce" and not user.get("email_verified"):
        raise HTTPException(403, "Verified email required")

    existing = app_subscription_ref(uid, app_id).get()

    if existing.exists:
        status = existing.to_dict().get("subscriptionStatus")
        if status in ("active", "trialing", "past_due"):
            raise HTTPException(409, "Subscription already exists")

    ref = app_subscription_ref(uid, app_id)
    pending = ref.get().to_dict() or {}
    session_id = pending.get("checkoutSessionId")
    reservation = pending.get("checkoutReservation")

    if session_id and reservation:
        previous = stripe.checkout.Session.retrieve(session_id)

        if previous.status == "open":
            if pending.get("pendingPriceId") != price_id:
                if (
                    app_id in ("noah-commerce", "noah-workspace", "noah-resume")
                    and previous.payment_status == "unpaid"
                    and getattr(previous.metadata, "uid", None) == uid
                    and getattr(previous.metadata, "app", None) == (
                        "noah-resume" if app_id == "noah-workspace" else app_id
                    )
                ):
                    previous = stripe.checkout.Session.expire(session_id)
                else:
                    raise HTTPException(
                        409, "Complete your pending checkout first"
                    )
            else:
                return {"url": previous.url}

        if previous.status == "complete":
            if previous.subscription:
                subscription = stripe.Subscription.retrieve(
                    previous.subscription
                )
                sync_app_subscription(subscription)

            raise HTTPException(
                409, "Checkout already completed. Check your dashboard."
            )

        if previous.status == "expired":
            release_checkout(
                db.transaction(), ref, reservation
            )

    base_url = (
        "https://writer.sonicresume.com"
        if writer_checkout else APP_URLS[app_id]
    )

    if app_id == "noah-workspace":
        app_id = "noah-resume"

    metadata = {
        "uid": uid,
        "app": app_id,
        "price_id": price_id,
        "plan": price_map[price_id]["plan"],
        "email": email or ""
    }

    checkout_key = reserve_app_checkout(
        db.transaction(),
        app_subscription_ref(uid, app_id),
        price_id
    )

    metadata["checkoutReservation"] = checkout_key

    session = stripe.checkout.Session.create(
        idempotency_key=checkout_key,
        mode="subscription",
        payment_method_types=["card"],
        **({"customer_email": email} if email else {}),
        client_reference_id=uid,
        line_items=[
            {"price": price_id, "quantity": 1}
        ],
        metadata=metadata,
        subscription_data={"metadata": metadata},
        success_url=(
            base_url +
            (
                "/success?session_id={CHECKOUT_SESSION_ID}"
                if app_id in ("noah-commerce", "noah-ai-writer") or writer_checkout
                else "/dashboard?session_id={CHECKOUT_SESSION_ID}"
            )
        ),
        cancel_url=base_url + ("/dashboard" if app_id == "noah-ai-writer" else "/account" if app_id == "noah-commerce" else "/pricing")
    )

    app_subscription_ref(uid, app_id).set({
        "checkoutSessionId": session.id
    }, merge=True)

    return {"url": session.url}


# APPLICATION SUBSCRIPTION LIFECYCLE

@firestore.transactional
def save_app_subscription(transaction, ref, values, reservation):
    snapshot = ref.get(transaction=transaction)
    current = snapshot.to_dict() or {}

    if current.get("accountDeleted") or current.get("deletionPending"):
        return False

    current_id = current.get("stripeSubscriptionId")
    incoming_id = values["stripeSubscriptionId"]
    pending = current.get("checkoutReservation")

    if current_id and current_id != incoming_id:
        if not reservation or pending != reservation:
            return False

    if pending and pending != reservation:
        return False

    if pending and pending == reservation:
        values.update({
            "checkoutReservation": firestore.DELETE_FIELD,
            "checkoutSessionId": firestore.DELETE_FIELD,
            "pendingPriceId": firestore.DELETE_FIELD,
            "checkoutReservedAt": firestore.DELETE_FIELD
        })

    transaction.set(ref, values, merge=True)
    return True


def stripe_dict(value):
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "_to_dict_recursive"):
        return value._to_dict_recursive()
    return dict(value)


def sync_app_subscription(subscription):
    subscription = stripe_dict(subscription)


    metadata = subscription.get("metadata") or {}
    uid = metadata.get("uid")
    app_id = metadata.get("app")

    if not uid or app_id not in APP_URLS:
        return False

    items = subscription["items"]["data"]

    if len(items) != 1:
        raise RuntimeError("Unexpected subscription items")

    price_id = items[0]["price"]["id"]

    price_map = WRITER_PRICE_MAP if app_id == "noah-ai-writer" else PRICE_MAP

    if price_id not in price_map:
        raise RuntimeError("Unknown subscription price")

    status = subscription["status"]
    active = status in ("active", "trialing")
    plan = price_map[price_id]

    ref = app_subscription_ref(uid, app_id)

    values = {
        "app": app_id,
        "uid": uid,
        "plan": plan["plan"] if active else "free",
        "subscriptionStatus": status,
        "stripeSubscriptionId": subscription["id"],
        "stripeCustomerId": subscription["customer"],
        "priceId": price_id,
        "cancelAtPeriodEnd": subscription.get(
            "cancel_at_period_end", False
        ),
        "updatedAt": firestore.SERVER_TIMESTAMP
    }

    if app_id in ("noah-resume", "noah-workspace", "noah-ai-writer"):
        period_start = (
            items[0].get("current_period_start")
            or subscription.get("current_period_start")
        )
        period_end = (
            items[0].get("current_period_end")
            or subscription.get("current_period_end")
        )

        if period_start and period_end:
            values["currentPeriodStart"] = int(period_start)
            values["currentPeriodEnd"] = int(period_end)

    save_app_subscription(
        db.transaction(),
        ref,
        values,
        metadata.get("checkoutReservation")
    )

    return True


def handle_app_event(event):

    obj = stripe_dict(event.data.object)
    event_type = event.type

    if event_type == "checkout.session.expired":
        metadata = obj.get("metadata") or {}
        uid = metadata.get("uid")
        app_id = metadata.get("app")
        reservation = metadata.get("checkoutReservation")

        if app_id not in APP_URLS:
            return False

        if uid and reservation:
            release_checkout(
                db.transaction(),
                app_subscription_ref(uid, app_id),
                reservation
            )

        return True

    if event_type == "checkout.session.completed":
        metadata = obj.get("metadata") or {}

        if metadata.get("app") not in APP_URLS:
            return False

        if obj.get("payment_status") not in (
            "paid", "no_payment_required"
        ):
            return True

        record_guest_payment(obj)
        record_noah_guest_payment(obj)

        subscription = stripe.Subscription.retrieve(
            obj["subscription"]
        )

        sync_app_subscription(subscription)
        return True

    if event_type in (
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted"
    ):
        metadata = obj.get("metadata") or {}

        if metadata.get("app") not in APP_URLS:
            return False

        subscription = stripe.Subscription.retrieve(
            obj["id"]
        )

        sync_app_subscription(subscription)
        return True

    return False


@firestore.transactional
def reserve_guest_claim(transaction, ref, price_id, session_id):
    import uuid
    import time

    saved = ref.get(transaction=transaction).to_dict() or {}

    if saved.get("accountDeleted") or saved.get("deletionPending"):
        raise HTTPException(409, "Account closed")

    if saved.get("subscriptionStatus") in (
        "active", "trialing", "past_due",
        "unpaid", "incomplete", "paused"
    ):
        raise HTTPException(409, "Existing subscription found")

    if saved.get("checkoutReservation"):
        if saved.get("checkoutSessionId") != session_id:
            raise HTTPException(409, "Another checkout is pending")
        return saved["checkoutReservation"]

    key = uuid.uuid4().hex

    transaction.set(ref, {
        "checkoutReservation": key,
        "checkoutSessionId": session_id,
        "pendingPriceId": price_id,
        "checkoutReservedAt": int(time.time())
    }, merge=True)

    return key


def record_guest_payment(session):
    metadata = session.get("metadata") or {}
    details = session.get("customer_details") or {}
    email = (details.get("email") or "").strip().lower()

    if (
        metadata.get("app") == "scamcheck"
        and metadata.get("checkout_type") == "guest"
        and session.get("payment_status") == "paid"
        and email
    ):
        db.collection("scamcheck_guest_payments").document(
            session["id"]
        ).set({
            "email": email,
            "subscriptionId": session["subscription"],
            "priceId": metadata["price_id"],
            "updatedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)

@app.post("/apps/scamcheck/public-checkout")
async def scamcheck_public_checkout(request: Request):
    data = await request.json()
    price_id = data.get("price_id")

    allowed_prices = {
        "price_1TbF9BPE4wCsfg732ScUJfmc",
        "price_1TnzrFPE4wCsfg73xSOMZNuH",
        "price_1TGwAJPE4wCsfg73gMQlv8Ph"
    }

    if price_id not in allowed_prices:
        raise HTTPException(400, "Invalid subscription price")

    base_url = APP_URLS["scamcheck"]

    metadata = {
        "app": "scamcheck",
        "price_id": price_id,
        "plan": PRICE_MAP[price_id]["plan"],
        "checkout_type": "guest"
    }

    session = stripe.checkout.Session.create(
        mode="subscription",
        payment_method_types=["card"],
        line_items=[
            {"price": price_id, "quantity": 1}
        ],
        metadata=metadata,
        subscription_data={"metadata": metadata},
        success_url=(
            base_url +
            "/login?session_id={CHECKOUT_SESSION_ID}"
        ),
        cancel_url=base_url + "/pricing"
    )

    return {"url": session.url}



@app.post("/apps/scamcheck/claim-checkout")
async def claim_scamcheck_checkout(request: Request):
    user = authenticated_user(request)

    if not user.get("email_verified"):
        raise HTTPException(403, "Verify your email to activate your subscription")

    data = await request.json()
    session_id = data.get("session_id")

    if not session_id:
        email = (user.get("email") or "").strip().lower()
        if not email:
            raise HTTPException(403, "Verified email required")

        matches = []

        for doc in db.collection("scamcheck_guest_payments").where(
            "email", "==", email
        ).stream():
            candidate = stripe_dict(
                stripe.checkout.Session.retrieve(doc.id)
            )
            meta = candidate.get("metadata") or {}
            details = candidate.get("customer_details") or {}

            if (
                meta.get("app") != "scamcheck"
                or meta.get("checkout_type") != "guest"
                or candidate.get("status") != "complete"
                or candidate.get("payment_status") != "paid"
                or (details.get("email") or "").strip().lower() != email
                or not candidate.get("subscription")
            ):
                continue

            sub = stripe_dict(
                stripe.Subscription.retrieve(candidate["subscription"])
            )
            sub_meta = sub.get("metadata") or {}

            if (
                sub.get("status") in ("active", "trialing")
                and sub_meta.get("app") == "scamcheck"
                and sub_meta.get("uid") in (None, "", user["uid"])
            ):
                matches.append(doc.id)

        if not matches:
            return {"success": False, "found": False}

        if len(matches) > 1:
            raise HTTPException(
                409, "Multiple subscriptions found. Contact billing support."
            )

        session_id = matches[0]

    if not isinstance(session_id, str):
        raise HTTPException(400, "Invalid checkout session")

    session = stripe_dict(
        stripe.checkout.Session.retrieve(session_id)
    )

    metadata = session.get("metadata") or {}

    if metadata.get("app") != "scamcheck":
        raise HTTPException(403, "Invalid application")

    if metadata.get("checkout_type") != "guest":
        raise HTTPException(400, "Invalid checkout type")

    if session.get("status") != "complete" or session.get("payment_status") != "paid":
        raise HTTPException(409, "Payment not completed")

    details = session.get("customer_details") or {}
    paid_email = (details.get("email") or "").strip().lower()
    user_email = (user.get("email") or "").strip().lower()

    if not paid_email or paid_email != user_email:
        raise HTTPException(403, "Sign in with your payment email")

    subscription = stripe_dict(
        stripe.Subscription.retrieve(session["subscription"])
    )

    sub_meta = subscription.get("metadata") or {}

    if sub_meta.get("app") != "scamcheck":
        raise HTTPException(403, "Invalid subscription")

    if sub_meta.get("uid") and sub_meta["uid"] != user["uid"]:
        raise HTTPException(409, "Subscription already claimed")

    if subscription.get("status") not in ("active", "trialing"):
        raise HTTPException(409, "Subscription is not active")

    ref = app_subscription_ref(user["uid"], "scamcheck")
    saved = ref.get().to_dict() or {}

    if saved.get("accountDeleted") or saved.get("deletionPending"):
        raise HTTPException(409, "Account closed")

    if saved.get("stripeSubscriptionId") == subscription["id"]:
        return {"success": True}

    if saved.get("subscriptionStatus") in (
        "active", "trialing", "past_due", "unpaid",
        "incomplete", "paused"
    ):
        raise HTTPException(409, "Existing subscription found")

    record_guest_payment(session)

    reservation = reserve_guest_claim(
        db.transaction(), ref, metadata["price_id"], session_id
    )

    subscription = stripe.Subscription.modify(
        subscription["id"],
        metadata={
            "uid": user["uid"],
            "email": user_email,
            "checkoutReservation": reservation
        }
    )

    sync_app_subscription(subscription)

    confirmed = ref.get().to_dict() or {}

    if confirmed.get("stripeSubscriptionId") != session["subscription"]:
        raise HTTPException(409, "Activation pending")

    return {"success": True}


@app.post("/apps/scamcheck/portal")
def scamcheck_billing_portal(request: Request):
    user = authenticated_user(request)
    ref = app_subscription_ref(user["uid"], "scamcheck")
    saved = ref.get().to_dict() or {}

    if saved.get("accountDeleted") or saved.get("deletionPending"):
        raise HTTPException(403, "Account closed")

    subscription_id = saved.get("stripeSubscriptionId")
    if not subscription_id:
        raise HTTPException(404, "No subscription found")

    subscription = stripe_dict(
        stripe.Subscription.retrieve(subscription_id)
    )

    metadata = subscription.get("metadata") or {}

    if (
        metadata.get("uid") != user["uid"]
        or metadata.get("app") != "scamcheck"
    ):
        raise HTTPException(403, "Ownership verification failed")

    configuration = os.getenv("SCAMCHECK_PORTAL_CONFIGURATION")
    if not configuration:
        raise HTTPException(503, "Billing portal not configured")

    session = stripe.billing_portal.Session.create(
        customer=subscription["customer"],
        configuration=configuration,
        return_url=APP_URLS["scamcheck"] + "/profile"
    )

    return {"url": session.url}



@app.post("/apps/noah-commerce/close-account")
def close_commerce_account(request: Request):
    import time

    user = authenticated_user(request)

    if time.time() - user.get("auth_time", 0) > 300:
        raise HTTPException(403, "Please sign in again")

    ref = app_subscription_ref(user["uid"], "noah-commerce")
    saved = reserve_account_deletion(db.transaction(), ref)

    if saved.get("accountDeleted"):
        return {"success": True, "accountDeleted": True}

    try:
        sid = saved.get("stripeSubscriptionId")

        if sid:
            subscription = stripe_dict(
                stripe.Subscription.retrieve(sid)
            )

            metadata = subscription.get("metadata") or {}

            if (
                metadata.get("uid") != user["uid"]
                or metadata.get("app") != "noah-commerce"
            ):
                raise HTTPException(403, "Ownership verification failed")

            if subscription.get("status") not in (
                "canceled", "incomplete_expired"
            ):
                stripe.Subscription.cancel(sid)

        ref.set({
            "accountDeleted": True,
            "deletionPending": False,
            "subscriptionStatus": "canceled" if sid else "inactive",
            "plan": "free",
            "cancelAtPeriodEnd": False,
            "deletedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)

        return {"success": True, "accountDeleted": True}

    except Exception:
        ref.set({"deletionPending": False}, merge=True)
        raise


@app.post("/apps/noah-commerce/portal")
def commerce_billing_portal(request: Request):
    user = authenticated_user(request)
    ref = app_subscription_ref(user["uid"], "noah-commerce")
    saved = ref.get().to_dict() or {}

    if saved.get("accountDeleted") or saved.get("deletionPending"):
        raise HTTPException(403, "Account closed")

    subscription_id = saved.get("stripeSubscriptionId")
    if not subscription_id:
        raise HTTPException(404, "No subscription found")

    subscription = stripe_dict(
        stripe.Subscription.retrieve(subscription_id)
    )

    metadata = subscription.get("metadata") or {}

    if (
        metadata.get("uid") != user["uid"]
        or metadata.get("app") != "noah-commerce"
    ):
        raise HTTPException(403, "Ownership verification failed")

    configuration = os.getenv("COMMERCE_PORTAL_CONFIGURATION")
    if not configuration:
        raise HTTPException(503, "Billing portal not configured")

    session = stripe.billing_portal.Session.create(
        customer=subscription["customer"],
        configuration=configuration,
        return_url=APP_URLS["noah-commerce"] + "/account"
    )

    return {"url": session.url}


# NOAH WORKSPACE COMMERCIAL BILLING

def noah_owned_subscription(request, product="noah-resume"):
    user = authenticated_user(request)

    if not user.get("email_verified"):
        raise HTTPException(403, "Verified email required")

    matches = []

    for app_id in (product,):
        ref = app_subscription_ref(user["uid"], app_id)
        saved = ref.get().to_dict() or {}

        if saved.get("accountDeleted") or saved.get("deletionPending"):
            continue

        sid = saved.get("stripeSubscriptionId")
        if not sid:
            continue

        sub = stripe_dict(stripe.Subscription.retrieve(sid))
        meta = sub.get("metadata") or {}

        if meta.get("uid") != user["uid"] or meta.get("app") != app_id:
            raise HTTPException(403, "Ownership verification failed")

        if sub.get("status") not in ("canceled", "incomplete_expired"):
            matches.append(sub)

    if len(matches) > 1:
        raise HTTPException(409, "Multiple subscriptions. Contact support")

    return matches[0] if matches else None


@app.get("/commercial/noah-workspace/subscription")
def noah_commercial_subscription(request: Request):
    sub = noah_owned_subscription(request)

    if not sub:
        return {
            "plan": "free",
            "subscriptionStatus": "inactive",
            "paid": False
        }

    items = sub["items"]["data"]

    if len(items) != 1:
        raise HTTPException(409, "Unexpected subscription items")

    item = items[0]
    price = item["price"]
    plan = PRICE_MAP.get(price["id"])

    if not plan:
        raise HTTPException(409, "Unknown subscription price")

    active = sub["status"] in ("active", "trialing")

    return {
        "plan": plan["plan"] if active else "free",
        "subscriptionStatus": sub["status"],
        "paid": active,
        "cancelAtPeriodEnd": sub.get("cancel_at_period_end", False),
        "renewalDate": item.get("current_period_end") or sub.get("current_period_end"),
        "amount": price.get("unit_amount"),
        "currency": price.get("currency"),
        "interval": (price.get("recurring") or {}).get("interval")
    }


@app.post("/commercial/noah-workspace/cancel")
def noah_commercial_cancel(request: Request):
    sub = noah_owned_subscription(request)

    if not sub:
        raise HTTPException(404, "No subscription found")

    if sub["status"] not in ("active", "trialing", "past_due"):
        raise HTTPException(409, "Subscription cannot be canceled here")

    updated = stripe.Subscription.modify(
        sub["id"], cancel_at_period_end=True
    )

    sync_app_subscription(updated)

    return {"success": True, "cancelAtPeriodEnd": True}


@app.post("/commercial/noah-workspace/reactivate")
def noah_commercial_reactivate(request: Request):
    sub = noah_owned_subscription(request)

    if not sub:
        raise HTTPException(404, "No subscription found")

    if sub["status"] not in ("active", "trialing"):
        raise HTTPException(409, "Subscription cannot be reactivated")

    updated = stripe.Subscription.modify(
        sub["id"], cancel_at_period_end=False
    )

    sync_app_subscription(updated)

    return {"success": True, "cancelAtPeriodEnd": False}


@app.post("/commercial/noah-workspace/portal")
def noah_commercial_portal(request: Request):
    sub = noah_owned_subscription(request)

    if not sub:
        raise HTTPException(404, "No subscription found")

    configuration = os.getenv("NOAH_PORTAL_CONFIGURATION")

    if not configuration:
        raise HTTPException(503, "NOAH billing portal not configured")

    # Prevent exposing unrelated subscriptions in the portal.
    for other in stripe.Subscription.list(
        customer=sub["customer"], status="all", limit=100
    ).auto_paging_iter():
        if other.id != sub["id"]:
            raise HTTPException(409, "Shared customer requires billing support")

    session = stripe.billing_portal.Session.create(
        customer=sub["customer"],
        configuration=configuration,
        return_url=APP_URLS["noah-workspace"] + "/dashboard"
    )

    return {"url": session.url}



@app.post("/apps/noah-writer/portal")
def writer_billing_portal(request: Request):
    sub = noah_owned_subscription(request, "noah-ai-writer")

    if not sub:
        raise HTTPException(404, "No subscription found")

    items = sub.get("items", {}).get("data", [])

    if (
        len(items) != 1
        or items[0]["price"]["id"] not in WRITER_PRICE_MAP
    ):
        raise HTTPException(403, "Invalid Writer subscription")

    configuration = os.getenv("WRITER_PORTAL_CONFIGURATION")

    if not configuration:
        raise HTTPException(503, "Billing portal not configured")

    for other in stripe.Subscription.list(
        customer=sub["customer"], status="all", limit=100
    ).auto_paging_iter():
        if other.id != sub["id"]:
            raise HTTPException(
                409, "Shared customer requires billing support"
            )

    session = stripe.billing_portal.Session.create(
        customer=sub["customer"],
        configuration=configuration,
        return_url="https://writer.sonicresume.com/dashboard"
    )

    return {"url": session.url}


def record_noah_guest_payment(session):
    metadata = session.get("metadata") or {}
    details = session.get("customer_details") or {}
    email = (details.get("email") or "").strip().lower()

    if (
        metadata.get("app") == "noah-resume"
        and metadata.get("checkout_type") == "guest"
        and session.get("payment_status") == "paid"
        and email
    ):
        db.collection("noah_guest_payments").document(
            session["id"]
        ).set({
            "email": email,
            "subscriptionId": session["subscription"],
            "priceId": metadata["price_id"],
            "updatedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)


@app.post("/apps/noah-workspace/public-checkout")
async def noah_public_checkout(request: Request):
    data = await request.json()
    price_id = data.get("price_id")

    allowed_prices = {
        "price_1TbF9BPE4wCsfg732ScUJfmc",
        "price_1TnzrFPE4wCsfg73xSOMZNuH",
        "price_1TGwAJPE4wCsfg73gMQlv8Ph"
    }

    if price_id not in allowed_prices:
        raise HTTPException(400, "Invalid subscription price")

    base_url = APP_URLS["noah-workspace"]

    metadata = {
        "app": "noah-resume",
        "price_id": price_id,
        "plan": PRICE_MAP[price_id]["plan"],
        "checkout_type": "guest"
    }

    session = stripe.checkout.Session.create(
        mode="subscription",
        payment_method_types=["card"],
        line_items=[
            {"price": price_id, "quantity": 1}
        ],
        metadata=metadata,
        subscription_data={"metadata": metadata},
        success_url=(
            base_url +
            "/auth?session_id={CHECKOUT_SESSION_ID}"
        ),
        cancel_url=base_url + "/pricing"
    )

    return {"url": session.url}





@app.post("/apps/noah-workspace/claim-checkout")
async def claim_noah_checkout(request: Request):
    user = authenticated_user(request)

    if not user.get("email_verified"):
        raise HTTPException(403, "Verify your email to activate your subscription")

    data = await request.json()
    session_id = data.get("session_id")

    if not session_id:
        email = (user.get("email") or "").strip().lower()
        if not email:
            raise HTTPException(403, "Verified email required")

        matches = []

        for doc in db.collection("noah_guest_payments").where(
            "email", "==", email
        ).stream():
            candidate = stripe_dict(
                stripe.checkout.Session.retrieve(doc.id)
            )
            meta = candidate.get("metadata") or {}
            details = candidate.get("customer_details") or {}

            if (
                meta.get("app") != "noah-resume"
                or meta.get("checkout_type") != "guest"
                or candidate.get("status") != "complete"
                or candidate.get("payment_status") != "paid"
                or (details.get("email") or "").strip().lower() != email
                or not candidate.get("subscription")
            ):
                continue

            sub = stripe_dict(
                stripe.Subscription.retrieve(candidate["subscription"])
            )
            sub_meta = sub.get("metadata") or {}

            if (
                sub.get("status") in ("active", "trialing")
                and sub_meta.get("app") == "noah-resume"
                and sub_meta.get("uid") in (None, "", user["uid"])
            ):
                matches.append(doc.id)

        if not matches:
            return {"success": False, "found": False}

        if len(matches) > 1:
            raise HTTPException(
                409, "Multiple subscriptions found. Contact billing support."
            )

        session_id = matches[0]

    if not isinstance(session_id, str):
        raise HTTPException(400, "Invalid checkout session")

    session = stripe_dict(
        stripe.checkout.Session.retrieve(session_id)
    )

    metadata = session.get("metadata") or {}

    if metadata.get("app") != "noah-resume":
        raise HTTPException(403, "Invalid application")

    if metadata.get("checkout_type") != "guest":
        raise HTTPException(400, "Invalid checkout type")

    if session.get("status") != "complete" or session.get("payment_status") != "paid":
        raise HTTPException(409, "Payment not completed")

    details = session.get("customer_details") or {}
    paid_email = (details.get("email") or "").strip().lower()
    user_email = (user.get("email") or "").strip().lower()

    if not paid_email or paid_email != user_email:
        raise HTTPException(403, "Sign in with your payment email")

    subscription = stripe_dict(
        stripe.Subscription.retrieve(session["subscription"])
    )


    items = (subscription.get("items") or {}).get("data") or []

    if len(items) != 1:
        raise HTTPException(409, "Unexpected subscription items")

    actual_price = (items[0].get("price") or {}).get("id")

    if (
        actual_price not in PRICE_MAP
        or actual_price != metadata.get("price_id")
    ):
        raise HTTPException(409, "Subscription price mismatch")

    sub_meta = subscription.get("metadata") or {}

    if sub_meta.get("app") != "noah-resume":
        raise HTTPException(403, "Invalid subscription")

    if sub_meta.get("uid") and sub_meta["uid"] != user["uid"]:
        raise HTTPException(409, "Subscription already claimed")

    if subscription.get("status") not in ("active", "trialing"):
        raise HTTPException(409, "Subscription is not active")

    ref = app_subscription_ref(user["uid"], "noah-resume")
    saved = ref.get().to_dict() or {}

    if saved.get("accountDeleted") or saved.get("deletionPending"):
        raise HTTPException(409, "Account closed")

    if saved.get("stripeSubscriptionId") == subscription["id"]:
        return {"success": True}

    if saved.get("subscriptionStatus") in (
        "active", "trialing", "past_due", "unpaid",
        "incomplete", "paused"
    ):
        raise HTTPException(409, "Existing subscription found")

    record_noah_guest_payment(session)

    reservation = reserve_guest_claim(
        db.transaction(), ref, metadata["price_id"], session_id
    )

    subscription = stripe.Subscription.modify(
        subscription["id"],
        metadata={
            "uid": user["uid"],
            "email": user_email,
            "checkoutReservation": reservation
        }
    )

    sync_app_subscription(subscription)

    confirmed = ref.get().to_dict() or {}

    if confirmed.get("stripeSubscriptionId") != session["subscription"]:
        raise HTTPException(409, "Activation pending")

    return {"success": True}

@app.post("/commercial/noah-workspace/close-account")
def close_noah_account(request: Request):
    import time

    user = authenticated_user(request)

    if time.time() - user.get("auth_time", 0) > 300:
        raise HTTPException(403, "Please sign in again")

    email = (user.get("email") or "").strip().lower()

    if not email or not user.get("email_verified"):
        raise HTTPException(403, "Verified email required")

    ref = app_subscription_ref(user["uid"], "noah-resume")
    saved = ref.get().to_dict() or {}

    if saved.get("accountDeleted"):
        return {"success": True, "accountDeleted": True}

    for doc in db.collection("noah_guest_payments").where(
        "email", "==", email
    ).stream():
        payment = doc.to_dict() or {}
        sid = payment.get("subscriptionId")

        if not sid:
            raise HTTPException(409, "Unresolved payment")

        guest = stripe_dict(stripe.Subscription.retrieve(sid))
        metadata = guest.get("metadata") or {}

        if metadata.get("app") != "noah-resume":
            continue

        if guest.get("status") in ("canceled", "incomplete_expired"):
            continue

        if metadata.get("uid") != user["uid"]:
            raise HTTPException(
                409, "Unclaimed NOAH subscription. Activate it first."
            )

    saved = reserve_account_deletion(db.transaction(), ref)

    if saved.get("accountDeleted"):
        return {"success": True, "accountDeleted": True}

    try:
        sid = saved.get("stripeSubscriptionId")

        if sid:
            subscription = stripe_dict(
                stripe.Subscription.retrieve(sid)
            )

            metadata = subscription.get("metadata") or {}

            if (
                metadata.get("uid") != user["uid"]
                or metadata.get("app") != "noah-resume"
            ):
                raise HTTPException(403, "Ownership verification failed")

            if subscription.get("status") not in (
                "canceled", "incomplete_expired"
            ):
                updated = stripe.Subscription.modify(
                    sid, cancel_at_period_end=True
                )
                ref.set({
                    "deletionPending": False,
                    "cancelAtPeriodEnd": True
                }, merge=True)

                sync_app_subscription(updated)

                return {
                    "success": True,
                    "accountDeleted": False,
                    "subscriptionCancellationScheduled": True,
                    "message": "Subscription cancellation scheduled. "
                               "Your paid access continues until the period ends. "
                               "Return after expiration to close your membership."
                }

        ref.set({
            "accountDeleted": True,
            "deletionPending": False,
            "subscriptionStatus": "canceled" if sid else "inactive",
            "plan": "free",
            "credits": 0,
            "deletedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)

        return {
            "success": True,
            "accountDeleted": True,
            "subscriptionCancellationScheduled": bool(sid)
        }

    except Exception:
        ref.set({"deletionPending": False}, merge=True)
        raise
@app.get("/admin/me")
def admin_me(request: Request):
    user = require_admin(request)
    return {
        "authorized": True,
        "uid": user.get("uid"),
        "email": user.get("email"),
        "role": "admin"
    }


# ADMIN BILLING OVERVIEW

@app.get("/admin/product-stats")
def admin_product_stats(request: Request):
    require_admin(request)

    products = {
        app_id: {
            "active_subscriptions": 0,
            "trial_subscriptions": 0,
            "past_due_subscriptions": 0,
            "customers": set()
        }
        for app_id in APP_URLS
    }

    products["workspace-resume-shared"] = {
        "active_subscriptions": 0,
        "trial_subscriptions": 0,
        "past_due_subscriptions": 0,
        "customers": set()
    }

    products["unassigned"] = {
        "active_subscriptions": 0,
        "trial_subscriptions": 0,
        "past_due_subscriptions": 0,
        "customers": set()
    }

    try:
        subscriptions = stripe.Subscription.list(
            status="all", limit=100
        )

        for sub in subscriptions.auto_paging_iter():
            metadata = sub.metadata or {}
            app_id = metadata.get("app", "unassigned")

            if app_id == "noah-resume":
                app_id = "workspace-resume-shared"

            if app_id not in products:
                app_id = "unassigned"

            row = products[app_id]

            if sub.status == "active":
                row["active_subscriptions"] += 1
            elif sub.status == "trialing":
                row["trial_subscriptions"] += 1
            elif sub.status == "past_due":
                row["past_due_subscriptions"] += 1

            if sub.customer:
                row["customers"].add(str(sub.customer))

        for row in products.values():
            row["customers"] = len(row["customers"])

        return {"products": products}

    except stripe.StripeError:
        raise HTTPException(
            502, "Unable to retrieve product statistics"
        )


@app.get("/admin/overview")
def admin_overview(request: Request):
    require_admin(request)

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    month_start = now.replace(
        day=1, hour=0, minute=0,
        second=0, microsecond=0
    )

    try:
        account = stripe.Account.retrieve()

        revenue = {}
        payment_count = 0

        charges = stripe.Charge.list(
            created={"gte": int(month_start.timestamp())},
            limit=100
        )

        for charge in charges.auto_paging_iter():
            if charge.status == "succeeded" and charge.paid:
                currency = charge.currency.upper()
                amount = charge.amount_captured - charge.amount_refunded

                revenue[currency] = revenue.get(currency, 0) + amount
                payment_count += 1

        active = sum(
            1 for _ in stripe.Subscription.list(
                status="active", limit=100
            ).auto_paging_iter()
        )

        trialing = sum(
            1 for _ in stripe.Subscription.list(
                status="trialing", limit=100
            ).auto_paging_iter()
        )

        customers = sum(
            1 for _ in stripe.Customer.list(
                limit=100
            ).auto_paging_iter()
        )

        key = stripe.api_key or ""

        return {
            "stripe_connected": True,
            "stripe_mode": (
                "live" if key.startswith(("sk_live_", "rk_live_"))
                else "test" if key.startswith(("sk_test_", "rk_test_"))
                else "unknown"
            ),
            "period_start": month_start.isoformat(),
            "period_end": now.isoformat(),
            "monthly_payments_minor_units": revenue,
            "successful_payments": payment_count,
            "active_subscriptions": active,
            "trial_subscriptions": trialing,
            "total_customers": customers
        }

    except stripe.StripeError:
        raise HTTPException(
            502, "Unable to retrieve Stripe billing data"
        )


# -----------------------------
# NOAH API KEY MANAGEMENT
# -----------------------------
import hashlib
import secrets
import uuid
from datetime import datetime, timezone
from pydantic import BaseModel

class NoahKeyCreate(BaseModel):
    name: str


@app.post("/admin/keys", status_code=201)
def noah_create_key(request: Request, body: NoahKeyCreate):
    user = require_admin(request)

    name = body.name.strip()
    if not name or len(name) > 100:
        raise HTTPException(400, "Invalid key name")

    secret = "noah_" + secrets.token_hex(32)
    key_id = str(uuid.uuid4())

    record = {
        "id": key_id,
        "name": name,
        "owner_uid": user["uid"],
        "hash": hashlib.sha256(secret.encode()).hexdigest(),
        "created": datetime.now(timezone.utc).isoformat(),
        "lastUsed": None,
        "active": True
    }

    db.collection("noah_api_keys").document(key_id).create(record)

    return {
        "success": True,
        "key": {
            "id": key_id,
            "name": name,
            "secret": secret,
            "created": record["created"],
            "lastUsed": None
        }
    }


@app.get("/admin/keys")
def noah_list_keys(request: Request):
    user = require_admin(request)

    docs = db.collection("noah_api_keys").where(
        "owner_uid", "==", user["uid"]
    ).stream()

    keys = []

    for doc in docs:
        item = doc.to_dict()

        if item.get("active") is not True:
            continue

        keys.append({
            "id": doc.id,
            "name": item.get("name"),
            "created": item.get("created"),
            "lastUsed": item.get("lastUsed")
        })

    return {"success": True, "keys": keys}


@app.delete("/admin/keys/{key_id}")
def noah_revoke_key(key_id: str, request: Request):
    user = require_admin(request)

    ref = db.collection("noah_api_keys").document(key_id)
    doc = ref.get()

    if not doc.exists:
        raise HTTPException(404, "Key not found")

    if doc.to_dict().get("owner_uid") != user["uid"]:
        raise HTTPException(404, "Key not found")

    ref.update({
        "active": False,
        "revoked": datetime.now(timezone.utc).isoformat()
    })

    return {"success": True}


# NOAH validation rate protection
import time
import threading
from collections import deque

_noah_validation_lock = threading.Lock()
_noah_validation_requests = deque()

def limit_noah_validation():
    now = time.monotonic()

    with _noah_validation_lock:
        while (_noah_validation_requests and
               now - _noah_validation_requests[0] >= 60):
            _noah_validation_requests.popleft()

        if len(_noah_validation_requests) >= 60:
            raise HTTPException(
                status_code=429,
                detail="Validation rate limit exceeded",
                headers={"Retry-After": "60"}
            )

        _noah_validation_requests.append(now)


@app.get("/api/keys/validate")
def noah_validate_key(request: Request):
    import re

    authorization = request.headers.get("authorization", "")
    match = re.fullmatch(r"Bearer (noah_[a-f0-9]{64})", authorization)

    if not match:
        raise HTTPException(401, "API key required")

    limit_noah_validation()

    digest = hashlib.sha256(match.group(1).encode()).hexdigest()

    docs = db.collection("noah_api_keys").where(
        "hash", "==", digest
    ).limit(1).stream()

    for doc in docs:
        if doc.to_dict().get("active") is not True:
            break

        doc.reference.update({
            "lastUsed": datetime.now(timezone.utc).isoformat()
        })

        return {"success": True, "active": True}

    raise HTTPException(401, "Invalid or revoked API key")


@app.post("/admin/keys/{key_id}/rotate")
def noah_rotate_key(key_id: str, request: Request):
    user = require_admin(request)
    collection = db.collection("noah_api_keys")
    old_ref = collection.document(key_id)

    secret = "noah_" + secrets.token_hex(32)
    new_id = str(uuid.uuid4())
    new_ref = collection.document(new_id)
    now = datetime.now(timezone.utc).isoformat()

    @firestore.transactional
    def rotate(transaction):
        old = old_ref.get(transaction=transaction)

        if not old.exists:
            raise HTTPException(404, "Key not found")

        record = old.to_dict()

        if record.get("owner_uid") != user["uid"]:
            raise HTTPException(404, "Key not found")

        if record.get("active") is not True:
            raise HTTPException(409, "Key is already revoked")

        replacement = {
            "id": new_id,
            "name": record["name"],
            "owner_uid": user["uid"],
            "hash": hashlib.sha256(secret.encode()).hexdigest(),
            "created": now,
            "lastUsed": None,
            "active": True,
            "rotated_from": key_id
        }

        transaction.create(new_ref, replacement)
        transaction.update(old_ref, {
            "active": False,
            "revoked": now,
            "replaced_by": new_id
        })

        return replacement

    replacement = rotate(db.transaction())

    from fastapi.responses import JSONResponse

    return JSONResponse(
        headers={"Cache-Control": "no-store"},
        content={
            "success": True,
            "key": {
                "id": new_id,
                "name": replacement["name"],
                "secret": secret,
                "created": now,
                "lastUsed": None
            }
        }
    )


# ---------------- NC PRODUCT MANAGEMENT ----------------

from pydantic import BaseModel
from urllib.parse import urlsplit
import uuid

class NCProduct(BaseModel):
    name: str
    description: str = ""
    url: str = ""
    github: str = ""
    vercel: str = ""
    status: str = "Needs work"
    notes: str = ""

def nc_product_data(body: NCProduct):
    data = body.model_dump()
    data = {k: v.strip() for k, v in data.items()}

    if not data["name"] or len(data["name"]) > 100:
        raise HTTPException(400, "Invalid product name")

    if data["status"] not in (
        "Ready", "Needs work",
        "Under development", "Maintenance"
    ):
        raise HTTPException(400, "Invalid status")

    for field in ("url", "github", "vercel"):
        value = data[field]
        if value:
            try:
                parsed = urlsplit(value)
                valid = (
                    parsed.scheme == "https"
                    and bool(parsed.hostname)
                    and not parsed.username
                    and not parsed.password
                    and len(value) <= 2048
                    and not any(c.isspace() for c in value)
                )
            except ValueError:
                valid = False

            if not valid:
                raise HTTPException(400, "Invalid " + field)

    if len(data["description"]) > 500:
        raise HTTPException(400, "Description too long")

    if len(data["notes"]) > 5000:
        raise HTTPException(400, "Notes too long")

    return data

@app.get("/admin/products")
def nc_list_products(request: Request):
    require_admin(request)
    products = [
        {**doc.to_dict(), "id": doc.id}
        for doc in db.collection("nc_products").stream()
    ]
    products.sort(key=lambda p: p.get("name", "").lower())
    return {"success": True, "products": products}

@app.post("/admin/products", status_code=201)
def nc_add_product(request: Request, body: NCProduct):
    require_admin(request)
    data = nc_product_data(body)
    product_id = str(uuid.uuid4())

    db.collection("nc_products").document(product_id).create(data)

    return {
        "success": True,
        "product": {**data, "id": product_id}
    }

@app.put("/admin/products/{product_id}")
def nc_edit_product(
    product_id: str, request: Request, body: NCProduct
):
    require_admin(request)
    data = nc_product_data(body)
    ref = db.collection("nc_products").document(product_id)

    if not ref.get().exists:
        raise HTTPException(404, "Product not found")

    ref.update(data)

    return {
        "success": True,
        "product": {**data, "id": product_id}
    }

@app.delete("/admin/products/{product_id}")
def nc_remove_product(product_id: str, request: Request):
    require_admin(request)

    db.collection("nc_products").document(product_id).delete()

    return {"success": True}


@app.post("/admin/products/import")
def nc_import_products(request: Request, body: list[NCProduct]):
    require_admin(request)

    if not body or len(body) > 100:
        raise HTTPException(400, "Invalid inventory size")

    records = [nc_product_data(item) for item in body]
    names = [item["name"].casefold() for item in records]

    if len(names) != len(set(names)):
        raise HTTPException(400, "Duplicate product names")

    collection = db.collection("nc_products")
    marker = db.collection("nc_internal").document("inventory_import")

    @firestore.transactional
    def import_once(transaction):
        if marker.get(transaction=transaction).exists:
            raise HTTPException(409, "Inventory already imported")

        existing = list(collection.stream(transaction=transaction))

        if existing:
            raise HTTPException(409, "Inventory is not empty")

        for record in records:
            ref = collection.document(str(uuid.uuid4()))
            transaction.create(ref, record)

        transaction.create(marker, {
            "completed": True,
            "count": len(records)
        })

        return len(records)

    count = import_once(db.transaction())

    return {
        "success": True,
        "imported": count
    }


@app.post("/apps/noah-translate/close-account")
def close_translate_account(request: Request):
    import time

    user = authenticated_user(request)

    if time.time() - user.get("auth_time", 0) > 300:
        raise HTTPException(403, "Please sign in again")

    ref = app_subscription_ref(user["uid"], "noah-translate")
    saved = reserve_account_deletion(db.transaction(), ref)

    if saved.get("accountDeleted"):
        return {"success": True, "accountDeleted": True}

    try:
        ref.set({
            "accountDeleted": True,
            "deletionPending": False,
            "deletedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)

        return {"success": True, "accountDeleted": True}

    except Exception:
        ref.set({"deletionPending": False}, merge=True)
        raise


