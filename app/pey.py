"""Cliente mínimo de la API de Pey (https://docs.pey.mx)."""

import secrets
from dataclasses import dataclass
from decimal import Decimal

import httpx

from .config import Settings


class PeyError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"Pey respondió {status}: {body[:300]}")
        self.status = status
        self.body = body


@dataclass
class QrResult:
    id: str
    qr_string: str
    qr_image: str | None


@dataclass
class PushResult:
    transaction_id: str
    codi_id: str


class PeyClient:
    def __init__(self, settings: Settings):
        self.s = settings

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.pey_api_key}"}

    def _base_body(self, amount: Decimal, concept: str, num_ref: str, metadata: dict) -> dict:
        body = {
            "amount": float(amount),
            "concept": concept[:40],  # Pey limita concept a 40 caracteres
            "expiration": self.s.hold_seconds,
            "numRef": num_ref,
            "metadata": {k: str(v) for k, v in metadata.items()},
        }
        if self.s.pey_bank_account_id:
            body["bankAccountId"] = self.s.pey_bank_account_id
        return body

    async def _post(self, path: str, body: dict) -> dict:
        async with httpx.AsyncClient(base_url=self.s.pey_api_base, timeout=20) as client:
            r = await client.post(path, json=body, headers=self._headers())
        if r.status_code >= 400:
            raise PeyError(r.status_code, r.text)
        return r.json()

    async def create_qr(
        self, amount: Decimal, concept: str, num_ref: str, metadata: dict
    ) -> QrResult:
        if self.s.pey_dry_run:
            return QrResult(id=f"DRY{secrets.token_hex(8)}", qr_string="DRY-RUN", qr_image=None)
        body = self._base_body(amount, concept, num_ref, metadata) | {"generateImage": True}
        data = await self._post("/codi/qr", body)
        return QrResult(id=data["id"], qr_string=data["qrString"], qr_image=data.get("qrImage"))

    async def create_push(
        self, amount: Decimal, phone: str, concept: str, num_ref: str, metadata: dict
    ) -> PushResult:
        if self.s.pey_dry_run:
            return PushResult(transaction_id=f"DRY{secrets.token_hex(8)}", codi_id="0" * 20)
        body = self._base_body(amount, concept, num_ref, metadata) | {"phoneNumber": phone}
        data = await self._post("/codi/pn", body)
        return PushResult(transaction_id=data["transactionId"], codi_id=data["codiId"])
