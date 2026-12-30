"""Keeps the database small. Transactions are kept, since they're the money record."""
from datetime import timedelta
from sqlalchemy.orm import Session
from sqlalchemy import delete, func, select, text
from app.models.pending_deposit import DepositStatus, PendingDeposit
from app.models.pending_withdrawal import PendingWithdrawal, WithdrawalStatus
from app.models.purchase_order import OrderStatus, PurchaseOrder
from app.models.shop_purchase import PurchaseStatus, ShopPurchase


def delete_old_records(session: Session, days: int = 7) -> int:
    """Deletes finished withdrawals, deposits, shop purchases and orders. Returns how many rows went."""
    cutoff = func.now() - timedelta(days=days)
    deleted = 0
    for statement in (
        delete(PendingWithdrawal).where(
            PendingWithdrawal.status != WithdrawalStatus.pending, PendingWithdrawal.created_at < cutoff
        ),
        delete(PendingDeposit).where(
            PendingDeposit.status != DepositStatus.pending, PendingDeposit.created_at < cutoff
        ),
        delete(ShopPurchase).where(
            ShopPurchase.status != PurchaseStatus.pending, ShopPurchase.created_at < cutoff
        ),
        delete(PurchaseOrder).where(
            PurchaseOrder.status.in_([OrderStatus.collected, OrderStatus.cancelled]),
            PurchaseOrder.closed_at < cutoff,
            ~select(PendingWithdrawal.id).where(PendingWithdrawal.order_id == PurchaseOrder.id).exists(),
        ),
    ):
        deleted += session.execute(statement, execution_options={"synchronize_session": False}).rowcount
    session.commit()
    return deleted


def database_size_mb(session: Session) -> float:
    return session.scalar(text("SELECT pg_database_size(current_database())")) / 1024 ** 2
