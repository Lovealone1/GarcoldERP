"""Reglas de negocio.

La factura requiere venta, cliente y empresa existentes. El régimen de la
empresa debe corresponder a uno de los valores fiscales admitidos.
"""

from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from zoneinfo import ZoneInfo

from app.core.error_rules import Rule
from app.v1_0.entities import (
    CompanyDTO,
    CustomerDTO,
    Regimen,
    SaleInvoiceDTO,
    SaleItemViewDescDTO,
)
from app.v1_0.repositories import (
    BankRepository,
    CompanyRepository,
    CustomerRepository,
    ProductRepository,
    SaleItemRepository,
    SaleRepository,
    StatusRepository,
)


class InvoiceService:
    """Builds invoice DTOs from persisted sales and related entities."""

    def __init__(
        self,
        customer_repository: CustomerRepository,
        company_repository: CompanyRepository,
        sale_item_repository: SaleItemRepository,
        sale_repository: SaleRepository,
        bank_repository: BankRepository,
        status_repository: StatusRepository,
        product_repository: ProductRepository,
    ) -> None:
        self.customer_repository = customer_repository
        self.company_repository = company_repository
        self.sale_item_repository = sale_item_repository
        self.sale_repository = sale_repository
        self.bank_repository = bank_repository
        self.status_repository = status_repository
        self.product_repository = product_repository
        self.company_id = 1

    def fmt_dt(
        self,
        dt: Optional[datetime],
        fmt: str = "%Y-%m-%d %H:%M",
        tz: str = "America/Bogota",
    ) -> Optional[str]:
        """Format a datetime in the target timezone. Treat naive as UTC.

        Args:
            dt: Datetime to format. Returns None if dt is None.
            fmt: strftime pattern.
            tz: IANA timezone name.

        Returns:
            Formatted datetime string or None.
        """
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(tz)).strftime(fmt)

    async def generate_from_sale(self, sale_id: int, db: AsyncSession) -> SaleInvoiceDTO:
        """Compose a SaleInvoiceDTO resolving customer, company, items, status, and bank.

        Args:
            sale_id: Sale identifier.
            db: Active async DB session.

        Returns:
            SaleInvoiceDTO with all printable data.

        Raises:
            HTTPException: 404 if sale, customer, or company are missing.
                            400 if company regimen is invalid.
        """
        sale = await self.sale_repository.get_by_id(sale_id, session=db)
        if not sale:
            raise Rule.SALE_NOT_FOUND.error(status_code=404, detail="Sale not found")

        customer = await self.customer_repository.get_by_id(sale.customer_id, session=db)
        if not customer:
            raise Rule.CUSTOMER_NOT_FOUND.error(status_code=404, detail="Customer not found")

        customer_dto = CustomerDTO(
            id=customer.id,
            name=customer.name,
            tax_id=customer.tax_id,
            email=customer.email,
            phone=customer.phone,
            address=customer.address,
            city=customer.city,
            balance=customer.balance,
            created_at=customer.created_at,
        )

        bank = await self.bank_repository.get_by_id(sale.bank_id, session=db)
        account_number = getattr(bank, "account_number", None) if bank else None

        status_row = await self.status_repository.get_by_id(sale.status_id, session=db)
        status_name = getattr(status_row, "name", "Desconocido") if status_row else "Desconocido"

        items_model = await self.sale_item_repository.get_by_sale_id(sale.id, session=db)
        items: List[SaleItemViewDescDTO] = []
        for it in items_model:
            prod = await self.product_repository.get_by_id(it.product_id, session=db)
            reference = getattr(prod, "reference", "Desconocido") if prod else "Desconocido"
            description = (
                getattr(prod, "description", None)
                or getattr(prod, "name", None)
                or reference
            )
            items.append(
                SaleItemViewDescDTO(
                    sale_id=sale.id,
                    product_reference=reference,
                    product_description=description,
                    quantity=int(getattr(it, "quantity", 0)),
                    unit_price=float(getattr(it, "unit_price", 0.0) or 0.0),
                    total=float(getattr(it, "total", 0.0) or 0.0),
                )
            )

        company = await self.company_repository.get_by_id(self.company_id, session=db)
        if not company:
            raise Rule.COMPANY_NOT_FOUND.error(status_code=404, detail="Company not found")

        raw = (company.regimen or "").strip().upper().replace(" ", "_")
        try:
            regimen_enum = Regimen(raw)
        except ValueError:
            raise Rule.TAX_REGIME.error(status_code=400)

        company_dto = CompanyDTO(
            id=company.id,
            razon_social=company.razon_social,
            nombre_completo=company.nombre_completo,
            cc_nit=company.cc_nit,
            email_facturacion=company.email_facturacion,
            celular=company.celular,
            direccion=company.direccion,
            municipio=company.municipio,
            departamento=company.departamento,
            codigo_postal=company.codigo_postal,
            regimen=regimen_enum,
        )

        return SaleInvoiceDTO(
            sale_id=sale.id,
            date=sale.created_at,
            status=status_name,
            total=float(sale.total or 0.0),
            remaining_balance=float(sale.remaining_balance or 0.0),
            account_number=account_number,
            customer=customer_dto,
            company=company_dto,
            items=items,
        )
