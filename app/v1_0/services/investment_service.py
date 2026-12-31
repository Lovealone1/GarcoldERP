"""Reglas de negocio.

Un saldo inicial positivo requiere banco. Los saldos no pueden ser negativos.
La recarga requiere banco de origen. Los intereses y las recargas deben ser
positivos. Un retiro usa el destino indicado o el banco asociado, no excede
el saldo y elimina la inversión si se agota. La eliminación directa no
transfiere fondos.
"""

from math import ceil
from typing import List, Optional, Literal
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_rules import Rule
from app.core.logger import logger
from app.core.realtime import publish_realtime_event
from app.v1_0.entities import InvestmentDTO, InvestmentPageDTO
from app.v1_0.repositories import (
    InvestmentRepository,
    TransactionTypeRepository,
    BankRepository,
)
from app.v1_0.schemas import (
    InvestmentCreate,
    TransactionCreate,
    InvestmentAddBalanceIn,
    InvestmentWithdrawIn,
)
from .transaction_service import TransactionService
from app.utils.tx import maybe_begin


class InvestmentService:
    def __init__(
        self,
        investment_repository: InvestmentRepository,
        transaction_type_repository: TransactionTypeRepository,
        transaction_service: TransactionService,
        bank_repository: BankRepository,
    ) -> None:
        self.investment_repository = investment_repository
        self.transaction_type_repository = transaction_type_repository
        self.transaction_service = transaction_service
        self.bank_repository = bank_repository
        self.PAGE_SIZE = 10

    async def _require(
        self,
        investment_id: int,
        db: AsyncSession,
    ):
        """
        Ensure that an investment exists; otherwise raise 404.

        Args:
            investment_id: Investment identifier to fetch.
            db: Active async database session.

        Returns:
            ORM investment entity.

        Raises:
            HTTPException: With 404 status if the investment does not exist.
        """
        inv = await self.investment_repository.get_by_id(investment_id, db)
        if not inv:
            raise Rule.INVESTMENT_NOT_FOUND.error(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment not found.",
            )
        return inv

    async def create(
        self,
        payload: InvestmentCreate,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> InvestmentDTO:
        """
        Create a new investment and optionally register the initial contribution.

        Behavior:
        - Create investment record.
        - If payload.balance > 0:
            - Require bank_id.
            - Decrease the specified bank balance by that amount.
            - Insert an automatic "Aporte Inversion" transaction.

        Args:
            payload: InvestmentCreate with name, balance, bank_id, and dates.
            db: Active async database session.
            channel_id: Optional realtime channel to publish "investment:created".

        Returns:
            InvestmentDTO for the created investment.

        Raises:
            HTTPException:
                400 if bank_id is missing when initial balance > 0.
                500 if creation or side effects fail.
        """
        logger.info(
            "[InvestmentService] Creating investment: %s",
            payload.model_dump(),
        )

        async def _run() -> InvestmentDTO:
            i = await self.investment_repository.create_investment(payload, db)

            initial = float(payload.balance or 0.0)
            if initial > 0:
                bank_id = getattr(payload, "bank_id", None)
                if not bank_id:
                    raise Rule.INVESTMENT_INITIAL_BANK.error(
                        status_code=400,
                        detail="bank_id is required when initial balance > 0",
                    )

                await self.bank_repository.decrease_balance(
                    bank_id,
                    initial,
                    db,
                )

                t = await self.transaction_type_repository.get_by_name(
                    "Aporte Inversion",
                    session=db,
                )
                type_id = t.id if t else None

                tx = TransactionCreate(
                    bank_id=bank_id,
                    amount=initial,
                    type_id=type_id,
                    description=f"Aporte inicial a inversión {i.name}",
                    is_auto=True,
                    created_at=datetime.now(),
                )
                await self.transaction_service.insert_transaction(tx, db)

            logger.info(
                "[InvestmentService] Investment created ID=%s",
                i.id,
            )

            return InvestmentDTO(
                id=i.id,
                name=i.name,
                balance=i.balance,
                maturity_date=i.maturity_date,
            )

        if not db.in_transaction():
            await db.begin()
        try:
            dto = await _run()
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error(
                "[InvestmentService] Create failed: %s",
                e,
                exc_info=True,
            )
            raise Rule.CREATE_INVESTMENT.error(
                status_code=500,
                detail="Failed to create investment",
            )

        if channel_id:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="investment",
                    action="created",
                    payload={"id": dto.id},
                )
            except Exception as e:
                logger.error(
                    "[InvestmentService] RT publish failed (create): %s",
                    e,
                    exc_info=True,
                )

        return dto

    async def get(
        self,
        investment_id: int,
        db: AsyncSession,
    ) -> InvestmentDTO:
        """
        Get a single investment by ID.

        Args:
            investment_id: Investment identifier.
            db: Active async database session.

        Returns:
            InvestmentDTO with the current investment data.

        Raises:
            HTTPException:
                404 if not found.
                500 on unexpected errors.
        """
        logger.debug(
            "[InvestmentService] Get investment ID=%s",
            investment_id,
        )
        try:
            async with maybe_begin(db):
                i = await self._require(investment_id, db)
            return InvestmentDTO(
                id=i.id,
                name=i.name,
                balance=i.balance,
                maturity_date=i.maturity_date,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                "[InvestmentService] Get failed ID=%s: %s",
                investment_id,
                e,
                exc_info=True,
            )
            raise Rule.FETCH_INVESTMENT.error(
                status_code=500,
                detail="Failed to fetch investment",
            )

    async def list_all(
        self,
        db: AsyncSession,
    ) -> List[InvestmentDTO]:
        """
        List all investments without pagination.

        Args:
            db: Active async database session.

        Returns:
            List of InvestmentDTO.
        """
        logger.debug("[InvestmentService] List all investments")
        try:
            async with maybe_begin(db):
                rows = await self.investment_repository.list_all(db)
            return [
                InvestmentDTO(
                    id=i.id,
                    name=i.name,
                    balance=i.balance,
                    maturity_date=i.maturity_date,
                )
                for i in rows
            ]
        except Exception as e:
            logger.error(
                "[InvestmentService] List failed: %s",
                e,
                exc_info=True,
            )
            raise Rule.LIST_INVESTMENTS.error(
                status_code=500,
                detail="Failed to list investments",
            )

    async def list_paginated(
        self,
        page: int,
        db: AsyncSession,
    ) -> InvestmentPageDTO:
        """
        List investments in a paginated format.

        Args:
            page: 1-based page number.
            db: Active async database session.

        Returns:
            InvestmentPageDTO with items and pagination metadata.
        """
        offset = max(page - 1, 0) * self.PAGE_SIZE
        async with maybe_begin(db):
            items, total = await self.investment_repository.list_paginated(
                offset=offset,
                limit=self.PAGE_SIZE,
                session=db,
            )

        items_dto = [
            InvestmentDTO(
                id=i.id,
                name=i.name,
                balance=i.balance,
                maturity_date=i.maturity_date,
            )
            for i in items
        ]
        total = int(total or 0)
        total_pages = max(1, ceil(total / self.PAGE_SIZE)) if total else 1

        return InvestmentPageDTO(
            items=items_dto,
            page=page,
            page_size=self.PAGE_SIZE,
            total=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        )

    async def update_balance(
        self,
        investment_id: int,
        new_balance: float,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> InvestmentDTO:
        """
        Set an investment balance to an explicit non-negative value.

        Note:
        This method does not adjust related bank balances or create transactions.

        Args:
            investment_id: Investment identifier.
            new_balance: New balance value (must be >= 0).
            db: Active async database session.
            channel_id: Optional realtime channel for "investment:updated".

        Returns:
            Updated InvestmentDTO.

        Raises:
            HTTPException:
                400 if new_balance < 0.
                404 if investment not found.
                500 if update fails.
        """
        logger.info(
            "[InvestmentService] Update balance ID=%s -> %s",
            investment_id,
            new_balance,
        )

        if new_balance < 0:
            raise Rule.BALANCE_NONNEGATIVE.error(
                status_code=400,
                detail="Balance must be >= 0.",
            )

        async def _run() -> InvestmentDTO:
            i = await self.investment_repository.update_balance(
                investment_id,
                new_balance,
                db,
            )
            if not i:
                raise Rule.INVESTMENT_NOT_FOUND.error(
                    status_code=404,
                    detail="Investment not found.",
                )
            return InvestmentDTO(
                id=i.id,
                name=i.name,
                balance=i.balance,
                maturity_date=i.maturity_date,
            )

        if not db.in_transaction():
            await db.begin()
        try:
            dto = await _run()
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error(
                "[InvestmentService] Update balance failed ID=%s: %s",
                investment_id,
                e,
                exc_info=True,
            )
            raise Rule.UPDATE_INVESTMENT_BALANCE.error(
                status_code=500,
                detail="Failed to update investment balance",
            )

        if channel_id:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="investment",
                    action="updated",
                    payload={"id": dto.id},
                )
            except Exception as e:
                logger.error(
                    "[InvestmentService] RT publish failed (update_balance): %s",
                    e,
                    exc_info=True,
                )

        return dto

    async def add_balance(
        self,
        payload: InvestmentAddBalanceIn,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> InvestmentDTO:
        """
        Add balance to an investment as interest or as an external top-up.

        Modes:
        - kind="interest":
            - Increase investment balance.
            - Record "Interes Inversion" transaction on the investment bank.
        - kind="topup":
            - Require source_bank_id.
            - Decrease source bank balance.
            - Increase investment balance.
            - Record "Retiro" transaction from the source bank.

        Args:
            payload: InvestmentAddBalanceIn with investment_id, amount, kind, etc.
            db: Active async database session.
            channel_id: Optional realtime channel for "investment:updated".

        Returns:
            Updated InvestmentDTO.

        Raises:
            HTTPException:
                400 for invalid amount or missing source_bank_id.
                404 if investment not found or has no bound bank.
                500 on failure.
        """
        investment_id = payload.investment_id
        amount = payload.amount
        kind: Literal["interest", "topup"] = payload.kind

        if amount <= 0:
            raise Rule.AMOUNT_POSITIVE.error(
                status_code=400,
                detail="amount must be > 0",
            )

        async def _run() -> InvestmentDTO:
            inv_row = await self.investment_repository.get_by_id(
                investment_id,
                db,
            )
            if not inv_row:
                raise Rule.INVESTMENT_NOT_FOUND.error(
                    status_code=404,
                    detail="Investment not found.",
                )
            if not inv_row.bank_id:
                raise Rule.INVESTMENT_UNLINKED.error(
                    status_code=400,
                    detail="Investment has no bank bound.",
                )

            inv = await self.investment_repository.increment_balance(
                investment_id,
                amount,
                db,
            )
            if not inv:
                raise Rule.INVESTMENT_RELOAD.error(
                    status_code=404,
                    detail="Investment not found after update.",
                )

            if kind == "interest":
                t = await self.transaction_type_repository.get_by_name(
                    "Interes Inversion",
                    session=db,
                )
                type_id = t.id if t else None
                tx = TransactionCreate(
                    bank_id=inv_row.bank_id,
                    amount=amount,
                    type_id=type_id,
                    description=payload.description
                    or f"Interes Inversion {inv_row.name}",
                    is_auto=False,
                    created_at=datetime.now(),
                )
            else:
                if payload.source_bank_id is None:
                    raise Rule.INVESTMENT_SOURCE.error(
                        status_code=400,
                        detail="source_bank_id is required for kind='topup'",
                    )
                source_bank_id: int = payload.source_bank_id

                await self.bank_repository.decrease_balance(
                    source_bank_id,
                    amount,
                    db,
                )

                t = await self.transaction_type_repository.get_by_name(
                    "Retiro",
                    session=db,
                )
                type_id = t.id if t else None
                tx = TransactionCreate(
                    bank_id=source_bank_id,
                    amount=amount,
                    type_id=type_id,
                    description=payload.description
                    or f"Aporte a inversión {inv_row.name}",
                    is_auto=False,
                    created_at=datetime.now(),
                )

            await self.transaction_service.insert_transaction(tx, db)

            return InvestmentDTO(
                id=inv.id,
                name=inv.name,
                balance=inv.balance,
                maturity_date=inv.maturity_date,
            )

        if not db.in_transaction():
            await db.begin()
        try:
            dto = await _run()
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error(
                "[InvestmentService] add_balance failed inv_id=%s: %s",
                investment_id,
                e,
                exc_info=True,
            )
            raise Rule.ADD_INVESTMENT_BALANCE.error(
                status_code=500,
                detail="Failed to add investment balance",
            )

        if channel_id:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="investment",
                    action="updated",
                    payload={"id": dto.id},
                )
            except Exception as e:
                logger.error(
                    "[InvestmentService] RT publish failed (add_balance): %s",
                    e,
                    exc_info=True,
                )

        return dto

    async def withdraw(
        self,
        payload: InvestmentWithdrawIn,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> Optional[InvestmentDTO]:
        """
        Withdraw funds from an investment to a bank account.

        Behavior:
        - kind="full": withdraw full balance.
        - kind="partial": withdraw given amount.
        - Credit destination bank (payload.destination_bank_id or investment bank).
        - Create auto "Retiro" transaction on destination bank.
        - Delete investment if resulting balance becomes zero.

        Args:
            payload: InvestmentWithdrawIn parameters.
            db: Active async database session.
            channel_id: Optional realtime channel for "investment:updated/deleted".

        Returns:
            Updated InvestmentDTO if investment remains.
            None if investment is removed after full withdrawal.

        Raises:
            HTTPException:
                400 for invalid amount or missing destination.
                404 if investment not found.
                500 on failure.
        """
        inv_id = payload.investment_id

        async def _run() -> tuple[Optional[InvestmentDTO], bool]:
            inv_row = await self.investment_repository.get_by_id(inv_id, db)
            if not inv_row:
                raise Rule.INVESTMENT_NOT_FOUND.error(
                    status_code=404,
                    detail="Investment not found.",
                )

            current_balance = float(inv_row.balance or 0.0)
            if current_balance <= 0:
                raise Rule.INVESTMENT_EMPTY.error(
                    status_code=400,
                    detail="Investment has zero balance.",
                )

            amount = (
                current_balance
                if payload.kind == "full"
                else float(payload.amount)  # type: ignore[arg-type]
            )
            if amount <= 0:
                raise Rule.AMOUNT_POSITIVE.error(
                    status_code=400,
                    detail="amount must be > 0",
                )
            if amount > current_balance:
                raise Rule.INVESTMENT_LIMIT.error(
                    status_code=400,
                    detail="amount exceeds current balance",
                )

            dest_bank_id = payload.destination_bank_id or inv_row.bank_id
            if not dest_bank_id:
                raise Rule.DESTINATION_REQUIRED.error(
                    status_code=400,
                    detail="destination_bank_id required",
                )

            inv_after = await self.investment_repository.decrease_balance(
                inv_id,
                amount,
                db,
            )
            if not inv_after:
                raise Rule.INVESTMENT_RELOAD.error(
                    status_code=404,
                    detail="Investment not found after update.",
                )

            await self.bank_repository.increase_balance(
                dest_bank_id,
                amount,
                db,
            )

            t = await self.transaction_type_repository.get_by_name(
                "Retiro",
                session=db,
            )
            type_id = t.id if t else None

            tx = TransactionCreate(
                bank_id=dest_bank_id,
                amount=amount,
                type_id=type_id,
                description=payload.description
                or f"Retiro de inversión {inv_row.name}",
                is_auto=True,
                created_at=datetime.now(),
            )
            await self.transaction_service.insert_transaction(tx, db)

            if float(inv_after.balance or 0.0) == 0.0:
                await self.investment_repository.delete_investment(
                    inv_id,
                    db,
                )
                return None, True

            return (
                InvestmentDTO(
                    id=inv_after.id,
                    name=inv_after.name,
                    balance=inv_after.balance,
                    maturity_date=inv_after.maturity_date,
                ),
                False,
            )

        if not db.in_transaction():
            await db.begin()
        try:
            dto, deleted = await _run()
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error(
                "[InvestmentService] withdraw failed inv_id=%s: %s",
                inv_id,
                e,
                exc_info=True,
            )
            raise Rule.WITHDRAW_FROM_INVESTMENT.error(
                status_code=500,
                detail="Failed to withdraw from investment",
            )

        if channel_id:
            try:
                if deleted:
                    await publish_realtime_event(
                        channel_id=channel_id,
                        resource="investment",
                        action="deleted",
                        payload={"id": inv_id},
                    )
                else:
                    await publish_realtime_event(
                        channel_id=channel_id,
                        resource="investment",
                        action="updated",
                        payload={"id": dto.id},  # type: ignore[arg-type]
                    )
            except Exception as e:
                logger.error(
                    "[InvestmentService] RT publish failed (withdraw): %s",
                    e,
                    exc_info=True,
                )

        return dto

    async def delete(
        self,
        investment_id: int,
        db: AsyncSession,
        channel_id: Optional[str] = None,
    ) -> bool:
        """
        Delete an investment by ID.

        Note:
        This method does not adjust bank balances; ensure consistency externally.

        Args:
            investment_id: Investment identifier.
            db: Active async database session.
            channel_id: Optional realtime channel for "investment:deleted".

        Returns:
            True if deleted.

        Raises:
            HTTPException:
                404 if investment not found.
                500 on failure.
        """
        logger.warning(
            "[InvestmentService] Delete investment ID=%s",
            investment_id,
        )

        async def _run() -> bool:
            ok = await self.investment_repository.delete_investment(
                investment_id,
                db,
            )
            if not ok:
                raise Rule.INVESTMENT_NOT_FOUND.error(
                    status_code=404,
                    detail="Investment not found.",
                )
            return True

        if not db.in_transaction():
            await db.begin()
        try:
            ok = await _run()
            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error(
                "[InvestmentService] Delete failed ID=%s: %s",
                investment_id,
                e,
                exc_info=True,
            )
            raise Rule.DELETE_INVESTMENT.error(
                status_code=500,
                detail="Failed to delete investment",
            )

        if channel_id:
            try:
                await publish_realtime_event(
                    channel_id=channel_id,
                    resource="investment",
                    action="deleted",
                    payload={"id": investment_id},
                )
            except Exception as e:
                logger.error(
                    "[InvestmentService] RT publish failed (delete): %s",
                    e,
                    exc_info=True,
                )

        return True
