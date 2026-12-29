from logging.config import fileConfig
import sys
from os.path import abspath, dirname

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# Add the parent directory to the path so we can import app
sys.path.insert(0, dirname(dirname(abspath(__file__))))

# Import your Base and all models
from app.db.database import Base
from app.db.models.user import User
from app.db.models.attendance import Attendance
from app.db.models.leave import Leave
from app.db.models.task import Task
from app.db.models.task_comment import TaskComment
from app.db.models.department import Department
from app.db.models.shift import Shift
from app.db.models.office_timing import OfficeTiming
from app.db.models.notification import (
    LeaveNotification,
    TaskNotification,
    ExpenseNotification,
)
from app.db.models.hiring import Vacancy, Candidate
from app.db.models.chat import ChatSession, ChatMember, ChatMessage
from app.db.models.company import Company
from app.db.models.company_branch import CompanyBranch
from app.db.models.super_admin import SuperAdmin
from app.db.models.leave_calendar import CompanyHoliday
from app.db.models.meeting import Meeting
from app.db.models.call import Call, CallParticipant
from app.db.models.project import Project
from app.db.models.wfh_request import WFHRequest
from app.db.models.expense import Expense
from app.db.models.expense_document import ExpenseDocument
from app.db.models.vendor import Vendor
from app.db.models.task_attachment import TaskAttachment
from app.db.models.call_reliability import (
    LiveKitWebhookEvent,
    CallCleanupJob,
)
from app.db.models.employee_email_history import EmployeeEmailHistory

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
