import os
import hmac
import hashlib

from fastapi import HTTPException, Request
from pydantic import BaseModel
from ava_plans import AVA_PLANS, validate_price


class CheckoutRequest(BaseModel):
    user_id: str
    email: str
    plan: str
    request_id: str


def authorize(request):
    secret = os.getenv("AVA_BILLING_SECRET", "")
    supplied = request.headers.get("X-AVA-Billing-Key", "")

    if not secret or not hmac.compare_digest(secret, supplied):
        raise HTTPException(401, "Unauthorized billing request")


def register_ava_checkout(app, stripe):

    @app.post("/ava/v1/checkout")
    def checkout(data: CheckoutRequest, request: Request):
        authorize(request)

        if os.getenv("AVA_BILLING_ENABLED") != "1":
            raise HTTPException(503, "AVA checkout not enabled")

        if data.plan not in AVA_PLANS:
            raise HTTPException(400, "Unknown AVA plan")

        # Checkout stays blocked until entitlement and duplicate
        # payment protection are implemented and tested.
        raise HTTPException(503, "AVA payment verification pending")
