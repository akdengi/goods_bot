"""Ozon Delivery API (Ozon Доставка для бизнеса): статусы отправлений.

Только чтение: используется для отслеживания посылок, которые Тильда создаёт
через службу «Доставка до ПВЗ Озон».
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from shipping import DeliveryProvider, Shipment, ShippingError

TOKEN_URL = "https://xapi.ozon.ru/oauth/token"
BASE_URL = "https://api-delivery.ozon.ru"
SCOPES = ["delivery-api.all"]

OZON_DELIVERY_STATUS_LABELS = {
    "created": "Создано",
    "forming": "В процессе подтверждения",
    "forming_failed": "Ошибка подтверждения",
    "ready_for_shipping": "Готово к отгрузке",
    "in_container": "В грузоместе",
    "acceptance_in_progress": "Идёт приёмка",
    "on_way": "Доставляется",
    "not_accepted_to_delivery": "Не принято в сортировочном центре",
    "in_delivery_point": "В пункте выдачи",
    "in_courier_service": "У курьера Ozon",
    "delivered": "Доставлено",
    "canceled": "Отменено",
}

PICKUP_STATUS = "in_delivery_point"


class OzonDeliveryError(Exception):
    pass


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class OzonDeliveryClient:
    def __init__(self, client_id: str = "", client_secret: str = ""):
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self._token = ""
        self._token_expires_at = 0.0
        self._cookies: Dict[str, str] = {}

    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def _request_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        """POST с обработкой антибот-редиректов Ozon (302/307 + Set-Cookie)."""
        cookies = dict(self._cookies)
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
            for _ in range(5):
                try:
                    resp = await client.post(url, headers=headers, json=payload, cookies=cookies)
                except httpx.HTTPError as e:
                    raise OzonDeliveryError(f"сетевая ошибка: {e}") from e
                for key, value in resp.cookies.items():
                    cookies[key] = value
                self._cookies.update(cookies)
                if resp.status_code in (302, 307):
                    location = resp.headers.get("location")
                    if not location:
                        break
                    url = str(httpx.URL(url).join(location))
                    continue
                if resp.status_code == 401:
                    self._token = ""
                    raise OzonDeliveryError("Ozon Доставка: не авторизован (проверьте ключи приложения)")
                if resp.status_code >= 400:
                    raise OzonDeliveryError(f"Ozon Доставка: HTTP {resp.status_code}: {resp.text[:300]}")
                try:
                    data = resp.json()
                except ValueError as e:
                    raise OzonDeliveryError(f"Ozon Доставка: некорректный JSON: {e}") from e
                return data if isinstance(data, dict) else {}
        raise OzonDeliveryError("Ozon Доставка: слишком много редиректов")

    async def _access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token
        if not self.configured():
            raise OzonDeliveryError(
                "Ozon Доставка не настроена: заполните OZON_DELIVERY_CLIENT_ID и OZON_DELIVERY_CLIENT_SECRET в .env"
            )
        data = await self._request_json(
            TOKEN_URL,
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
                "scope": SCOPES,
            },
            {"Content-Type": "application/json"},
        )
        token = data.get("access_token")
        if not token:
            raise OzonDeliveryError("Ozon OAuth: в ответе нет access_token")
        try:
            expires = float(data.get("expires_in"))
        except (TypeError, ValueError):
            expires = now + 1800
        # expires_in приходит и числом секунд, и абсолютной меткой Unix.
        self._token_expires_at = expires if expires > now else now + max(expires, 60)
        self._token = str(token)
        return self._token

    async def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        token = await self._access_token()
        return await self._request_json(
            BASE_URL + path,
            payload,
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )

    async def search_postings(self, since: datetime, to: datetime, limit: int = 200) -> List[Dict[str, Any]]:
        postings: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        remaining = max(1, int(limit))
        while remaining > 0:
            pagination: Dict[str, Any] = {"limit": min(remaining, 100)}
            if cursor:
                pagination["cursor"] = cursor
            data = await self._post(
                "/v1/posting/search",
                {
                    "filters": {
                        "created_at_from": _iso_utc(since),
                        "created_at_to": _iso_utc(to),
                    },
                    "pagination": pagination,
                },
            )
            page = [p for p in (data.get("postings") or []) if isinstance(p, dict)]
            postings.extend(page)
            remaining -= len(page)
            cursor = data.get("next_cursor")
            if not cursor or not page:
                break
        return postings[:limit]


class OzonDeliveryApiProvider(DeliveryProvider):
    """Отправления Ozon Доставки для бизнеса (то, что создаёт Тильда)."""

    key = "ozon_delivery"
    title = "Ozon Доставка"
    emoji = "🔵"

    def __init__(self, client: Any):
        self.client = client

    def configured(self) -> bool:
        return bool(self.client and getattr(self.client, "configured", lambda: False)())

    async def fetch(self, since: datetime, to: datetime, limit: int = 200) -> List[Shipment]:
        if not self.configured():
            raise ShippingError("Ozon Доставка не настроена")
        try:
            postings = await self.client.search_postings(since, to, min(limit, 200))
        except Exception as e:
            raise ShippingError(f"Ozon Доставка: {e}") from e

        result: List[Shipment] = []
        for p in postings:
            status = str(p.get("status") or "").lower()
            delivery = p.get("delivery") if isinstance(p.get("delivery"), dict) else {}
            address = str(delivery.get("full_address") or "")
            changed_at = p.get("status_changed_at")
            result.append(
                Shipment(
                    provider=self.key,
                    shipment_id=str(p.get("posting_number") or p.get("order_number") or ""),
                    status=OZON_DELIVERY_STATUS_LABELS.get(status, status or "—"),
                    created_at=p.get("created_at"),
                    expected_at=p.get("delivery_at") or p.get("original_delivery_at"),
                    delivered_at=changed_at if status == "delivered" else None,
                    pickup_ready_at=changed_at if status == PICKUP_STATUS else None,
                    storage_expires_at=p.get("storage_expires_at"),
                    product=p.get("description"),
                    destination=address,
                    pickup_point=address if status == PICKUP_STATUS else None,
                    tracking=p.get("posting_number"),
                    status_code=status.upper(),
                    is_delivered=status == "delivered",
                    is_cancelled=status == "canceled",
                    extra={
                        "external_id": str(p.get("posting_external_id") or ""),
                        "order_number": str(p.get("order_number") or ""),
                        "raw_status": status,
                    },
                )
            )
        return result
