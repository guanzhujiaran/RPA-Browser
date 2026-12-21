"""工作流调试模式到期时间（log_debug 开启 N 天后自动关闭）

Revision ID: 20261221_wf_log_debug_ttl
Revises: 20261201_content_ban
Create Date: 2026-12-21

背景：生产工作流 123441504 的 log_debug=1 长期忘关，actionlogrecord 达 1.0GB /
3.68 万行（variables 快照平均 13.8KB/行），每天约 150MB。单条 payload 硬上限
只控制「单条多大」，管不住「一直开着」，因此补一层生命周期截止时间。

- 新增 ``userworkflow.log_debug_until`` DATETIME NULL；
- 存量已开启调试模式的工作流回填为 NOW() + 3 DAY（与默认配置一致）；
- 写入语义由 CRUD 层保证「非 True → True 才写、True → True 不续期、关闭清空」；
- downgrade 直接删列。
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "20261221_wf_log_debug_ttl"
down_revision: str | Sequence[str] | None = "20261201_content_ban"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "userworkflow",
        sa.Column(
            "log_debug_until",
            sa.DateTime(),
            nullable=True,
            comment="调试模式到期时间（到期后自动关闭 log_debug）",
        ),
    )
    op.execute(
        sa.text(
            "UPDATE userworkflow "
            "SET log_debug_until = DATE_ADD(NOW(), INTERVAL 3 DAY) "
            "WHERE log_debug = 1 AND log_debug_until IS NULL"
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("userworkflow", "log_debug_until")
