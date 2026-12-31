from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.error_handlers import install_error_handlers
from app.v1_0.services.sale_service import SaleService


def test_error_correlation():
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/example/{number}")
    async def example(number: int):
        try:
            raise ValueError("private data")
        except ValueError:
            raise HTTPException(500, "Failed to finalize sale")

    with TestClient(app) as client, patch("app.core.error_handlers.logger") as log:
        result = client.get("/example/1")
        assert result.json() == {"detail": "Failed to finalize sale"}
        assert result.status_code == 500
        args = log.error.call_args.args
        message = args[0] % args[1:]
        assert result.headers["X-Error-ID"] in message
        assert "ValueError" in message and "example/{number}" in message
        assert "private data" not in message
        result = client.get("/example/secret")
        assert result.status_code == 422
        args = log.warning.call_args.args
        message = args[0] % args[1:]
        assert "int_parsing" in message and "secret" not in message


def test_below_cost():
    app = FastAPI()
    install_error_handlers(app)
    product = SimpleNamespace(reference="2025", purchase_price=1300)
    service = SimpleNamespace(product_repository=AsyncMock())
    service.product_repository.get_by_id.return_value = product

    @app.get("/profit/{price}")
    async def profit(price: int):
        item = SimpleNamespace(product_id=8, quantity=5, unit_price=price)
        return await SaleService._compute_profit_items(service, 1, [item], None)

    with TestClient(app) as client, patch("app.core.error_handlers.logger") as log:
        result = client.get("/profit/1200")
        assert result.status_code == 400
        assert "2025" in result.text and "#1" in result.text and "1300" not in result.text
        assert "below_cost" in log.warning.call_args.args[-1]
        assert client.get("/profit/1300").json()[0]["total_profit"] == 0
