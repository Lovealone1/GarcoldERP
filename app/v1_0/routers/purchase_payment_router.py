from typing import Dict, List
from fastapi import APIRouter, HTTPException, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession
from dependency_injector.wiring import inject, Provide

from app.core.error_rules import Rule
from app.core.security.deps import AuthContext, get_auth_context
from app.core.security.realtime_auth import build_channel_id_from_auth
from app.storage.database.db_connector import get_db
from app.app_containers import ApplicationContainer
from app.core.logger import logger

from app.v1_0.schemas import PurchasePaymentCreate
from app.v1_0.entities import PurchasePaymentDTO, PurchasePaymentViewDTO
from app.v1_0.services import PurchasePaymentService

router = APIRouter(prefix="/purchase-payments", tags=["PurchasePayments"])

@router.post(
    "/create",
    response_model=PurchasePaymentDTO,
    status_code=status.HTTP_201_CREATED,
    summary="Register a payment for a credit purchase",
)
@inject
async def create_purchase_payment(
    payload: PurchasePaymentCreate,
    db: AsyncSession = Depends(get_db),
    auth_ctx: AuthContext = Depends(get_auth_context),
    service: PurchasePaymentService = Depends(
        Provide[ApplicationContainer.api_container.purchase_payment_service]
    ),
) -> PurchasePaymentDTO:
    logger.info(
        "[PurchasePaymentRouter] create payload=%s",
        payload.model_dump(),
    )
    channel_id = build_channel_id_from_auth(auth_ctx)

    try:
        return await service.create_purchase_payment(
            payload=payload,
            db=db,
            channel_id=channel_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[PurchasePaymentRouter] create error: %s",
            e,
            exc_info=True,
        )
        raise Rule.CREATE_PURCHASE_PAYMENT.error(
            status_code=500,
            detail="Failed to create purchase payment",
        )


@router.delete(
    "/{payment_id}",
    response_model=Dict[str, str],
    summary="Delete a purchase payment and restore balances",
)
@inject
async def delete_purchase_payment(
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    auth_ctx: AuthContext = Depends(get_auth_context),
    service: PurchasePaymentService = Depends(
        Provide[ApplicationContainer.api_container.purchase_payment_service]
    ),
) -> Dict[str, str]:
    logger.warning(
        "[PurchasePaymentRouter] delete id=%s",
        payment_id,
    )
    channel_id = build_channel_id_from_auth(auth_ctx)

    try:
        ok = await service.delete_purchase_payment(
            payment_id=payment_id,
            db=db,
            channel_id=channel_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[PurchasePaymentRouter] delete error: %s",
            e,
            exc_info=True,
        )
        raise Rule.DELETE_PURCHASE_PAYMENT.error(
            status_code=500,
            detail="Failed to delete purchase payment",
        )

    if not ok:
        raise Rule.PURCHASE_PAYMENT_NOT_FOUND.error(
            status_code=404,
            detail="Purchase payment not found",
        )

    return {
        "message": f"Purchase payment with ID {payment_id} deleted successfully"
    }


@router.get(
    "/by-purchase/{purchase_id}",
    response_model=List[PurchasePaymentViewDTO],
    summary="List payments for a purchase",
)
@inject
async def list_purchase_payments(
    purchase_id: int,
    db: AsyncSession = Depends(get_db),
    service: PurchasePaymentService = Depends(
        Provide[ApplicationContainer.api_container.purchase_payment_service]
    ),
) -> List[PurchasePaymentViewDTO]:
    logger.debug(f"[PurchasePaymentRouter] list by purchase id={purchase_id}")
    try:
        return await service.list_purchase_payments(purchase_id, db)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[PurchasePaymentRouter] list error: {e}", exc_info=True)
        raise Rule.LIST_PURCHASE_PAYMENTS.error(status_code=500, detail="Failed to list purchase payments")
