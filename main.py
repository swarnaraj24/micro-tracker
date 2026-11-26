
import os
import re
import base64
import html
import datetime
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from supabase import create_client


# =========================================================
# CONFIGURATION
# =========================================================

supabase = create_client(
    os.environ["SUPABASE_URL"],
    os.environ["SUPABASE_KEY"]
)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
IST = ZoneInfo("Asia/Kolkata")

SENDERS = os.environ.get("TX_SENDERS", "hdfcbank icicibank").split()
SINCE = os.environ.get("TX_SINCE", "2026/09/30")
MAX_MESSAGES = int(os.environ.get("TX_MAX", "1000"))

DRY_RUN = os.environ.get("TX_DRY_RUN", "true").lower() == "true"
REPROCESS = os.environ.get("TX_REPROCESS", "false").lower() == "true"


# =========================================================
# REGEX PATTERNS
# =========================================================

AMOUNT = re.compile(
    r'(?:Rs\.?|INR|\u20b9)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?!\s*(?:cr|crore|lakh|l|k)\b)',
    re.I
)

DEBIT = re.compile(
    r'\b(debited|spent|paid|sent|withdrawn|purchase)\b',
    re.I
)

CREDIT = re.compile(
    r'\b(credited|received|deposited|refund(?:ed)?)\b',
    re.I
)

SKIP = re.compile(
    r'\b(otp|one[- ]time password|pre-approved|statement is ready|offer)\b',
    re.I
)

VPA = re.compile(
    r'\b([a-z0-9.\-_]+@[a-z0-9]+)(?![a-z0-9]|\.[a-z])',
    re.I
)

ICICI_PAYEE = re.compile(
    r';\s*([A-Za-z][A-Za-z0-9 &.\-]{1,40}?)\s+(?:credited|debited)\b',
    re.I
)

PAYEE = re.compile(
    r'\b(?:to|at|towards)\s+([A-Za-z][A-Za-z0-9 &.\-]{2,35}?)(?:\s+(?:on|via|ref|using)\b|[.,;(]|$)',
    re.I
)


# =========================================================
# GMAIL CONNECTION
# =========================================================

def get_service():
    creds = Credentials.from_authorized_user_file(
        "token.json",
        SCOPES
    )

    return build(
        "gmail",
        "v1",
        credentials=creds
    )


# =========================================================
# EMAIL BODY EXTRACTION
# =========================================================

def walk(part, out):
    """Collect text from nested MIME parts."""

    data = part.get("body", {}).get("data")
    mime = part.get("mimeType", "")

    if data and mime in ("text/plain", "text/html"):
        raw = base64.urlsafe_b64decode(data).decode(
            "utf-8",
            errors="ignore"
        )

        if mime == "text/html":
            raw = html.unescape(
                re.sub(
                    r'<(style|script).*?</\1>|<[^>]+>',
                    ' ',
                    raw,
                    flags=re.S | re.I
                )
            )

        out.append(
            re.sub(r'\s+', ' ', raw).strip()
        )

    for p in part.get("parts", []):
        walk(p, out)


# =========================================================
# DATE CONVERSION
# =========================================================

def tx_date(ms):
    return datetime.datetime.fromtimestamp(
        int(ms) / 1000,
        IST
    ).strftime("%Y-%m-%d")


# =========================================================
# MERCHANT DESCRIPTION DETECTION
# =========================================================

def describe(text):
    text = text or ""
    low = text.lower()

    # ICICI-specific transaction description
    m = ICICI_PAYEE.search(text)
    if m:
        return m.group(1).strip().title()

    # Common merchants
    merchants = [
        "Swiggy",
        "Zomato",
        "Flipkart",
        "Amazon",
        "Myntra",
        "Uber",
        "Ola",
        "BigBasket",
        "Blinkit",
        "Zepto",
        "IRCTC",
        "BookMyShow",
        "MakeMyTrip",
        "Paytm",
        "PhonePe",
        "Google Pay",
        "BESCOM",
        "Jio",
        "Airtel",
        "Indian Oil",
        "Bharat Petroleum",
        "Hindustan Petroleum",
    ]

    for merchant in merchants:
        if merchant.lower() in low:
            return merchant

    # Generic payee extraction
    m = PAYEE.search(text)
    if m:
        return m.group(1).strip().title()

    # UPI ID fallback
    m = VPA.search(text)
    if m:
        return f"UPI: {m.group(1).lower()}"

    return "Bank transaction"


# =========================================================
# TRANSACTION PARSING
# =========================================================

