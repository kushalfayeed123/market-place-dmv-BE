"""add whatsapp contract tables

Revision ID: 20261130_165259
Revises: 9457672225d3
Create Date: 2026-11-30 16:52:59.269493

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '20261130_165259'
down_revision: Union[str, Sequence[str], None] = '9457672225d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # whatsapp_identities
    op.create_table(
        'whatsapp_identities',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('wa_id', sa.String(length=20), nullable=False),
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('display_name_hint', sa.String(length=255), nullable=True),
        sa.Column('opted_out_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_inbound_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), onupdate=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('wa_id', name='uq_whatsapp_identities_wa_id'),
    )
    op.create_index('idx_wa_identities_user', 'whatsapp_identities', ['user_id'])

    # communication_logs
    op.create_table(
        'communication_logs',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('wa_id_hash', sa.String(length=64), nullable=False),
        sa.Column('session_id', sa.String(length=64), nullable=False),
        sa.Column('correlation_id', sa.String(length=64), nullable=True),
        sa.Column('provider_message_id', sa.String(length=128), nullable=True),
        sa.Column('direction', sa.String(length=20), nullable=False),
        sa.Column('message_type', sa.String(length=50), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False, server_default=sa.text("'ok'")),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('tool_name', sa.String(length=100), nullable=True),
        sa.Column('related_order_id', sa.Uuid(), sa.ForeignKey('orders.id', ondelete='SET NULL'), nullable=True),
        sa.Column('related_payment_id', sa.Uuid(), sa.ForeignKey('payment_transactions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_comm_log_user', 'communication_logs', ['user_id'])
    op.create_index('idx_comm_log_wa', 'communication_logs', ['wa_id_hash'])
    op.create_index('idx_comm_log_correlation', 'communication_logs', ['correlation_id'])
    op.create_index('idx_comm_log_order', 'communication_logs', ['related_order_id'])

    # external_referrals
    op.create_table(
        'external_referrals',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('short_code', sa.String(length=16), nullable=False),
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('wa_id_hash', sa.String(length=64), nullable=True),
        sa.Column('session_id', sa.String(length=64), nullable=True),
        sa.Column('correlation_id', sa.String(length=64), nullable=True),
        sa.Column('query_text', sa.String(length=255), nullable=False),
        sa.Column('store_name', sa.String(length=255), nullable=False),
        sa.Column('store_domain', sa.String(length=255), nullable=False),
        sa.Column('product_title', sa.Text(), nullable=True),
        sa.Column('target_url', sa.Text(), nullable=False),
        sa.Column('price_text', sa.String(length=100), nullable=True),
        sa.Column('search_provider', sa.String(length=50), nullable=False),
        sa.Column('result_rank', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('shown_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('first_clicked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('click_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('short_code', name='uq_external_referrals_short_code'),
    )
    op.create_index('idx_ext_ref_domain', 'external_referrals', ['store_domain'])
    op.create_index('idx_ext_ref_query', 'external_referrals', ['query_text'])
    op.create_index('idx_ext_ref_user', 'external_referrals', ['user_id'])

    # unmet_requests
    op.create_table(
        'unmet_requests',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('wa_id_hash', sa.String(length=64), nullable=True),
        sa.Column('session_id', sa.String(length=64), nullable=True),
        sa.Column('query_text', sa.String(length=255), nullable=False),
        sa.Column('external_results_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_unmet_requests_user', 'unmet_requests', ['user_id'])
    op.create_index('idx_unmet_requests_query', 'unmet_requests', ['query_text'])
