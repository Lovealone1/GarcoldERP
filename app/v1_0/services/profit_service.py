"""Reglas de negocio.

La consulta individual por venta requiere un registro de utilidad.
Una consulta de colección puede no tener resultados.
"""

from datetime import datetime
from math import ceil
from typing import List

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_rules import Rule
from app.v1_0.entities import ProfitDTO, ProfitItemDTO, ProfitPageDTO
from app.v1_0.models import Profit
from app.v1_0.repositories import (
    ProductRepository,
    ProfitItemRepository,
    ProfitRepository,
)
from app.utils.tx import maybe_begin

class ProfitService:
    """Application service for profit summaries and per-item profit details."""

    def __init__(
        self,
        profit_repository: ProfitRepository,
        profit_item_repository: ProfitItemRepository,
        product_repository: ProductRepository,
    ) -> None:
        self.profit_repository = profit_repository
        self.profit_item_repository = profit_item_repository
        self.product_repository = product_repository
        self.PAGE_SIZE = 16

    #: Upper bound on client-supplied page_size.
    MAX_PAGE_SIZE = 100

    async def summarize_profits(
        self,
        db: AsyncSession,
        q: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> dict:
        return await self.profit_repository.summarize(
            session=db, q=q, date_from=date_from, date_to=date_to
        )

    async def list_profits(
        self,
        page: int,
        db: AsyncSession,
        page_size: int | None = None,
        q: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> ProfitPageDTO:
        """
        Return paginated profit records.

        Args:
            page: 1-based page number.
            db: Active async SQLAlchemy session.

        Returns:
            ProfitPageDTO with items and pagination metadata.
        """
        page_size = min(page_size or self.PAGE_SIZE, self.MAX_PAGE_SIZE)
        offset = max(page - 1, 0) * page_size

        items, total, *_ = await self.profit_repository.list_paginated(
            offset=offset,
            limit=page_size,
            session=db,
            q=q,
            date_from=date_from,
            date_to=date_to,
        )

        # One query for the whole page, instead of one request per row from
        # the browser.
        customer_by_sale = await self.profit_repository.customer_names_for(
            [p.sale_id for p in items], session=db
        )

        view_items = [
            ProfitDTO(
                id=p.id,
                sale_id=p.sale_id,
                profit=float(p.profit) if p.profit is not None else 0.0,
                created_at=p.created_at,
                customer=customer_by_sale.get(p.sale_id),
            )
            for p in items
        ]

        total = int(total or 0)
        total_pages = max(1, ceil(total / page_size)) if total else 1

        return ProfitPageDTO(
            items=view_items,
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        )

    async def get_by_sale_id(self, sale_id: int, db: AsyncSession) -> Profit:
        """
        Return the Profit row associated with a sale.

        Args:
            sale_id: Sale identifier.
            db: Active async SQLAlchemy session.

        Raises:
            HTTPException: 404 if no profit exists for the sale.

        Returns:
            Profit ORM instance.
        """
        async with maybe_begin(db):
            profit = await self.profit_repository.get_by_sale(sale_id=sale_id, session=db)
            if not profit:
                raise Rule.SALE_PROFIT_NOT_FOUND.error(status_code=404, detail="Profit not found for the given sale.")
            return profit

    async def get_details_by_sale(self, sale_id: int, db: AsyncSession) -> List[ProfitItemDTO]:
        """
        Return per-item profit details for a sale.

        Each DTO includes product reference and description. If the DB provides
        a generated `profit_total`, this method still computes a fallback
        as `(sale_price - purchase_price) * quantity`.

        Args:
            sale_id: Sale identifier.
            db: Active async SQLAlchemy session.

        Returns:
            List of ProfitItemDTO.
        """
        async with maybe_begin(db):
            rows = await self.profit_item_repository.get_by_sale(sale_id=sale_id, session=db)

            dtos: List[ProfitItemDTO] = []
            for r in rows:
                prod = await self.product_repository.get_by_id(r.product_id, session=db)
                reference = getattr(prod, "reference", None) if prod else None
                description = getattr(prod, "description", None) if prod else None

                try:
                    unit_profit = float(r.sale_price) - float(r.purchase_price)
                    total_profit = unit_profit * int(r.quantity)
                except Exception:
                    total_profit = float(getattr(r, "profit_total", 0.0) or 0.0)

                dtos.append(
                    ProfitItemDTO(
                        sale_id=r.sale_id,
                        product_id=r.product_id,
                        reference=reference,
                        description=description,
                        quantity=int(r.quantity),
                        purchase_price=float(r.purchase_price),
                        sale_price=float(r.sale_price),
                        profit_total=float(total_profit),
                    )
                )

        return dtos
