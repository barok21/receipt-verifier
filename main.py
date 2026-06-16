import os
import re
import logging
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from ethiobank_receipts import extract_receipt
from supabase import create_client, Client

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("receipt-verifier")

app = FastAPI(title="Receipt Verifier", version="2.0.0")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")

supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_SERVICE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    logger.info("Supabase client initialized with service_role key")


class ExtractRequest(BaseModel):
    bank: str
    url: str


class ApplyPaymentRequest(BaseModel):
    member_id: str
    bank: str
    receipt_url: str


class ReceiptData(BaseModel):
    payer_name: Optional[str] = None
    payer_account: Optional[str] = None
    receiver_name: Optional[str] = None
    receiver_account: Optional[str] = None
    amount: Optional[float] = None
    currency: str = "ETB"
    reference: Optional[str] = None
    date: Optional[str] = None
    status: Optional[str] = None


class ExtractResponse(BaseModel):
    success: bool
    data: Optional[ReceiptData] = None
    bank: str
    raw: Optional[dict] = None


class MatchedMonth(BaseModel):
    month: int
    year: int
    enrollment_id: str
    amount: float


class ApplyPaymentResponse(BaseModel):
    success: bool
    message: str
    receipt: Optional[ReceiptData] = None
    matched_months: list[MatchedMonth] = []
    payer_matched: bool = False



