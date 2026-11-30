'''add meetups table'''

from alembic import op
import sqlalchemy as sa
import uuid
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '20231129_add_meetups'
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None

def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('meetups'):
        op.create_table(
            'meetups',
            sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
            sa.Column('group_id', postgresql.UUID(as_uuid=True), nullable=False, index=True),
            sa.Column('creator_id', postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column('name', sa.String(length=255), nullable=False),
            sa.Column('address', sa.String(length=512), nullable=True),
            sa.Column('latitude', sa.Float, nullable=False),
            sa.Column('longitude', sa.Float, nullable=False),
            sa.Column('confirmed', sa.Boolean, nullable=False, server_default=sa.text('false')),
            sa.Column('created_at', sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime, nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()),
            sa.ForeignKeyConstraint(['group_id'], ['groups.id']),
            sa.ForeignKeyConstraint(['creator_id'], ['profiles.id']),
        )
    else:
        existing_indexes = {idx['name'] for idx in inspector.get_indexes('meetups')}
        if 'ix_meetups_group_id' not in existing_indexes:
            op.create_index('ix_meetups_group_id', 'meetups', ['group_id'])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table('meetups'):
        op.drop_table('meetups')
