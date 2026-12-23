"""投递和核对共用的进程内数据，不绑定数据库或平台实现。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ling.contracts.v1 import DeliveryReceipt, OperationState
from ling.ports.channel import ReceiptQuery


@dataclass(frozen=True)
class DeliveryOutcome[ReceiptT]:
    """一次投递的本地结果，由投递服务指定回执记录的类型。"""

    operation_id: str
    state: OperationState
    receipt: ReceiptT | None
    detail: str
    # 已送达或仍待核对的段会跳过重发。
    skipped: bool = False
    # 只用于匹配受控原因表。detail 可能包含上游细节，不直接投给收件人。
    reason_code: str | None = None

    @property
    def delivered(self) -> bool:
        """所有消费者共用的送达判据，缺少回执时不能仅凭操作状态认定送达。"""
        return self.receipt is not None and self.state is OperationState.succeeded


@dataclass(frozen=True)
class ReceiptClaim:
    """核对认领的只读快照。提交认领后可跨事务传递，无需持有会话。"""

    request: ReceiptQuery = field(repr=False)
    revision: datetime
    previous_id: str | None
    saved: DeliveryReceipt | None = field(repr=False)
    claim_until: datetime | None