def parse_amount(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(r'^(Birr|ETB|Br)\s*', '', cleaned, flags=re.I)
    cleaned = re.sub(r'\s*(Birr|ETB|Br)\s*$', '', cleaned, flags=re.I)
    cleaned = cleaned.replace(',', '')
    cleaned = cleaned.strip()
    try:
        return float(cleaned)
    except (ValueError, TypeError):
        return None


def normalize_cbe(raw: dict) -> ReceiptData:
    return ReceiptData(
        payer_name=raw.get("payer"),
        payer_account=raw.get("payer_account"),
        receiver_name=raw.get("receiver"),
        receiver_account=raw.get("receiver_account"),
        amount=parse_amount(raw.get("transferred_amount")),
        reference=raw.get("reference_no"),
        date=raw.get("payment_date"),
        status="SUCCESS",
    )


def normalize_dashen(raw: dict) -> ReceiptData:
    return ReceiptData(
        payer_name=raw.get("sender_name"),
        receiver_name=raw.get("beneficiary_name"),
        receiver_account=raw.get("beneficiary_account"),
        amount=parse_amount(raw.get("amount") or raw.get("total")),
        reference=raw.get("transfer_reference") or raw.get("transaction_reference"),
        date=raw.get("transaction_date"),
        status="SUCCESS",
    )


def normalize_awash(raw: dict) -> ReceiptData:
    return ReceiptData(
        payer_name=raw.get("Sender Name"),
        payer_account=raw.get("Sender Account"),
        receiver_name=raw.get("Beneficiary name"),
        receiver_account=raw.get("Beneficiary Account"),
        amount=parse_amount(raw.get("Amount")),
        reference=raw.get("Transaction ID"),
        date=raw.get("Transaction Time"),
        status="SUCCESS",
    )


def normalize_boa(raw: dict) -> ReceiptData:
    return ReceiptData(
        payer_name=raw.get("Source Account Name"),
        payer_account=raw.get("Source Account"),
        receiver_name=raw.get("Receiver's Name"),
        receiver_account=raw.get("Receiver's Account"),
        amount=parse_amount(raw.get("Transferred Amount") or raw.get("Total Amount")),
        reference=raw.get("Transaction Reference"),
        date=raw.get("Transaction Date"),
        status="SUCCESS",
    )


def normalize_zemen(raw: dict) -> ReceiptData:
    return ReceiptData(
        payer_name=raw.get("Payer Name"),
        payer_account=raw.get("Payer Account No"),
        receiver_name=raw.get("Recipient Name"),
        receiver_account=raw.get("Recipient Account No"),
        amount=parse_amount(raw.get("Total Amount Paid")),
        reference=raw.get("Reference No"),
        date=raw.get("Date"),
        status=raw.get("Transaction Status", "SUCCESS"),
    )


def normalize_tele(raw: dict) -> ReceiptData:
    status_raw = (raw.get("status") or "").strip().lower()
    status = "SUCCESS" if status_raw == "completed" else status_raw.upper() if status_raw else None
    return ReceiptData(
        payer_name=raw.get("payer_name"),
        payer_account=raw.get("payer_number"),
        receiver_name=raw.get("credited_party"),
        receiver_account=raw.get("credited_party_number"),
        amount=parse_amount(raw.get("total_paid")),
        reference=raw.get("invoice_no"),
        date=raw.get("payment_date"),
        status=status,
    )


NORMALIZERS = {
    "cbe": normalize_cbe,
    "dashen": normalize_dashen,
    "awash": normalize_awash,
    "boa": normalize_boa,
    "zemen": normalize_zemen,
    "tele": normalize_tele,
}


def extract_and_normalize(bank: str, url: str) -> ReceiptData:
    bank = bank.lower().strip()
    if bank not in NORMALIZERS:
        raise HTTPException(status_code=400, detail=f"Unsupported bank: {bank}")

    logger.info("Extracting receipt for bank=%s", bank)
    try:
        raw = extract_receipt(bank, url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Extraction failed for bank=%s: %s", bank, str(e))
        raise HTTPException(status_code=502, detail=f"Failed to fetch receipt: {str(e)}")

    if raw is None:
        raise HTTPException(status_code=422, detail="Could not parse receipt data")

    normalizer = NORMALIZERS[bank]
    data = normalizer(raw)

    status_ok = data.status and data.status.upper() in ("SUCCESS", "COMPLETED")
    if not status_ok:
        raise HTTPException(
            status_code=402, detail=f"Payment not successful (status: {data.status or 'unknown'})"
        )

    if data.amount is None or data.amount <= 0:
        raise HTTPException(status_code=422, detail="Could not determine payment amount from receipt")

    return data


@app.get("/health")
def health():
    has_supabase = supabase is not None
    return {"status": "ok", "supabase_configured": has_supabase}


@app.post("/extract", response_model=ExtractResponse)
def extract(req: ExtractRequest):
    data = extract_and_normalize(req.bank, req.url)
    return ExtractResponse(success=True, data=data, bank=req.bank.lower().strip())


def names_match(payer_name: Optional[str], member_full_name: Optional[str]) -> bool:
    if not payer_name or not member_full_name:
        return False
    payer_words = set(w.lower() for w in re.findall(r"\w+", payer_name) if len(w) > 1)
    member_words = set(w.lower() for w in re.findall(r"\w+", member_full_name) if len(w) > 1)
    if not payer_words or not member_words:
        return False
    overlap = payer_words & member_words
    return len(overlap) >= 1


@app.post("/apply-payment", response_model=ApplyPaymentResponse)
def apply_payment(req: ApplyPaymentRequest):
    if supabase is None:
        raise HTTPException(status_code=500, detail="Supabase not configured on server")

    # 1. Extract receipt data
    receipt = extract_and_normalize(req.bank, req.receipt_url)

    # 2. Fetch member from Supabase
    member_resp = supabase.table("members").select("*").eq("id", req.member_id).maybe_single().execute()
    member = member_resp.data if member_resp.data else None
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # 3. Cross-check payer name
    payer_matched = names_match(receipt.payer_name, member.get("full_name"))
    if not payer_matched:
        raise HTTPException(
            status_code=403,
            detail=f"Receipt payer name '{receipt.payer_name}' does not match your name '{member.get('full_name')}'. This receipt belongs to someone else."
        )

    # 4. Check for duplicate reference
    ref = receipt.reference
    if ref:
        dup = supabase.table("payment_declarations").select("id").eq("reference_number", ref).maybe_single().execute()
        if dup.data:
            raise HTTPException(status_code=409, detail=f"This receipt (ref: {ref}) has already been used to make a payment.")

    # 5. Fetch enrollments
    env_resp = supabase.table("member_enrollments").select("*").eq("member_id", req.member_id).execute()
    enrollments = env_resp.data or []

    # 6. Fetch existing payments for this member
    pay_resp = supabase.table("member_payments").select("*").eq("member_id", req.member_id).execute()
    existing_payments = pay_resp.data or []

    paid_keys = set()
    for p in existing_payments:
        if p.get("type") != "charity" and p.get("payment_for_month"):
            paid_keys.add((p["payment_for_year"], p["payment_for_month"]))

    # 7. Calculate matched months
    import datetime
    from calendar import monthrange

    def get_now_ethiopian():
        today = datetime.date.today()
        jd_offset = 1723856
        y = today.year
        m = today.month
        d = today.day
        a = (14 - m) // 12
        gy = y + 4800 - a
        gm = m + 12 * a - 3
        jd = d + (153 * gm + 2) // 5 + 365 * gy + gy // 4 - gy // 100 + gy // 400 - 32045
        jd_eth = jd - jd_offset
        eth_year = 4 * (jd_eth // 1461) + (jd_eth % 1461) // 365 - (jd_eth % 1461) // 1460
        n = (jd_eth % 1461) % 365 + 365 * ((jd_eth % 1461) // 1460)
        eth_month = n // 30 + 1
        return eth_year, eth_month

    current_year, current_month = get_now_ethiopian()
    current_total = current_year * 13 + current_month

    matched_months: list[MatchedMonth] = []
    remaining = receipt.amount or 0

    for env in sorted(enrollments, key=lambda e: e.get("enrollment_date", "")):
        if env.get("status") != "active":
            continue

        cat_data = supabase.table("member_categories").select("monthly_fee").eq("name", env.get("category_name")).maybe_single().execute()
        monthly_fee = (cat_data.data or {}).get("monthly_fee", 0) if cat_data.data else 0
        if member.get("agreed_monthly_fee"):
            monthly_fee = member["agreed_monthly_fee"]
        if member.get("extra_monthly_fee", 0) > 0:
            monthly_fee += member["extra_monthly_fee"]

        if monthly_fee <= 0:
            continue

        env_date = env.get("enrollment_date", "")
        try:
            env_dt = datetime.datetime.strptime(env_date, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue

        jd_offset = 1723856
        y = env_dt.year
        m = env_dt.month
        d = env_dt.day
        a = (14 - m) // 12
        gy = y + 4800 - a
        gm = m + 12 * a - 3
        jd = d + (153 * gm + 2) // 5 + 365 * gy + gy // 4 - gy // 100 + gy // 400 - 32045
        jd_eth = jd - jd_offset
        eth_y = 4 * (jd_eth // 1461) + (jd_eth % 1461) // 365 - (jd_eth % 1461) // 1460
        n = (jd_eth % 1461) % 365 + 365 * ((jd_eth % 1461) // 1460)
        eth_m = n // 30 + 1

        check_y = eth_y
        check_m = eth_m

        for _ in range(500):
            if check_y * 13 + check_m > current_total:
                break
            key = (check_y, check_m)
            is_pagume = (check_m == 13)

            if key not in paid_keys and not is_pagume and remaining >= monthly_fee:
                matched_months.append(MatchedMonth(
                    month=check_m, year=check_y,
                    enrollment_id=env["id"],
                    amount=monthly_fee
                ))
                remaining -= monthly_fee

            check_m += 1
            if check_m > 13:
                check_m = 1
                check_y += 1

    if not matched_months:
        raise HTTPException(
            status_code=422,
            detail=f"The receipt amount ({receipt.amount} ETB) does not cover any unpaid months."
        )

    # 8. Create payment records (use service_role — bypasses RLS)
    declaration_rows = []
    payment_rows = []
    now_iso = datetime.datetime.utcnow().isoformat()

    for mm in matched_months:
        declaration_rows.append({
            "member_id": req.member_id,
            "enrollment_id": mm.enrollment_id,
            "amount": mm.amount,
            "payment_method": "receipt-verified",
            "payment_for_month": mm.month,
            "payment_for_year": mm.year,
            "reference_number": ref or req.receipt_url,
            "type": "membership",
            "status": "approved",
            "receipt_verified": True,
            "receipt_data": receipt.model_dump(),
            "receipt_url": req.receipt_url,
        })
        payment_rows.append({
            "member_id": req.member_id,
            "enrollment_id": mm.enrollment_id,
            "amount": mm.amount,
            "payment_for_month": mm.month,
            "payment_for_year": mm.year,
            "reference_number": ref or req.receipt_url,
            "type": "membership",
            "payment_date": now_iso,
        })

    supabase.table("payment_declarations").insert(declaration_rows).execute()
    supabase.table("member_payments").insert(payment_rows).execute()

    logger.info(
        "Applied payment for member %s: %d months, total %.2f ETB, ref=%s",
        req.member_id, len(matched_months), sum(m.amount for m in matched_months), ref
    )

    return ApplyPaymentResponse(
        success=True,
        message=f"Payment applied: {len(matched_months)} month(s) covered.",
        receipt=receipt,
        matched_months=matched_months,
        payer_matched=True,
    )
