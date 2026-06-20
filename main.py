import os
import re
import logging
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from ethiobank_receipts import extract_receipt

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("receipt-verifier")

app = FastAPI(title="Receipt Verifier", version="2.0.0")


class ExtractRequest(BaseModel):
    bank: str
    url: str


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
    return {"status": "ok"}


@app.post("/extract", response_model=ExtractResponse)
def extract(req: ExtractRequest):
    data = extract_and_normalize(req.bank, req.url)
    return ExtractResponse(success=True, data=data, bank=req.bank.lower().strip())