def parse(subject, body, internal_ms):

    text = f"{subject} {body}"

    if SKIP.search(text):
        return None

    amt = AMOUNT.search(text)

    if not amt:
        return None

    debit = DEBIT.search(text)
    credit = CREDIT.search(text)

    if not (debit or credit):
        return None

    # Determine transaction direction
    is_income = bool(credit) and (
        not debit or credit.start() < debit.start()
    )

    low = text.lower()

    mode = (
        "HDFC Bank"
        if "hdfc" in low
        else "ICICI Bank"
        if "icici" in low
        else "UPI"
    )

    tx_type = "income" if is_income else "expense"

    # Credit card bill payment detection
    if "credit card" in low and re.search(
        r'payment (?:received|of)',
        low
    ):
        tx_type = "bill_payment"
        mode = "CC Bill Payment"

    return {
        "amount": round(
            float(amt.group(1).replace(",", "")),
            2
        ),
        "payment_mode": mode,
        "type": tx_type,
        "description": describe(body or subject),
        "date": tx_date(internal_ms),
    }


# =========================================================
# GMAIL MESSAGE LISTING
# =========================================================

def list_message_ids(svc, query):

    ids = []
    token = None

    while len(ids) < MAX_MESSAGES:

        res = svc.users().messages().list(
            userId="me",
            q=query,
            maxResults=100,
            pageToken=token
        ).execute()

        ids.extend(
            m["id"]
            for m in res.get("messages", [])
        )

        token = res.get("nextPageToken")

        if not token:
            break

    return ids[:MAX_MESSAGES]


# =========================================================
# SYNC PROCESS
# =========================================================

def sync():

    svc = get_service()

    query = (
        f"from:({' OR '.join(SENDERS)}) "
        f"after:{SINCE}"
    )

    ids = list_message_ids(svc, query)

    print(
        f"Scanning {len(ids)} messages | "
        f"DRY_RUN={DRY_RUN} | "
        f"REPROCESS={REPROCESS}"
    )

    logged = 0
    updated = 0
    skipped = 0
    dry_run_count = 0
    errors = 0

    for msg_id in ids:

        try:

            existing = (
                supabase.table("transactions")
                .select("id")
                .eq("email_id", msg_id)
                .execute()
                .data
            )

            msg = svc.users().messages().get(
                userId="me",
                id=msg_id,
                format="full"
            ).execute()

            headers = msg["payload"].get("headers", [])

            subject = next(
                (
                    h["value"]
                    for h in headers
                    if h["name"].lower() == "subject"
                ),
                ""
            )

            parts = []

            walk(msg["payload"], parts)

            body = " ".join(parts) or msg.get("snippet", "")

            tx = parse(
                subject,
                body,
                msg.get("internalDate", 0)
            )

            if not tx:
                skipped += 1
                continue

            # Existing record without reprocessing
            if existing and not REPROCESS:

                skipped += 1
                continue

            payload = {
                "email_id": msg_id,
                "source": "email",
                **tx
            }

            # =================================================
            # DRY RUN: NO DATABASE WRITES
            # =================================================

            if DRY_RUN:

                status = "EXISTING" if existing else "NEW"

                print(
                    f"DRY RUN | {status} | "
                    f"{tx['date']} | "
                    f"Rs {tx['amount']} | "
                    f"{tx['type']} | "
                    f"{tx['description']} | "
                    f"email_id={msg_id}"
                )

                dry_run_count += 1

                continue

            # =================================================
            # UPDATE EXISTING RECORD
            # =================================================

            if existing and REPROCESS:

                (
                    supabase.table("transactions")
                    .update(tx)
                    .eq("email_id", msg_id)
                    .execute()
                )

                print(
                    f"UPDATED {tx['date']} "
                    f"Rs {tx['amount']} "
                    f"{tx['type']} "
                    f"{tx['description']}"
                )

                updated += 1

            # =================================================
            # INSERT NEW RECORD
            # =================================================

            else:

                (
                    supabase.table("transactions")
                    .insert(payload)
                    .execute()
                )

                print(
                    f"LOGGED {tx['date']} "
                    f"Rs {tx['amount']} "
                    f"{tx['type']} "
                    f"{tx['description']}"
                )

                logged += 1

        except Exception as e:

            errors += 1

            print(
                f"Error on {msg_id}: {e}"
            )

    # =========================================================
    # SUMMARY
    # =========================================================

    print("\n========== SYNC SUMMARY ==========")

    print(f"Messages scanned: {len(ids)}")
    print(f"New transactions inserted: {logged}")
    print(f"Existing transactions updated: {updated}")
    print(f"Dry-run transactions inspected: {dry_run_count}")
    print(f"Skipped: {skipped}")
    print(f"Errors: {errors}")

    print("=================================")


# =========================================================
# ENTRY POINT
# =========================================================

if __name__ == "__main__":
    sync()
