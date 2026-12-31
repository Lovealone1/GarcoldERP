"""Reglas de negocio.

Solo se abona a una compra a crédito con saldo. El importe debe ser positivo,
no exceder la deuda y estar cubierto por el banco. El pago reduce el saldo
pendiente y los fondos del banco. La eliminación revierte el movimiento.
"""

from datetime import datetime
from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_rules import Rule
from app.core.logger import logger
from app.utils.date_utils import now_colombian_time
from app.v1_0.schemas import PurchasePaymentCreate, TransactionCreate
from app.v1_0.entities import PurchasePaymentDTO, PurchasePaymentViewDTO
from app.v1_0.repositories import (
    PurchaseRepository,
    StatusRepository,
    PurchasePaymentRepository,
    BankRepository,
)
from app.v1_0.services.transaction_service import TransactionService
from app.core.realtime import publish_realtime_event

class PurchasePaymentService:
    """
    Service to manage payments for credit purchases.
    Mirrors SalePaymentService behavior, but money flows out of the bank.
    """

    def __init__(
        self,
        purchase_repository: PurchaseRepository,
        status_repository: StatusRepository,
        purchase_payment_repository: PurchasePaymentRepository,
        bank_repository: BankRepository,
        transaction_service: TransactionService,
    ) -> None:
        self.purchase_repository = purchase_repository
        self.status_repository = status_repository
        self.purchase_payment_repository = purchase_payment_repository
        self.bank_repository = bank_repository
        self.transaction_service = transaction_service

    async def create_purchase_payment(
        self,
        payload: PurchasePaymentCreate,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> PurchasePaymentDTO:
        """
        Register a payment for a credit purchase and update balances.

        Operations:
        - Validate that the purchase exists.
        - Validate that the purchase is a credit purchase ("compra credito").
        - Validate payment amount against the current purchase balance.
        - Validate that the source bank exists and has sufficient balance.
        - Create a purchase payment record.
        - Decrease the purchase balance.
        - If the balance reaches zero, update status to "compra cancelada" when available.
        - Decrease the bank balance by the payment amount.
        - Create a "Pago compra" transaction entry.
        - After commit, optionally emit realtime events:
          - purchase_payment:created
          - purchase:updated

        Args:
            payload: Data for the purchase payment (purchase_id, bank_id, amount).
            db: Active async database session.
            channel_id: Optional realtime channel identifier for event publishing.

        Returns:
            PurchasePaymentDTO representing the created payment.

        Raises:
            HTTPException:
                - If the purchase does not exist.
                - If the purchase is not a credit purchase.
                - If the payment amount is invalid or exceeds the pending balance.
                - If the bank does not exist or has insufficient balance.
            Exception:
                - Propagated if any database operation fails (after rollback).
        """
        async def _run() -> tuple[PurchasePaymentDTO, int]:
            purchase = await self.purchase_repository.get_by_id(
                payload.purchase_id,
                session=db,
            )
            if not purchase:
                raise Rule.PURCHASE_NOT_FOUND.error(
                    status_code=404,
                    detail="Purchase not found.",
                )

            status_row = await self.status_repository.get_by_id(
                purchase.status_id,
                session=db,
            )
            if not status_row or (status_row.name or "").lower() != "compra credito":
                raise Rule.CREDIT_PURCHASE_REQUIRED.error(
                    status_code=400,
                    detail="Only credit purchases can receive payments.",
                )

            remaining = float(purchase.balance or 0.0)
            amount = float(payload.amount or 0.0)

            if remaining <= 0:
                raise Rule.PURCHASE_SETTLED.error(
                    status_code=400,
                    detail="Purchase has no pending balance.",
                )

            if amount <= 0 or amount > remaining:
                raise Rule.PAYMENT_OUT_OF_RANGE.error(
                    status_code=400,
                    detail="Invalid amount or exceeds pending balance.",
                    requested=amount, pending=remaining,
                )

            bank = await self.bank_repository.get_by_id(
                payload.bank_id,
                session=db,
            )
            if not bank:
                raise Rule.BANK_NOT_FOUND.error(
                    status_code=404,
                    detail="Bank not found.",
                )

            if float(bank.balance or 0.0) < amount:
                raise Rule.BANK_FUNDS.error(
                    status_code=400,
                    detail="Insufficient bank balance.",
                )

            payment = await self.purchase_payment_repository.create_payment(
                payload,
                session=db,
            )

            new_balance = remaining - amount
            await self.purchase_repository.update_purchase(
                purchase.id,
                {"balance": new_balance},
                session=db,
            )

            if new_balance == 0:
                canceled = await self.status_repository.get_by_name(
                    "compra cancelada",
                    session=db,
                )
                if canceled:
                    await self.purchase_repository.update_purchase(
                        purchase.id,
                        {"status_id": canceled.id},
                        session=db,
                    )

            await self.bank_repository.decrease_balance(
                payload.bank_id,
                amount,
                session=db,
            )

            try:
                tx_type_id = await self.transaction_service.type_repo.get_id_by_name(
                    "Pago compra",
                    session=db,
                )
            except Exception as e:
                logger.warning(
                    "[PurchasePaymentService] get_id_by_name failed: %s",
                    e,
                    exc_info=True,
                )
                tx_type_id = None

            await self.transaction_service.insert_transaction(
                TransactionCreate(
                    bank_id=payload.bank_id,
                    amount=amount,
                    type_id=tx_type_id,
                    description=f"{payment.id} Abono compra {payload.purchase_id}",
                    created_at=getattr(payment, "created_at", now_colombian_time()),
                ),
                db=db,
            )

            dto = PurchasePaymentDTO(
                id=payment.id,
                purchase_id=payment.purchase_id,
                bank_id=payment.bank_id,
                amount=payment.amount,
                created_at=getattr(payment, "created_at", now_colombian_time()),
            )

            return dto, purchase.id

        if not db.in_transaction():
            await db.begin()

        try:
            dto, purchase_id = await _run()
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        if channel_id:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="purchase_payment",
                    action="created",
                    payload={
                        "id": dto.id,
                        "purchase_id": dto.purchase_id,
                    },
                )
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="purchase",
                    action="updated",
                    payload={"id": purchase_id},
                )
                logger.info(
                    "[PurchasePaymentService] Realtime purchase payment created events published: payment_id=%s purchase_id=%s",
                    dto.id,
                    purchase_id,
                )
            except Exception as e:
                logger.error(
                    "[PurchasePaymentService] realtime publish failed: %s",
                    e,
                    exc_info=True,
                )

        return dto

    async def delete_purchase_payment(
        self,
        payment_id: int,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> bool:
        """
        Delete a purchase payment and restore related balances.

        Operations:
        - Ensure the payment exists; return False if not found.
        - Ensure associated purchase exists.
        - If purchase status is "compra cancelada", switch it back to "compra credito" when possible.
        - Increase the purchase balance by the payment amount.
        - Increase the bank balance by the payment amount.
        - Delete the purchase payment record.
        - Delete the associated "Pago compra" transaction.
        - After commit, optionally emit realtime events:
          - purchase_payment:deleted
          - purchase:updated

        Args:
            payment_id: Identifier of the payment to delete.
            db: Active async database session.
            channel_id: Optional realtime channel identifier for event publishing.

        Returns:
            True if the payment existed and was deleted, False if no payment was found.

        Raises:
            HTTPException:
                - If the associated purchase does not exist.
            Exception:
                - Propagated if any database operation fails (after rollback).
        """
        async def _run() -> tuple[bool, Optional[int]]:
            payment = await self.purchase_payment_repository.get_by_id(
                payment_id,
                session=db,
            )
            if not payment:
                return False, None

            purchase = await self.purchase_repository.get_by_id(
                payment.purchase_id,
                session=db,
            )
            if not purchase:
                raise Rule.ASSOCIATED_PURCHASE_NOT_FOUND.error(
                    status_code=404,
                    detail="Associated purchase not found",
                )

            current_status = await self.status_repository.get_by_id(
                purchase.status_id,
                session=db,
            )
            if current_status and (current_status.name or "").lower() == "compra cancelada":
                credit_status = await self.status_repository.get_by_name(
                    "compra credito",
                    session=db,
                )
                if credit_status:
                    await self.purchase_repository.update_purchase(
                        purchase.id,
                        {"status_id": credit_status.id},
                        session=db,
                    )

            amount = float(payment.amount or 0.0)
            new_balance = float(purchase.balance or 0.0) + amount

            await self.purchase_repository.update_purchase(
                purchase.id,
                {"balance": new_balance},
                session=db,
            )

            await self.bank_repository.increase_balance(
                payment.bank_id,
                amount,
                session=db,
            )

            await self.purchase_payment_repository.delete_payment(
                payment_id,
                session=db,
            )

            await self.transaction_service.delete_purchase_payment_transaction(
                payment_id,
                payment.purchase_id,
                db=db,
            )

            return True, purchase.id

        if not db.in_transaction():
            await db.begin()

        try:
            ok, purchase_id = await _run()
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        if not ok:
            return False

        if channel_id and purchase_id is not None:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="purchase_payment",
                    action="deleted",
                    payload={
                        "id": payment_id,
                        "purchase_id": purchase_id,
                    },
                )
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="purchase",
                    action="updated",
                    payload={"id": purchase_id},
                )
                logger.info(
                    "[PurchasePaymentService] Realtime purchase payment deleted events published: payment_id=%s purchase_id=%s",
                    payment_id,
                    purchase_id,
                )
            except Exception as e:
                logger.error(
                    "[PurchasePaymentService] realtime publish failed: %s",
                    e,
                    exc_info=True,
                )

        return True

    async def list_purchase_payments(
        self, purchase_id: int, db: AsyncSession
    ) -> List[PurchasePaymentViewDTO]:
        """
        List all payments made for a given purchase as view-friendly DTOs.

        For each payment:
        - Resolves and caches the bank name.
        - Includes the current remaining balance of the purchase.
        - Exposes the paid amount and creation timestamp.

        Args:
            purchase_id: Identifier of the purchase whose payments will be listed.
            db: Active async database session.

        Returns:
            List of PurchasePaymentViewDTO for all payments of the given purchase.
            Returns an empty list if no payments exist.
        """
        payments = await self.purchase_payment_repository.list_by_purchase(purchase_id, session=db)
        if not payments:
            return []

        purchase = await self.purchase_repository.get_by_id(purchase_id, session=db)
        remaining_balance = float(getattr(purchase, "balance", 0.0) or 0.0)

        bank_name_cache: dict[int, str] = {}
        result: List[PurchasePaymentViewDTO] = []

        for p in payments:
            if p.bank_id not in bank_name_cache:
                bank = await self.bank_repository.get_by_id(p.bank_id, session=db)
                bank_name_cache[p.bank_id] = bank.name if bank else "Desconocido"

            result.append(
                PurchasePaymentViewDTO(
                    id=p.id,
                    purchase_id=p.purchase_id,
                    bank=bank_name_cache[p.bank_id],
                    remaining_balance=remaining_balance,
                    amount_paid=float(p.amount or 0.0),
                    created_at=p.created_at,
                )
            )

        return result
