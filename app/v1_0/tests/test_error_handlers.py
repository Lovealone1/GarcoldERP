from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.error_handlers import install_error_handlers
from app.core.error_rules import Rule
from app.v1_0.services.sale_service import SaleService


def test_error_correlation():
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/example/{number}")
    async def example(number: int):
        try:
            raise ValueError("private data")
        except ValueError:
            raise Rule.FINALIZE_SALE.error(500, "Failed to finalize sale")

    with TestClient(app) as client, patch("app.core.error_handlers.logger") as log:
        result = client.get("/example/1")
        assert result.json()["detail"] == "Failed to finalize sale"
        assert result.json()["code"] == "FINALIZE_SALE"
        assert result.json()["error_id"] == result.headers["X-Error-ID"]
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


def test_public_api_contract():
    from fastapi import Query

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/bank")
    async def bank(amount: int = Query(gt=0)):
        if amount == 1:
            raise Rule.BANK_INVALID.error(400, "private data")
        if amount == 2:
            raise Rule.BANK_FUNDS.error(400, available=30, requested=40)
        raise RuntimeError("private data")

    with TestClient(app, raise_server_exceptions=False) as client:
        for path, status, code in [
            ("/bank?amount=0", 422, "REQUEST_INVALID"),
            ("/bank?amount=1", 400, "BANK_INVALID"),
            ("/bank?amount=2", 400, "BANK_FUNDS"),
            ("/bank?amount=3", 500, "INTERNAL_ERROR"),
            ("/missing", 404, "ROUTE_NOT_FOUND"),
        ]:
            result = client.get(path)
            body = result.json()
            assert result.status_code == status
            assert body["code"] == code
            assert body["message"] == Rule[code].value
            assert body["error_id"] == result.headers["X-Error-ID"]
            assert "private data" not in result.text and "available" not in result.text
            if status == 422:
                assert body["detail"] == [{
                    "type": "greater_than", "loc": ["query", "amount"],
                    "msg": "Debe ser mayor que 0.",
                }]
        assert "GET" in client.post("/bank").headers["allow"]


def test_purchase_error_includes_line_number():
    from app.v1_0.services.purchase_service import PurchaseService

    app = FastAPI()
    install_error_handlers(app)

    @app.post("/purchase")
    async def purchase():
        cart = [{"product_id": 1, "quantity": q, "unit_price": 1} for q in (1, 0)]
        return await PurchaseService._build_items_from_cart(None, cart, 1)

    with TestClient(app) as client:
        result = client.post("/purchase")
        assert result.status_code == 400
        assert result.json()["code"] == "ITEM_QUANTITY"
        assert "#2" in result.json()["message"]


def test_explicit_http_rejections_use_catalog():
    """Business rules must remain discoverable without matching error text."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for path in root.rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = ast.unparse(node.func)
            assert target.split(".")[-1] != "HTTPException", (path, node.lineno)
            if target.startswith("Rule.") and target.endswith(".error"):
                assert target.split(".")[1] in Rule.__members__, (path, node.lineno)
