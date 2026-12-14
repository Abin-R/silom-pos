"""The one public page a CS order has: the PromptPay QR in a transfer summary.

The link is signed (``cs_orders.transfer_qr_url``), so references cannot be
walked.  It shows only a QR for what the order still owes.
"""
from __future__ import annotations

import io

import segno
from django.conf import settings
from django.http import Http404, HttpResponse

from . import cs_orders, promptpay


def transfer_qr_png(request, token):
    cs = cs_orders.order_for_qr_token(token)
    if cs is None or cs.status == "cancelled" or cs.outstanding <= 0:
        raise Http404("Nothing to pay.")
    buf = io.BytesIO()
    segno.make(promptpay.payload(settings.CS_PROMPTPAY_ID, cs.outstanding), error="m").save(
        buf, kind="png", scale=10, border=4)
    response = HttpResponse(buf.getvalue(), content_type="image/png")
    # The amount changes when the order is edited, so never cache it.
    response["Cache-Control"] = "no-store"
    return response
