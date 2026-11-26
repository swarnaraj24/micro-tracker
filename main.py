import os
import re
import base64
import html
import time
import random
from datetime import datetime
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from supabase import create_client


# ============================================================
# CONFIGURATION
# ============================================================

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

DRY_RUN = os.environ.get("TX_DRY_RUN", "true").lower() == "true"
REPROCESS = os.environ.get("TX_REPROCESS", "false").lower() == "true"

TOKEN_FILE = "token.json"
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


# ============================================================
# GMAIL RETRY HANDLING
# ============================================================

def gmail_request_with_retry(request, max_retries=6):

    for attempt in range(max_retries + 1):

        try:
            return request.execute()

        except HttpError as e:

            status_code = getattr(e.resp, "status", None)
            error_text = str(e).lower()

            retryable = status_code in (429, 500, 502, 503, 504)

            if status_code == 403:

                retryable = any(
                    term in error_text
                    for term in [
                        "ratelimitexceeded",
                        "quota exceeded",
                        "user-rate limit",
                        "rate limit",
                        "usagelimits",
                        "backenderror",
                    ]
                )

            if not retryable or attempt >= max_retries:
                raise

            wait = min(
                (2 ** attempt) + random.uniform(0, 1),
                64
            )

            print(
                f"Gmail temporary error ({status_code}). "
                f"Retry {attempt + 1}/{max_retries} "
                f"after {wait:.1f} seconds."
            )

            time.sleep(wait)


# ============================================================
# GMAIL CONNECTION
# ============================================================

def get_service():

    credentials = Credentials.from_authorized_user_file(
        TOKEN_FILE,
        GMAIL_SCOPES
    )

    return build(
        "gmail",
        "v1",
        credentials=credentials,
        cache_discovery=False
    )


# ============================================================
# EMAIL BODY EXTRACTION
# ============================================================

def walk(payload):

    parts = []

    mime_type = payload.get("mimeType", "")

    if (
        mime_type.startswith("text/")
        and payload.get("body", {}).get("data")
    ):
        parts.append(payload["body"]["data"])

    for part in payload.get("parts", []):

        parts.extend(walk(part))

    return parts


def decode_body(payload):

    chunks = walk(payload)

    decoded = []

    for chunk in chunks:

        try:

            decoded.append(
                base64.urlsafe_b64decode(
                    chunk + "=" * (-len(chunk) % 4)
                ).decode(
                    "utf-8",
                    errors="ignore"
                )
            )

        except Exception:
            continue

    return "\n".join(decoded)


def clean_text(text):

    text = html.unescape(text)

    text = re.sub(
        r"<[^>]+>",
        " ",
        text
    )

    text = re.sub(
        r"\s+",
        " ",
        text
    )

    return text.strip()


# ============================================================
# DATE EXTRACTION
# ============================================================

def tx_date(message):

    try:

        internal_date = message.get("internalDate")

        if internal_date:

            dt = datetime.fromtimestamp(
                int(internal_date) / 1000,
                tz=ZoneInfo("Asia/Kolkata")
            )

            return dt.strftime("%Y-%m-%d")

    except Exception:
        pass

    return datetime.now(
        ZoneInfo("Asia/Kolkata")
    ).strftime("%Y-%m-%d")


# ============================================================
# TRANSACTION TYPE
# ============================================================

def transaction_type(text):

    text_lower = text.lower()

    credit_keywords = [
        "credited",
        "credit received",
        "refund",
        "cashback",
        "money received",
        "received payment",
    ]

    debit_keywords = [
        "debited",
        "paid",
        "payment successful",
        "purchase",
        "spent",
        "withdrawn",
    ]

    if any(
        keyword in text_lower
        for keyword in credit_keywords
    ):
        return "income"

    if any(
        keyword in text_lower
        for keyword in debit_keywords
    ):
        return "expense"

    return "expense"


# ============================================================
# AMOUNT EXTRACTION
# ============================================================

def extract_amount(text):

    patterns = [
        r"(?:INR|Rs\.?|₹)\s*([\d,]+(?:\.\d{1,2})?)",
        r"([\d,]+(?:\.\d{1,2})?)\s*(?:INR|Rs\.?|₹)",
    ]

    for pattern in patterns:

        matches = re.findall(
            pattern,
            text,
            flags=re.IGNORECASE
        )

        if matches:

            try:

                return float(
                    matches[0].replace(",", "")
                )

            except Exception:
                continue

    return None


