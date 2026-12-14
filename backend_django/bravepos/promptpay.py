"""PromptPay QR payloads (Thai QR, EMVCo merchant-presented).

For a transfer order the summary CS sends the customer links to a QR of the
company's PromptPay ID with the amount filled in — what Shopster served from
``/qr-generate/``.  The payload is the standard one every Thai banking app
reads: tags 00/01/29/53/54/58/63, CRC-16/CCITT-FALSE over the whole string.
"""
from __future__ import annotations

from decimal import Decimal


def _tlv(tag, value):
    return f"{tag}{len(value):02d}{value}"


def _target(promptpay_id):
    digits = "".join(ch for ch in str(promptpay_id) if ch.isdigit())
    if len(digits) == 13:          # national / tax ID
        return _tlv("02", digits)
    if len(digits) == 10 and digits.startswith("0"):   # mobile: 0812345678 -> 0066812345678
        return _tlv("01", "0066" + digits[1:])
    if len(digits) == 15:          # e-wallet
        return _tlv("03", digits)
    raise ValueError(f"Not a PromptPay ID: {promptpay_id!r}")


def crc16(text):
    crc = 0xFFFF
    for byte in text.encode("ascii"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return f"{crc:04X}"


def payload(promptpay_id, amount=None):
    """The QR text for ``promptpay_id``, with ``amount`` (baht) if given."""
    merchant = _tlv("00", "A000000677010111") + _target(promptpay_id)
    parts = [
        _tlv("00", "01"),
        _tlv("01", "12" if amount else "11"),   # 12: one-time, amount set
        _tlv("29", merchant),
        _tlv("58", "TH"),
        _tlv("53", "764"),                       # THB
    ]
    if amount:
        parts.append(_tlv("54", f"{Decimal(amount):.2f}"))
    body = "".join(parts) + "6304"
    return body + crc16(body)
