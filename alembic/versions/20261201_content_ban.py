"""动作 / 工作流新增管理端下架封禁字段

Revision ID: 20261201_content_ban
Revises: 20261125_fp_real_version
Create Date: 2026-12-01

背景：管理后台需要查看全部用户的动作（CompositeActionModel）与工作流
（UserWorkflow），并对不合规内容直接下架封禁 + 站内通知作者。
封禁与作者自行「停用」（is_enabled）语义分离：封禁只能由管理端解除，
用户侧的启停 / 编辑 / 公开 / Fork / 运行入口一律拒绝被封禁资源。

本次新增（两张资源表同构）：

- ``is_banned``：是否已被管理端下架封禁（索引：管理端按封禁状态筛选）；
- ``ban_reason``：封禁原因（下架通知与用户侧展示）；
- ``banned_at``：封禁时间；
- ``banned_by``：执行封禁的管理员 mid（字符串，兼容雪花 mid）。
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "20261201_content_ban"
down_revision: str | Sequence[str] | None = "20261125_fp_real_version"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: 受影响的资源表（动作 / 工作流）
_RESOURCE_TABLES: tuple[str, ...] = ("compositeactionmodel", "userworkflow")


def upgrade() -> None:
    """Upgrade schema."""
    for table in _RESOURCE_TABLES:
        op.add_column(
            table,
            sa.Column(
                "is_banned",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="是否已被管理端下架封禁",
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "ban_reason",
                sa.String(length=500),
                nullable=False,
                server_default="",
                comment="封禁原因",
            ),
        )
        op.add_column(
            table,
            sa.Column("banned_at", sa.DateTime(), nullable=True, comment="封禁时间"),
        )
        op.add_column(
            table,
            sa.Column(
                "banned_by",
                sa.String(length=255),
                nullable=True,
                comment="执行封禁的管理员 mid",
            ),
        )
        op.create_index(f"ix_{table}_is_banned", table, ["is_banned"])


def downgrade() -> None:
    """Downgrade schema."""
    for table in _RESOURCE_TABLES:
        op.drop_index(f"ix_{table}_is_banned", table_name=table)
        op.drop_column(table, "banned_by")
        op.drop_column(table, "banned_at")
        op.drop_column(table, "ban_reason")
        op.drop_column(table, "is_banned")