# ============================================================
# MERCHANT DETECTION
# ============================================================

def describe(text):

    text_lower = text.lower()

    # --------------------------------------------------------
    # KNOWN MERCHANTS
    # --------------------------------------------------------

    merchants = {
        "swiggy": "Swiggy",
        "zomato": "Zomato",
        "flipkart": "Flipkart",
        "amazon": "Amazon",
        "myntra": "Myntra",
        "uber": "Uber",
        "ola": "Ola",
        "bigbasket": "BigBasket",
        "blinkit": "Blinkit",
        "zepto": "Zepto",
        "irctc": "IRCTC",
        "bookmyshow": "BookMyShow",
        "makemytrip": "MakeMyTrip",
        "paytm": "Paytm",
        "phonepe": "PhonePe",
        "phone pe": "PhonePe",
        "google pay": "Google Pay",
        "gpay": "Google Pay",
        "bescom": "BESCOM",
        "jio": "Jio",
        "airtel": "Airtel",
        "indian oil": "Indian Oil",
        "bharat petroleum": "Bharat Petroleum",
        "hpcl": "Hindustan Petroleum",
        "hindustan petroleum": "Hindustan Petroleum",
    }

    for keyword, merchant in merchants.items():

        if keyword in text_lower:
            return merchant

    # --------------------------------------------------------
    # EXPLICIT MERCHANT / PAYEE FIELDS
    # --------------------------------------------------------

    explicit_patterns = [
        r"(?:merchant\s*name|merchant|payee\s*name|payee)"
        r"\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 &._-]{2,50})",

        r"(?:paid\s+to|payment\s+to|sent\s+to)"
        r"\s+([A-Za-z0-9][A-Za-z0-9 &._-]{2,50})",
    ]

    for pattern in explicit_patterns:

        match = re.search(
            pattern,
            text,
            flags=re.IGNORECASE
        )

        if match:

            candidate = match.group(1).strip()

            candidate = re.split(
                r"\b(?:on|via|using|ref|reference|transaction|"
                r"upi|account|amount|successful|confirmed)\b",
                candidate,
                flags=re.IGNORECASE
            )[0].strip()

            candidate = candidate.strip(" .,:;-")

            if (
                candidate
                and len(candidate) >= 3
                and len(candidate) <= 50
            ):
                return candidate

    # --------------------------------------------------------
    # UPI ID
    # --------------------------------------------------------

    vpa_match = re.search(
        r"\b([A-Za-z0-9._-]{2,}@[A-Za-z0-9.-]{2,})\b",
        text
    )

    if vpa_match:
        return vpa_match.group(1)

    # --------------------------------------------------------
    # SAFE FALLBACK
    # --------------------------------------------------------

    return "Unknown Merchant"


# ============================================================
# EMAIL FILTERS
# ============================================================

def should_skip(text):

    skip_patterns = [
        "otp",
        "one time password",
        "verification code",
        "login alert",
        "password reset",
        "credit card statement",
        "statement generated",
        "loan offer",
        "pre-approved",
    ]

    text_lower = text.lower()

    return any(
        pattern in text_lower
        for pattern in skip_patterns
    )


# ============================================================
# TRANSACTION PARSER
# ============================================================

def parse(message):

    payload = message.get("payload", {})

    body = decode_body(payload)

    text = clean_text(body)

    if not text:

        text = clean_text(
            message.get("snippet", "")
        )

    amount = extract_amount(text)

    if amount is None:
        return None

    tx_type = transaction_type(text)

    description = describe(text)

    date = tx_date(message)

    return {
        "email_id": message["id"],
        "amount": amount,
        "type": tx_type,
        "payment_mode": "UPI",
        "description": description,
        "date": date,
        "source": "Gmail",
    }


# ============================================================
# GMAIL MESSAGE LISTING
# ============================================================

def list_message_ids(service):

    message_ids = []

    page_token = None

    query = (
        "newer_than:2y "
        "(payment OR debited OR credited OR transaction "
        "OR UPI OR purchase OR spent OR refund)"
    )

    while True:

        request = service.users().messages().list(
            userId="me",
            q=query,
            maxResults=100,
            pageToken=page_token
        )

        response = gmail_request_with_retry(request)

        messages = response.get("messages", [])

        for message in messages:

            message_ids.append(
                message["id"]
            )

        page_token = response.get("nextPageToken")

        if not page_token:
            break

    print(
        f"Total Gmail messages discovered: {len(message_ids)}"
    )

    return message_ids


# ============================================================
# SUPABASE SYNC
# ============================================================

def sync():

    service = get_service()

    message_ids = list_message_ids(service)

    inserted = 0
    updated = 0
    skipped = 0
    failed = 0
    parsed = 0

    print(
        f"DRY_RUN={DRY_RUN} | REPROCESS={REPROCESS}"
    )

    for msg_id in message_ids:

        try:

            # ------------------------------------------------
            # FETCH EMAIL
            # ------------------------------------------------

            request = service.users().messages().get(
                userId="me",
                id=msg_id,
                format="full"
            )

            message = gmail_request_with_retry(request)

            # ------------------------------------------------
            # EXTRACT BODY
            # ------------------------------------------------

            body = clean_text(
                decode_body(
                    message.get("payload", {})
                )
            )

            if not body:

                body = clean_text(
                    message.get("snippet", "")
                )

            # ------------------------------------------------
            # SKIP NON-TRANSACTION EMAILS
            # ------------------------------------------------

            if should_skip(body):

                skipped += 1

                continue

            # ------------------------------------------------
            # PARSE
            # ------------------------------------------------

            tx = parse(message)

            if not tx:

                skipped += 1

                continue

            parsed += 1

            # ------------------------------------------------
            # EXISTING RECORD CHECK
            # ------------------------------------------------

            existing_response = (
                supabase.table("transactions")
                .select("id")
                .eq("email_id", msg_id)
                .limit(1)
                .execute()
            )

            existing = (
                existing_response.data
                if existing_response.data
                else []
            )

            # ------------------------------------------------
            # EXISTING TRANSACTION
            # ------------------------------------------------

            if existing:

                if not REPROCESS:

                    skipped += 1

                    print(
                        f"DRY RUN | EXISTING | "
                        f"{tx['date']} | Rs {tx['amount']} | "
                        f"{tx['type']} | {tx['description']} | "
                        f"email_id={msg_id}"
                    )

                    continue

                if DRY_RUN:

                    print(
                        f"DRY RUN | UPDATE | "
                        f"{tx['date']} | Rs {tx['amount']} | "
                        f"{tx['type']} | {tx['description']} | "
                        f"email_id={msg_id}"
                    )

                    updated += 1

                    continue

                (
                    supabase.table("transactions")
                    .update(tx)
                    .eq("email_id", msg_id)
                    .execute()
                )

                updated += 1

                print(
                    f"UPDATED | {tx['date']} | "
                    f"Rs {tx['amount']} | "
                    f"{tx['description']}"
                )

                continue

            # ------------------------------------------------
            # NEW TRANSACTION
            # ------------------------------------------------

            if DRY_RUN:

                print(
                    f"DRY RUN | NEW | "
                    f"{tx['date']} | Rs {tx['amount']} | "
                    f"{tx['type']} | {tx['description']} | "
                    f"email_id={msg_id}"
                )

                inserted += 1

                continue

            supabase.table("transactions").insert(
                tx
            ).execute()

            inserted += 1

            print(
                f"INSERTED | {tx['date']} | "
                f"Rs {tx['amount']} | "
                f"{tx['description']}"
            )

        except Exception as e:

            failed += 1

            print(
                f"Error on {msg_id}: {e}"
            )

    # ========================================================
    # SUMMARY
    # ========================================================

    print("\n==============================")
    print("SYNC SUMMARY")
    print("==============================")

    print(f"Emails discovered : {len(message_ids)}")
    print(f"Transactions parsed: {parsed}")
    print(f"New / insert count: {inserted}")
    print(f"Update count       : {updated}")
    print(f"Skipped            : {skipped}")
    print(f"Failed             : {failed}")

    print(f"DRY_RUN            : {DRY_RUN}")
    print(f"REPROCESS           : {REPROCESS}")

    print("==============================")

    if DRY_RUN:

        print(
            "DRY RUN COMPLETED - NO DATABASE WRITES"
        )


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    sync()
