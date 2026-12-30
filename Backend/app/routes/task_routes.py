import json
import csv

from datetime import datetime, date, timedelta
from app.utils.timezone import today_ist, ist_start_of_day, to_ist_iso
from io import BytesIO, StringIO
from typing import Optional, Literal
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, aliased, joinedload

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    SimpleDocTemplate,
    Table,
    TableStyle,
    Paragraph,
    Spacer,
)

from app.db.database import get_db
from app.crud.task_crud import (
    create_task,
    create_task_notification,
    delete_task,
    get_task_history,
    list_task_notifications,
    list_tasks,
    mark_task_notification_as_read,
    pass_task,
    update_task,
    update_task_status,
)
from app.dependencies import get_current_user, get_tenant_scope
from app.utils.timezone import now_ist

from app.schemas.task_schema import (
    TaskBulkCreate,
    BulkTaskUpdate,
    TaskCreate,
    TaskHistoryOut,
    TaskNotificationOut,
    TaskOut,
    TaskOutWithoutProject,
    TaskPassRequest,
    TaskUpdate,
)
from app.enums import RoleEnum, TaskStatus
from app.db.models.task import Task, TaskHistory
from app.db.models.user import User
from app.db.models.project import Project
from app.db.models.project_member import ProjectMember
from app.utils.department_utils import department_tokens_lower
from app.utils.team_lead_scope import (
    employee_can_assign_task_to,
    get_project_employee_member_ids,
    get_team_lead_project_peer_employee_ids,
    is_active_project_member,
    team_lead_can_assign_task_to,
    team_lead_can_view_task,
)

ROLE_HIERARCHY = [
    RoleEnum.ADMIN,
    RoleEnum.HR,
    RoleEnum.MANAGER,
    RoleEnum.TEAM_LEAD,
    RoleEnum.EMPLOYEE,
]

router = APIRouter(prefix="/tasks", tags=["Tasks"])

# -------------------------------------------------------------------
# Tenant scoping helpers
# -------------------------------------------------------------------
def _user_scope_filters(scope: dict, user_alias=User) -> list:
    clauses = [user_alias.company_id == scope["company_id"]]
    branch_id = scope.get("branch_id")
    if branch_id is not None:
        clauses.append(user_alias.branch_id == branch_id)
    return clauses


def _get_user_in_scope(db: Session, user_id: int, scope: dict) -> User | None:
    return (
        db.query(User)
        .filter(User.user_id == user_id, User.is_active.is_(True), *_user_scope_filters(scope))
        .first()
    )


def _get_assignee_in_scope(
    db: Session,
    user_id: int,
    scope: dict,
    current_user: User | None = None,
) -> User | None:
    """
    Resolve an assignee in tenant scope. Admins may assign to themselves even when
    users.company_id does not match the selected company (assignment-based access).
    """
    assignee = _get_user_in_scope(db, user_id, scope)
    if assignee is not None:
        return assignee
    if (
        current_user is not None
        and current_user.role == RoleEnum.ADMIN
        and int(user_id) == int(current_user.user_id)
    ):
        return (
            db.query(User)
            .filter(User.user_id == int(user_id), User.is_active.is_(True))
            .first()
        )
    return None


def _load_assignees_in_scope(
    db: Session,
    assignee_ids: list[int],
    scope: dict,
    current_user: User,
) -> list[User]:
    """Load assignees for bulk create; includes admin self when selected."""
    if not assignee_ids:
        return []
    assignees = (
        db.query(User)
        .filter(User.user_id.in_(assignee_ids), *_user_scope_filters(scope))
        .all()
    )
    found_ids = {u.user_id for u in assignees}
    if (
        current_user.role == RoleEnum.ADMIN
        and int(current_user.user_id) in assignee_ids
        and int(current_user.user_id) not in found_ids
    ):
        admin_row = (
            db.query(User)
            .filter(User.user_id == int(current_user.user_id), User.is_active.is_(True))
            .first()
        )
        if admin_row:
            assignees.append(admin_row)
    return assignees


def _assert_current_in_scope(db: Session, current_user: User, scope: dict) -> None:
    """Admins are scoped via assignments in get_tenant_scope, not users.company_id."""
    if current_user.role == RoleEnum.ADMIN:
        return
    if _get_user_in_scope(db, int(current_user.user_id), scope) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Current user is outside selected tenant scope",
        )


def _task_in_scope_query(db: Session, scope: dict):
    q = db.query(Task).filter(Task.company_id == int(scope["company_id"]))
    branch_id = scope.get("branch_id")
    if branch_id is not None:
        creator = aliased(User)
        assignee = aliased(User)
        q = (
            q.outerjoin(creator, Task.assigned_by == creator.user_id)
            .outerjoin(assignee, Task.assigned_to == assignee.user_id)
            .filter(creator.branch_id == int(branch_id), assignee.branch_id == int(branch_id))
        )
    return q


def _ensure_project_member(db: Session, project_id: int | None, user_id: int | None, added_by: int | None) -> None:
    """
    Ensure a user is an active member of a project when a task is linked to that project.
    - If member exists but inactive: reactivate.
    - If member doesn't exist: create with role 'member'.
    """
    if not project_id or not user_id:
        return

    member = (
        db.query(ProjectMember)
        .filter(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id)
        .first()
    )

    if member:
        if not member.is_active:
            member.is_active = True
            member.removed_at = None
    else:
        member = ProjectMember(
            project_id=project_id,
            user_id=user_id,
            role="member",
            added_by=added_by,
        )
        db.add(member)

    db.commit()


def _team_lead_participated_in_task(db: Session, task_id: int, user_id: int) -> bool:
    return (
        db.query(TaskHistory)
        .filter(TaskHistory.task_id == task_id, TaskHistory.user_id == user_id)
        .first()
        is not None
    )


def _team_lead_can_access_task(
    db: Session,
    team_lead: User,
    task: Task,
    scope: dict,
) -> bool:
    if team_lead_can_view_task(
        db,
        team_lead,
        task,
        company_id=int(scope["company_id"]),
        branch_id=scope.get("branch_id"),
    ):
        return True
    return _team_lead_participated_in_task(db, task.task_id, team_lead.user_id)


def _assert_team_lead_can_access_task(
    db: Session,
    team_lead: User,
    task: Task,
    scope: dict,
) -> None:
    if not _team_lead_can_access_task(db, team_lead, task, scope):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only access tasks for employees in your project team",
        )


def _assert_team_lead_assignee_allowed(
    db: Session,
    team_lead: User,
    assignee: User,
    scope: dict,
    *,
    project_id: int | None = None,
) -> None:
    if not team_lead_can_assign_task_to(
        db,
        team_lead,
        assignee,
        company_id=int(scope["company_id"]),
        branch_id=scope.get("branch_id"),
        project_id=project_id,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="TeamLeads can assign tasks only to employees in their project team",
        )


def _assert_assignee_allowed(
    db: Session,
    user: User,
    assignee: User,
    scope: dict,
    *,
    project_id: int | None = None,
) -> None:
    """Validate assigner may assign or reassign a task to assignee (self always allowed)."""
    if assignee.user_id == user.user_id:
        return

    if user.role == RoleEnum.EMPLOYEE:
        if not employee_can_assign_task_to(db, user, assignee, project_id=project_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Employees can assign tasks only to other employees in the same project",
            )
        return

    try:
        assigner_index = ROLE_HIERARCHY.index(user.role)
        assignee_index = ROLE_HIERARCHY.index(assignee.role)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role configuration")

    if assignee_index <= assigner_index:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot assign task to same or higher role")

    if user.role == RoleEnum.MANAGER and user.department:
        manager_tokens = set(department_tokens_lower(user.department))
        assignee_tokens = set(department_tokens_lower(assignee.department))
        if not manager_tokens.intersection(assignee_tokens):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Managers can assign tasks only to users in their departments",
            )

    if user.role == RoleEnum.TEAM_LEAD:
        if project_id and not is_active_project_member(db, int(project_id), user.user_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You must be a member of the project to create project tasks",
            )
        _assert_team_lead_assignee_allowed(db, user, assignee, scope, project_id=project_id)


def _standalone_tasks_for_team_lead(
    db: Session,
    team_lead: User,
    scope: dict,
) -> list[Task]:
    own_tasks = list_tasks(
        db,
        team_lead.user_id,
        project_only=False,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    peer_ids = get_team_lead_project_peer_employee_ids(
        db,
        team_lead,
        company_id=int(scope["company_id"]),
        branch_id=scope.get("branch_id"),
    )
    if not peer_ids:
        return own_tasks

    peer_tasks = (
        db.query(Task)
        .filter(
            Task.project_id.is_(None),
            Task.company_id == int(scope["company_id"]),
            or_(
                Task.assigned_to.in_(peer_ids),
                Task.assigned_by.in_(peer_ids),
            ),
        )
        .all()
    )

    by_id = {t.task_id: t for t in own_tasks}
    for task in peer_tasks:
        by_id.setdefault(task.task_id, task)
    return list(by_id.values())


def _project_tasks_for_team_lead(
    db: Session,
    team_lead: User,
    project_id: int,
    scope: dict,
) -> list[Task]:
    own_tasks = list_tasks(
        db,
        team_lead.user_id,
        project_only=True,
        project_id=project_id,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    member_ids = get_project_employee_member_ids(
        db,
        project_id,
        company_id=int(scope["company_id"]),
        branch_id=scope.get("branch_id"),
    )
    if not member_ids:
        return own_tasks

    peer_tasks = (
        db.query(Task)
        .filter(
            Task.project_id == project_id,
            Task.company_id == int(scope["company_id"]),
            or_(
                Task.assigned_to.in_(member_ids),
                Task.assigned_by.in_(member_ids),
            ),
        )
        .all()
    )

    by_id = {t.task_id: t for t in own_tasks}
    for task in peer_tasks:
        by_id.setdefault(task.task_id, task)
    return list(by_id.values())


def _validate_project_exists(db: Session, project_id: int | None, scope: dict | None = None) -> None:
    if not project_id:
        return
    q = db.query(Project).filter(Project.project_id == project_id)
    if scope is not None:
        q = q.filter(Project.company_id == int(scope["company_id"]))
        branch_id = scope.get("branch_id")
        if branch_id is not None:
            q = q.filter(Project.branch_id == int(branch_id))
    project = q.first()
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project not found for project_id={project_id}",
        )
def _serialize_task_notification(notification: TaskNotificationOut | Task):
    raw_details = getattr(notification, "pass_details", None)
    parsed_details = None
    if raw_details:
        try:
            parsed_details = json.loads(raw_details)
        except (json.JSONDecodeError, TypeError):
            parsed_details = {"raw": raw_details}

    return TaskNotificationOut(
        notification_id=notification.notification_id,
        user_id=notification.user_id,
        task_id=notification.task_id,
        notification_type=notification.notification_type,
        title=notification.title,
        message=notification.message,
        pass_details=parsed_details,
        is_read=notification.is_read,
        created_at=notification.created_at,
    )


def _get_admin_export_tasks(
    db: Session,
    scope: dict,
    *,
    status_filter: str | None = None,
    priority: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    assigned_to: int | None = None,
    assigned_by: int | None = None,
    assignee_role: RoleEnum | None = None,
    project_id: int | None = None,
    search: str | None = None,
):
    TaskAssigner = aliased(User)
    TaskAssignee = aliased(User)

    q = db.query(Task).filter(
        Task.company_id == int(scope["company_id"])
    )

    q = (
        q.outerjoin(TaskAssigner, Task.assigned_by == TaskAssigner.user_id)
        .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
    )

    branch_id = scope.get("branch_id")

    if branch_id is not None:
        q = q.filter(
            TaskAssigner.branch_id == int(branch_id),
            TaskAssignee.branch_id == int(branch_id),
        )

    q = q.options(
        joinedload(Task.assigned_by_user),
        joinedload(Task.assigned_to_user),
        joinedload(Task.project),
    )

    if status_filter:
        if status_filter == "Overdue":
            today_start_ist = ist_start_of_day(today_ist())
            q = q.filter(
                or_(
                    Task.status == "Overdue",
                    and_(
                        Task.status.notin_(["Completed", "Cancelled"]),
                        Task.due_date.isnot(None),
                        Task.due_date < today_start_ist,
                    ),
                )
            )
        else:
            q = q.filter(Task.status == status_filter)

    if priority:
        q = q.filter(Task.priority == priority)

    # Date range filter based on Task Start Date
    if start_date:
        q = q.filter(
            Task.start_date >= datetime.combine(
                start_date, datetime.min.time()
            )
        )

    if end_date:
        q = q.filter(
            Task.start_date < datetime.combine(
                end_date + timedelta(days=1),
                datetime.min.time()
            )
        )

    if assigned_to is not None:
        q = q.filter(Task.assigned_to == assigned_to)

    if assigned_by is not None:
        q = q.filter(Task.assigned_by == assigned_by)

    if assignee_role is not None:
        q = q.filter(TaskAssignee.role == assignee_role)

    if project_id is not None:
        q = q.filter(Task.project_id == project_id)

    if search:
        search_value = f"%{search.strip()}%"
        q = q.filter(
            or_(
                Task.title.ilike(search_value),
                Task.description.ilike(search_value),
                TaskAssigner.name.ilike(search_value),
                TaskAssignee.name.ilike(search_value),
            )
        )

    return q.order_by(Task.created_at.desc()).all()

@router.post("/", response_model=TaskOut)
def assign_task(
    task: TaskCreate,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    _assert_current_in_scope(db, user, scope)
    # Fetch assignee user
    assignee = _get_assignee_in_scope(db, int(task.assigned_to), scope, user)
    if not assignee:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignee not found")

    _assert_assignee_allowed(db, user, assignee, scope, project_id=task.project_id)

    _validate_project_exists(db, task.project_id, scope)

    try:
        t = create_task(
            db,
            task.title,
            task.description or "",
            user.user_id,
            task.assigned_to,
            start_date=datetime.combine(task.start_date, datetime.min.time()) if task.start_date else None,
            due_date=datetime.combine(task.due_date, datetime.min.time()) if task.due_date else None,
            priority=task.priority or "Medium",
            project_id=task.project_id,
            company_id=scope["company_id"],
            branch_id=scope.get("branch_id"),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    # Ensure assignee is added as a project member when task is linked to a project
    _ensure_project_member(db, t.project_id, t.assigned_to, user.user_id)
    return TaskOut(
        task_id=t.task_id,
        company_id=int(t.company_id),
        title=t.title,
        description=t.description,
        status=t.status,
        start_date=t.start_date.date() if t.start_date else None,
        due_date=t.due_date.date() if t.due_date else None,
        priority=t.priority,
        assigned_to=t.assigned_to,
        assigned_by=t.assigned_by,
        project_id=t.project_id,
        created_at=t.created_at,
        last_passed_by=t.last_passed_by,
        last_passed_to=t.last_passed_to,
        last_pass_note=t.last_pass_note,
        last_passed_at=t.last_passed_at,
        assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
        assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
        assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
        assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
    )


@router.post("/bulk", response_model=list[TaskOut])
def assign_tasks_bulk(
    payload: TaskBulkCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    """
    Assign the same task to multiple users.

    This reuses the existing single-task `create_task` logic for each assignee.
    Role hierarchy and department rules are applied per assignee, just like
    in the single `assign_task` endpoint.
    """
    # Remove duplicates and ensure at least one ID (schema already enforces this)
    assignee_ids = list({uid for uid in payload.assigned_to_ids if uid is not None})

    # Pre-load all assignees and validate existence
    _assert_current_in_scope(db, user, scope)
    assignees = _load_assignees_in_scope(db, assignee_ids, scope, user)
    found_ids = {u.user_id for u in assignees}
    missing = [uid for uid in assignee_ids if uid not in found_ids]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Assignee(s) not found for user_id(s): {missing}",
        )

    validated_assignees: list[User] = []
    for assignee in assignees:
        _assert_assignee_allowed(db, user, assignee, scope, project_id=payload.project_id)
        validated_assignees.append(assignee)

    _validate_project_exists(db, payload.project_id, scope)

    # All validations passed; create tasks
    created_tasks: list[Task] = []
    for assignee in validated_assignees:
        try:
            t = create_task(
                db,
                payload.title,
                payload.description or "",
                user.user_id,
                assignee.user_id,
                start_date=datetime.combine(payload.start_date, datetime.min.time()) if payload.start_date else None,
                due_date=datetime.combine(payload.due_date, datetime.min.time()) if payload.due_date else None,
                priority=payload.priority or "Medium",
                project_id=payload.project_id,
                company_id=scope["company_id"],
                branch_id=scope.get("branch_id"),
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        # Ensure each assignee is added as a project member when task is linked to a project
        _ensure_project_member(db, t.project_id, t.assigned_to, user.user_id)
        created_tasks.append(t)

    # Return list of TaskOut
    return [
        TaskOut(
            task_id=t.task_id,
            company_id=int(t.company_id),
            title=t.title,
            description=t.description,
            status=t.status,
            start_date=t.start_date.date() if t.start_date else None,
            due_date=t.due_date.date() if t.due_date else None,
            priority=t.priority,
            assigned_to=t.assigned_to,
            assigned_by=t.assigned_by,
            project_id=t.project_id,
            created_at=t.created_at,
            last_passed_by=t.last_passed_by,
            last_passed_to=t.last_passed_to,
            last_pass_note=t.last_pass_note,
            last_passed_at=t.last_passed_at,
            assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
            assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
            assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
            assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
        )
        for t in created_tasks
    ]

@router.get("/", response_model=list[TaskOutWithoutProject])
def my_tasks(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    """
    List standalone tasks for the current user (non-project tasks only).
    Project-linked tasks are exposed via a separate endpoint to avoid duplication in the UI.
    """
    """
    List standalone (non-project) tasks visible to the current user.
    Visibility rules:
    - ADMIN: all non-project tasks except tasks involving other Admins only.
    - HR: all non-project tasks except tasks created by Admins and assigned to other HRs.
    - MANAGER: all non-project tasks related to their department(s).
    - TEAM_LEAD: standalone tasks they participate in, plus tasks for employees who share
      any active project with the TeamLead.
    - EMPLOYEE: only tasks where they are creator/assignee/participant.
    """
    # Non-project tasks only
    TaskCreator = aliased(User)
    TaskAssignee = aliased(User)

    if user.role == RoleEnum.ADMIN:
        # Admins can see all non-project tasks except tasks where Admins are involved
        # and the current admin is not part of the task.
        q = (
            db.query(Task)
            .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
            .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
            .filter(Task.project_id.is_(None))
            .filter(Task.company_id == int(scope["company_id"]))
        )

        # Exclude tasks involving other admins only (creator or assignee is ADMIN)
        q = q.filter(
            ~(
                (
                    (TaskCreator.role == RoleEnum.ADMIN)
                    | (TaskAssignee.role == RoleEnum.ADMIN)
                )
                & (Task.assigned_by != user.user_id)
                & (Task.assigned_to != user.user_id)
            )
        )
        tasks = q.all()

    elif user.role == RoleEnum.HR:
        # HR can see all non-project tasks except those created by Admins and
        # assigned to other HRs (i.e. HRs other than themselves).
        q = (
            db.query(Task)
            .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
            .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
            .filter(Task.project_id.is_(None))
            .filter(Task.company_id == int(scope["company_id"]))
        )

        q = q.filter(
            ~(
                (TaskCreator.role == RoleEnum.ADMIN)
                & (TaskAssignee.role == RoleEnum.HR)
                & (Task.assigned_to != user.user_id)
            )
        )
        tasks = q.all()

    elif user.role == RoleEnum.MANAGER:
        # Managers: see non-project tasks related to their department(s).
        manager_tokens = set(department_tokens_lower(getattr(user, "department", None)))
        if not manager_tokens:
            tasks = []
        else:
            tasks = (
                db.query(Task)
                .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
                .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
                .filter(Task.project_id.is_(None))
                .filter(Task.company_id == int(scope["company_id"]))
                .all()
            )

            def in_manager_dept(u: User | None) -> bool:
                if not u or not getattr(u, "department", None):
                    return False
                tokens = set(department_tokens_lower(u.department))
                return bool(manager_tokens & tokens)

            tasks = [
                t
                for t in tasks
                if in_manager_dept(t.assigned_by_user) or in_manager_dept(t.assigned_to_user)
            ]

    elif user.role == RoleEnum.TEAM_LEAD:
        tasks = _standalone_tasks_for_team_lead(db, user, scope)

    else:
        tasks = list_tasks(
            db,
            user.user_id,
            project_only=False,
            company_id=scope["company_id"],
            branch_id=scope.get("branch_id"),
        )

    return [
        TaskOut(
            task_id=t.task_id,
            company_id=int(t.company_id),
            title=t.title,
            description=t.description,
            status=t.status,
            start_date=t.start_date.date() if t.start_date else None,
            due_date=t.due_date.date() if t.due_date else None,
            priority=t.priority,
            assigned_to=t.assigned_to,
            assigned_by=t.assigned_by,
            created_at=t.created_at,
            last_passed_by=t.last_passed_by,
            last_passed_to=t.last_passed_to,
            last_pass_note=t.last_pass_note,
            last_passed_at=t.last_passed_at,
            assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
            assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
            assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
            assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
        )
        for t in tasks
    ]


@router.get("/projects/{project_id}", response_model=list[TaskOut])
def project_tasks(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    """
    List project-linked tasks for a given project that are visible to the current user.

    Project access:
    - Admin/HR: can access any project.
    - Manager/TeamLead/Employee: must be active members of the project.

    Task visibility inside the project:
    - ADMIN: all tasks in the project except tasks involving only other Admins.
    - HR: all tasks in the project except tasks created by Admins and assigned to other HRs.
    - MANAGER: all tasks in the project related to their department(s).
    - TEAM_LEAD: tasks they participate in, plus tasks for employees in the same project.
    - EMPLOYEE: only tasks where they are creator/assignee/participant.
    """
    # Ensure project exists in tenant scope
    project = (
        db.query(Project)
        .filter(
            Project.project_id == project_id,
            Project.company_id == int(scope["company_id"]),
        )
        .first()
    )
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    # Ensure user has access to this project
    if user.role not in [RoleEnum.ADMIN, RoleEnum.HR]:
        is_member = (
            db.query(ProjectMember)
            .filter(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user.user_id,
                ProjectMember.is_active.is_(True),
            )
            .first()
        )
        if not is_member:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not a member of this project",
            )

    TaskCreator = aliased(User)
    TaskAssignee = aliased(User)

    if user.role == RoleEnum.ADMIN:
        # Admins: all tasks in the project except tasks where only other Admins are involved
        q = (
            db.query(Task)
            .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
            .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
            .filter(Task.project_id == project_id)
            .filter(Task.company_id == int(scope["company_id"]))
        )

        q = q.filter(
            ~(
                (
                    (TaskCreator.role == RoleEnum.ADMIN)
                    | (TaskAssignee.role == RoleEnum.ADMIN)
                )
                & (Task.assigned_by != user.user_id)
                & (Task.assigned_to != user.user_id)
            )
        )
        tasks = q.all()

    elif user.role == RoleEnum.HR:
        # HR: all tasks in the project except tasks created by Admins and
        # assigned to other HRs (not themselves).
        q = (
            db.query(Task)
            .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
            .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
            .filter(Task.project_id == project_id)
            .filter(Task.company_id == int(scope["company_id"]))
        )

        q = q.filter(
            ~(
                (TaskCreator.role == RoleEnum.ADMIN)
                & (TaskAssignee.role == RoleEnum.HR)
                & (Task.assigned_to != user.user_id)
            )
        )
        tasks = q.all()

    elif user.role == RoleEnum.MANAGER:
        # Managers: see project tasks related to their department(s)
        manager_tokens = set(department_tokens_lower(getattr(user, "department", None)))
        if not manager_tokens:
            tasks = []
        else:
            tasks = (
                db.query(Task)
                .outerjoin(TaskCreator, Task.assigned_by == TaskCreator.user_id)
                .outerjoin(TaskAssignee, Task.assigned_to == TaskAssignee.user_id)
                .filter(Task.project_id == project_id)
                .filter(Task.company_id == int(scope["company_id"]))
                .all()
            )

            def in_manager_dept(u: User | None) -> bool:
                if not u or not getattr(u, "department", None):
                    return False
                tokens = set(department_tokens_lower(u.department))
                return bool(manager_tokens & tokens)

            tasks = [
                t
                for t in tasks
                if in_manager_dept(t.assigned_by_user) or in_manager_dept(t.assigned_to_user)
            ]

    elif user.role == RoleEnum.TEAM_LEAD:
        tasks = _project_tasks_for_team_lead(db, user, project_id, scope)

    else:
        tasks = list_tasks(
            db,
            user.user_id,
            project_only=True,
            project_id=project_id,
            company_id=scope["company_id"],
            branch_id=scope.get("branch_id"),
        )

    return [
        TaskOut(
            task_id=t.task_id,
            company_id=int(t.company_id),
            title=t.title,
            description=t.description,
            status=t.status,
            start_date=t.start_date.date() if t.start_date else None,
            due_date=t.due_date.date() if t.due_date else None,
            priority=t.priority,
            assigned_to=t.assigned_to,
            assigned_by=t.assigned_by,
            project_id=t.project_id,
            created_at=t.created_at,
            last_passed_by=t.last_passed_by,
            last_passed_to=t.last_passed_to,
            last_pass_note=t.last_pass_note,
            last_passed_at=t.last_passed_at,
            assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
            assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
            assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
            assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
        )
        for t in tasks
    ]

def _ensure_can_pass(current_user: User, new_assignee: User) -> None:
    try:
        current_index = ROLE_HIERARCHY.index(current_user.role)
        target_index = ROLE_HIERARCHY.index(new_assignee.role)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role configuration")

    if target_index <= current_index:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot pass task to same or higher role")

    if current_user.role != RoleEnum.ADMIN:
        if current_user.department and new_assignee.department:
            curr_tokens = set(department_tokens_lower(current_user.department))
            new_tokens = set(department_tokens_lower(new_assignee.department))
            # If no intersection, not allowed
            if not curr_tokens.intersection(new_tokens):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot pass tasks outside your department")


@router.put("/{task_id}/status", response_model=TaskOut)
def update_status(
    task_id: int,
    status: TaskStatus,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    # Fetch current task
    existing_task = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
    if not existing_task:
        raise HTTPException(status_code=404, detail="Task not found")

    if user.role == RoleEnum.TEAM_LEAD:
        _assert_team_lead_can_access_task(db, user, existing_task, scope)

    # Permission checks: Admin, assignee, creator, or higher role than assignee
    if user.role != RoleEnum.ADMIN and user.user_id not in (existing_task.assigned_to, existing_task.assigned_by):
        assignee = db.query(User).filter(User.user_id == existing_task.assigned_to).first()
        if not assignee:
            raise HTTPException(status_code=404, detail="Assignee not found")
        try:
            current_index = ROLE_HIERARCHY.index(user.role)
            assignee_index = ROLE_HIERARCHY.index(assignee.role)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role configuration")

        if current_index >= assignee_index:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to update this task's status")

    task = update_task_status(
        db,
        task_id,
        status,
        user.user_id,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return TaskOut(
        task_id=task.task_id,
        company_id=int(task.company_id),
        title=task.title,
        description=task.description,
        status=task.status,
        start_date=task.start_date.date() if task.start_date else None,
        due_date=task.due_date.date() if task.due_date else None,
        priority=task.priority,
        assigned_to=task.assigned_to,
        assigned_by=task.assigned_by,
        project_id=task.project_id,
        created_at=task.created_at,
        last_passed_by=task.last_passed_by,
        last_passed_to=task.last_passed_to,
        last_pass_note=task.last_pass_note,
        last_passed_at=task.last_passed_at,
        assigned_to_name=task.assigned_to_user.name if task.assigned_to_user else None,
        assigned_by_name=task.assigned_by_user.name if task.assigned_by_user else None,
        assigned_by_role=task.assigned_by_user.role if task.assigned_by_user else None,
        assigned_to_role=task.assigned_to_user.role if task.assigned_to_user else None,
    )


@router.put("/bulk", response_model=list[TaskOut])
def update_tasks_bulk(
    payload: BulkTaskUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    """
    Bulk update multiple tasks. Assigned users are preserved; this endpoint no longer
    creates additional tasks or assignees.
    """
    updates = payload.updates.model_dump(exclude_unset=True)
    if not updates:
        # Nothing to update; return current tasks
        tasks = _task_in_scope_query(db, scope).filter(Task.task_id.in_(payload.task_ids)).all()
        return [
            TaskOut(
                task_id=t.task_id,
                company_id=int(t.company_id),
                title=t.title,
                description=t.description,
                status=t.status,
                start_date=t.start_date.date() if t.start_date else None,
                due_date=t.due_date.date() if t.due_date else None,
                priority=t.priority,
                assigned_to=t.assigned_to,
                assigned_by=t.assigned_by,
                project_id=t.project_id,
                created_at=t.created_at,
                last_passed_by=t.last_passed_by,
                last_passed_to=t.last_passed_to,
                last_pass_note=t.last_pass_note,
                last_passed_at=t.last_passed_at,
                assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
                assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
                assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
                assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
            )
            for t in tasks
        ]

    updated_tasks: list[Task] = []
    for task_id in payload.task_ids:
        existing: Task | None = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
        if not existing:
            raise HTTPException(status_code=404, detail=f"Task not found (task_id={task_id})")

        if user.role == RoleEnum.TEAM_LEAD:
            _assert_team_lead_can_access_task(db, user, existing, scope)

        # Reuse permission logic from `edit_task`
        if user.role != RoleEnum.ADMIN and existing.assigned_by != user.user_id:
            creator = db.query(User).filter(User.user_id == existing.assigned_by).first()
            if not creator:
                raise HTTPException(
                    status_code=403,
                    detail=f"Only the task creator or higher roles can edit this task (task_id={task_id})",
                )
            try:
                current_index = ROLE_HIERARCHY.index(user.role)
                creator_index = ROLE_HIERARCHY.index(creator.role)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid role configuration",
                )
            if current_index >= creator_index:
                raise HTTPException(
                    status_code=403,
                    detail=f"Only the task creator or higher roles can edit this task (task_id={task_id})",
                )

        updated = update_task(
            db,
            task_id=task_id,
            updates=updates,
            updated_by=user.user_id,
            company_id=scope["company_id"],
            branch_id=scope.get("branch_id"),
        )
        if not updated:
            raise HTTPException(status_code=404, detail=f"Task not found (task_id={task_id})")
        updated_tasks.append(updated)

    return [
        TaskOut(
            task_id=t.task_id,
            company_id=int(t.company_id),
            title=t.title,
            description=t.description,
            status=t.status,
            start_date=t.start_date.date() if t.start_date else None,
            due_date=t.due_date.date() if t.due_date else None,
            priority=t.priority,
            assigned_to=t.assigned_to,
            assigned_by=t.assigned_by,
            project_id=t.project_id,
            created_at=t.created_at,
            last_passed_by=t.last_passed_by,
            last_passed_to=t.last_passed_to,
            last_pass_note=t.last_pass_note,
            last_passed_at=t.last_passed_at,
            assigned_to_name=t.assigned_to_user.name if t.assigned_to_user else None,
            assigned_by_name=t.assigned_by_user.name if t.assigned_by_user else None,
            assigned_by_role=t.assigned_by_user.role if t.assigned_by_user else None,
            assigned_to_role=t.assigned_to_user.role if t.assigned_to_user else None,
        )
        for t in updated_tasks
    ]


@router.put("/{task_id}", response_model=TaskOut)
def edit_task(
    task_id: int,
    payload: TaskUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    existing: Task | None = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Task not found")

    if user.role == RoleEnum.TEAM_LEAD:
        _assert_team_lead_can_access_task(db, user, existing, scope)

    # Allow edit if Admin, creator, or user with higher role than creator
    if user.role != RoleEnum.ADMIN and existing.assigned_by != user.user_id:
        creator = db.query(User).filter(User.user_id == existing.assigned_by).first()
        if not creator:
            raise HTTPException(status_code=403, detail="Only the task creator or higher roles can edit this task")
        try:
            current_index = ROLE_HIERARCHY.index(user.role)
            creator_index = ROLE_HIERARCHY.index(creator.role)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role configuration")
        if current_index >= creator_index:
            raise HTTPException(status_code=403, detail="Only the task creator or higher roles can edit this task")

    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        return existing
    # If the update includes changing the assignee, enforce role hierarchy rules
    if "assigned_to" in updates:
        new_assignee_id = updates["assigned_to"]
        assignee = _get_assignee_in_scope(db, int(new_assignee_id), scope, user)
        if not assignee:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignee not found")

        effective_project_id = updates.get("project_id", existing.project_id)
        _assert_assignee_allowed(
            db, user, assignee, scope, project_id=effective_project_id
        )

    updated = update_task(
        db,
        task_id=task_id,
        updates=updates,
        updated_by=user.user_id,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    if not updated:
        raise HTTPException(status_code=400, detail="Task update failed")
    return TaskOut(
        task_id=updated.task_id,
        company_id=int(updated.company_id),
        title=updated.title,
        description=updated.description,
        status=updated.status,
        start_date=updated.start_date.date() if updated.start_date else None,
        due_date=updated.due_date.date() if updated.due_date else None,
        priority=updated.priority,
        assigned_to=updated.assigned_to,
        assigned_by=updated.assigned_by,
        project_id=updated.project_id,
        created_at=updated.created_at,
        last_passed_by=updated.last_passed_by,
        last_passed_to=updated.last_passed_to,
        last_pass_note=updated.last_pass_note,
        last_passed_at=updated.last_passed_at,
        assigned_to_name=updated.assigned_to_user.name if updated.assigned_to_user else None,
        assigned_by_name=updated.assigned_by_user.name if updated.assigned_by_user else None,
        assigned_by_role=updated.assigned_by_user.role if updated.assigned_by_user else None,
        assigned_to_role=updated.assigned_to_user.role if updated.assigned_to_user else None,
    )

@router.delete("/{task_id}")
def delete_my_task(
    task_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    existing = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Task not found")

    if user.role == RoleEnum.TEAM_LEAD:
        _assert_team_lead_can_access_task(db, user, existing, scope)

    # Allow delete if Admin, creator, or user with higher role than creator
    if user.role != RoleEnum.ADMIN and existing.assigned_by != user.user_id:
        creator = db.query(User).filter(User.user_id == existing.assigned_by).first()
        if not creator:
            raise HTTPException(status_code=403, detail="Only the task creator or higher roles can delete this task")
        try:
            current_index = ROLE_HIERARCHY.index(user.role)
            creator_index = ROLE_HIERARCHY.index(creator.role)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role configuration")
        if current_index >= creator_index:
            raise HTTPException(status_code=403, detail="Only the task creator or higher roles can delete this task")

    task = delete_task(
        db,
        task_id,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"message": "Task deleted successfully"}


@router.post("/{task_id}/pass", response_model=TaskOut)
def pass_task_route(
    task_id: int,
    payload: TaskPassRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if current_user.role == RoleEnum.TEAM_LEAD:
        _assert_team_lead_can_access_task(db, current_user, task, scope)

    # Prevent passing completed or cancelled tasks
    if task.status in [TaskStatus.COMPLETED, TaskStatus.CANCELLED]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail=f"Cannot pass a task with status '{task.status}'. Only pending or in-progress tasks can be passed."
        )

    if current_user.role != RoleEnum.ADMIN and task.assigned_to != current_user.user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the current assignee can pass this task")

    new_assignee = _get_assignee_in_scope(db, int(payload.new_assignee_id), scope, current_user)
    if not new_assignee:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="New assignee not found")

    if current_user.role == RoleEnum.EMPLOYEE:
        _assert_assignee_allowed(
            db, current_user, new_assignee, scope, project_id=task.project_id
        )
    else:
        _ensure_can_pass(current_user, new_assignee)
        if current_user.role == RoleEnum.TEAM_LEAD:
            _assert_team_lead_assignee_allowed(
                db,
                current_user,
                new_assignee,
                scope,
                project_id=task.project_id,
            )

    previous_assignee = task.assigned_to

    updated_task = pass_task(
        db,
        task_id=task_id,
        current_user_id=current_user.user_id,
        new_assignee_id=payload.new_assignee_id,
        note=payload.note,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )

    if not updated_task:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unable to pass task")

    new_assignee_name = new_assignee.name if new_assignee else None

    pass_details = {
        "from": previous_assignee,
        "from_name": current_user.name,
        "to": payload.new_assignee_id,
        "to_name": new_assignee_name,
        "note": payload.note,
    }

    title = "Task Passed"
    message = f"{current_user.name} passed task '{task.title}' to you."

    create_task_notification(
        db,
        task_id=task_id,
        recipient_id=payload.new_assignee_id,
        title=title,
        message=message,
        pass_details=pass_details,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )

    return TaskOut(
        task_id=updated_task.task_id,
        company_id=int(updated_task.company_id),
        title=updated_task.title,
        description=updated_task.description,
        status=updated_task.status,
        start_date=updated_task.start_date.date() if updated_task.start_date else None,
        due_date=updated_task.due_date.date() if updated_task.due_date else None,
        priority=updated_task.priority,
        assigned_to=updated_task.assigned_to,
        assigned_by=updated_task.assigned_by,
        project_id=updated_task.project_id,
        created_at=updated_task.created_at,
        last_passed_by=updated_task.last_passed_by,
        last_passed_to=updated_task.last_passed_to,
        last_pass_note=updated_task.last_pass_note,
        last_passed_at=updated_task.last_passed_at,
        assigned_to_name=updated_task.assigned_to_user.name if updated_task.assigned_to_user else None,
        assigned_by_name=updated_task.assigned_by_user.name if updated_task.assigned_by_user else None,
        assigned_by_role=updated_task.assigned_by_user.role if updated_task.assigned_by_user else None,
        assigned_to_role=updated_task.assigned_to_user.role if updated_task.assigned_to_user else None,
    )


@router.get("/{task_id}/history", response_model=list[TaskHistoryOut])
def task_history(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _task_in_scope_query(db, scope).filter(Task.task_id == task_id).first()
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if current_user.role == RoleEnum.TEAM_LEAD:
        _assert_team_lead_can_access_task(db, current_user, task, scope)
    elif (
        current_user.role != RoleEnum.ADMIN
        and task.assigned_to != current_user.user_id
        and task.assigned_by != current_user.user_id
    ):
        participated = (
            db.query(TaskHistory)
            .filter(
                TaskHistory.task_id == task_id,
                TaskHistory.user_id == current_user.user_id,
            )
            .first()
        )
        if not participated:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to view this task history")

    entries = get_task_history(
        db,
        task_id,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    history: list[TaskHistoryOut] = []
    for entry in entries:
        details = None
        if entry.details:
            try:
                details = json.loads(entry.details)
            except json.JSONDecodeError:
                details = {"raw": entry.details}
        history.append(
            TaskHistoryOut(
                id=entry.id,
                task_id=entry.task_id,
                user_id=entry.user_id,
                action=entry.action,
                details=details,
                created_at=entry.created_at,
            )
        )
    return history


@router.get("/notifications", response_model=list[TaskNotificationOut])
def task_notifications(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    notifications = list_task_notifications(
        db,
        current_user.user_id,
        viewer=current_user,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    return [_serialize_task_notification(notification) for notification in notifications]


@router.put("/notifications/{notification_id}/read", response_model=TaskNotificationOut)
def mark_task_notification(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    notification = mark_task_notification_as_read(
        db,
        notification_id=notification_id,
        user_id=current_user.user_id,
        viewer=current_user,
        company_id=scope["company_id"],
        branch_id=scope.get("branch_id"),
    )
    if not notification:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return _serialize_task_notification(notification)


@router.get("/deadline-warnings/{user_id}")
def get_deadline_warnings(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    """Get tasks with upcoming or overdue deadlines for a user"""
    if current_user.user_id != user_id and current_user.role not in [RoleEnum.ADMIN, RoleEnum.HR, RoleEnum.MANAGER]:
        raise HTTPException(status_code=403, detail="Not authorized to view this user's tasks")
    
    today = today_ist()
    three_days_from_now = today + timedelta(days=3)
    
    if _get_user_in_scope(db, int(user_id), scope) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found in selected tenant scope")

    # Get tasks assigned to user with deadlines within 3 days or overdue
    tasks = (
        db.query(Task)
        .filter(
            Task.assigned_to == user_id,
            Task.company_id == int(scope["company_id"]),
            Task.status.in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS]),
            Task.due_date.isnot(None),
            Task.due_date <= three_days_from_now,
        )
        .all()
    )
    
    warnings = []
    for task in tasks:
        if task.due_date:
            # Convert datetime to date for comparison
            task_due_date = task.due_date.date() if hasattr(task.due_date, 'date') else task.due_date
            days_until_deadline = (task_due_date - today).days
            
            if days_until_deadline < 0:
                warning_type = "overdue"
                message = f"Task '{task.title}' is {abs(days_until_deadline)} day(s) overdue"
            elif days_until_deadline == 0:
                warning_type = "due_today"
                message = f"Task '{task.title}' is due today"
            else:
                warning_type = "upcoming"
                message = f"Task '{task.title}' is due in {days_until_deadline} day(s)"
            
            warnings.append({
                "task_id": task.task_id,
                "title": task.title,
                "due_date": to_ist_iso(task.due_date),
                "status": task.status,
                "priority": task.priority,
                "warning_type": warning_type,
                "message": message,
                "days_until_deadline": days_until_deadline
            })
    
    return {"warnings": warnings}




@router.get("/export")
def export_tasks(
    status_filter: Optional[str] = None,
    priority: Optional[str] = None,
    assigned_to: Optional[int] = None,
    assigned_by: Optional[int] = None,
    assignee_role: Optional[RoleEnum] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    project_id: Optional[int] = None,
    search: Optional[str] = None,
    format: Literal["pdf", "csv"] = "pdf",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    if user.role != RoleEnum.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Only Admin can export all tasks",
        )

    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="start_date cannot be after end_date",
        )

    tasks = _get_admin_export_tasks(
        db,
        scope,
        status_filter=status_filter,
        priority=priority,
        start_date=start_date,
        end_date=end_date,
        assigned_to=assigned_to,
        assigned_by=assigned_by,
        assignee_role=assignee_role,
        project_id=project_id,
        search=search,
    )

    def format_datetime(value):
        return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""

    def format_date(value):
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        return ""

    def get_status(value):
        return value.value if hasattr(value, "value") else str(value or "")

    headers = [
        "Task ID",
        "Task Name",
        "Description",
        "Status",
        "Priority",
        "Assigned By",
        "Assigned To",
        "Created At",
        "Start Date",
        "Due Date",
        "Project ID",
    ]

    # ---------------- CSV EXPORT ----------------
    if format == "csv":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)

        for task in tasks:
            writer.writerow([
                task.task_id,
                task.title or "",
                task.description or "",
                get_status(task.status),
                task.priority or "",
                task.assigned_by_user.name if task.assigned_by_user else "",
                task.assigned_to_user.name if task.assigned_to_user else "",
                format_datetime(task.created_at),
                format_date(task.start_date),
                format_date(task.due_date),
                task.project_id or "",
            ])

        output.seek(0)

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="EMS_Tasks_Report.csv"'
            },
        )

    # ---------------- PDF EXPORT ----------------

    buffer = BytesIO()

    page_size =landscape(A4)
    page_width, page_height = page_size

    doc = SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        leftMargin=25,
        rightMargin=25,
        topMargin=25,
        bottomMargin=60,
    )

    styles = getSampleStyleSheet()
    elements = []

    # ---------------- STYLES ----------------

    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=16,
        leading=19,
        alignment=TA_CENTER,
        textColor=colors.black,
        spaceAfter=12,
    )

    meta_style = ParagraphStyle(
        "ReportMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=11,
        textColor=colors.black,
    )

    header_style = ParagraphStyle(
        "TableHeader",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=6.5,
        leading=8,
        alignment=TA_CENTER,
        textColor=colors.black,
        wordWrap="CJK",
        splitLongWords=1,
    )

    cell_style = ParagraphStyle(
        "TableCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=6.5,
        leading=8,
        alignment=0,
        textColor=colors.black,
        wordWrap="CJK",
        splitLongWords=1,
    )

    # ---------------- REPORT TITLE ----------------

    elements.append(
        Paragraph("Task Management Report", title_style)
    )

    # ---------------- REPORT PERIOD ----------------

    if start_date and end_date:
        period = f"{start_date} to {end_date}"
    elif start_date:
        period = f"From {start_date}"
    elif end_date:
        period = f"Until {end_date}"
    else:
        period = "All Time"

    # ---------------- TABLE COLUMN WIDTHS ----------------

    col_widths = [
       38, 75, 117, 54, 48, 83, 83, 102, 69, 69, 38
    ]

    table_width = sum(col_widths)

    # ---------------- REPORT INFORMATION ----------------

    report_info = [
        [
            Paragraph("<b>Company Name</b>", meta_style),
            ":",
            Paragraph("Shekru Labs India Pvt Ltd", meta_style),
        ],
        [
            Paragraph("<b>Period</b>", meta_style),
            ":",
            Paragraph(escape(period), meta_style),
        ],
        [
            Paragraph("<b>Generated On</b>", meta_style),
            ":",
            Paragraph(now_ist().strftime("%Y-%m-%d %H:%M:%S"), meta_style),
        ],
        [
            Paragraph("<b>Generated By</b>", meta_style),
            ":",
            Paragraph(escape(user.name or ""), meta_style),
        ],
    ]

    info_table = Table(
        report_info,
        colWidths=[85, 10, table_width - 95],
        hAlign="CENTER",
    )

    info_table.setStyle(TableStyle([
        ("ALIGN", (0, 0), (0, -1), "LEFT"),
        ("ALIGN", (1, 0), (1, -1), "CENTER"),
        ("ALIGN", (2, 0), (2, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    elements.extend([
        info_table,
        Spacer(1, 12),
    ])

    # ---------------- TABLE HEADER ----------------

    data = [[
        Paragraph(escape(header), header_style)
        for header in headers
    ]]

    data = [[
        Paragraph(
        "Project<br/>ID" if header == "Project ID" else escape(header),
        header_style
    )
    for header in headers
    ]]
    # ---------------- TABLE ROWS ----------------

    for task in tasks:
        row = [
            task.task_id,
            task.title or "",
            task.description or "",
            get_status(task.status),
            task.priority or "",
            task.assigned_by_user.name if task.assigned_by_user else "",
            task.assigned_to_user.name if task.assigned_to_user else "",
            format_datetime(task.created_at),
            format_date(task.start_date),
            format_date(task.due_date),
            task.project_id or "",
        ]

        data.append([
            Paragraph(escape(str(value)), cell_style)
            for value in row
        ])

    # ---------------- TASK TABLE ----------------

    table = Table(
        data,
        colWidths=col_widths,
        repeatRows=1,
        hAlign="CENTER",
    )

    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D9DDE5")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),

        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
            colors.white,
            colors.HexColor("#F2F2F2"),
        ]),

        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),

        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (3, 0), (4, -1), "CENTER"),
        ("ALIGN", (7, 0), (10, -1), "CENTER"),

        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))

    elements.append(table)

    # ---------------- FOOTER CONSTANTS ----------------

    COMPANY_NAME = "Shekru Labs India Pvt Ltd"
    COMPANY_ADDRESS = (
        "Office 2nd Floor, Manogat Appt., Treasure Park Road, "
        "Sahakar Nagar, Pune, Maharashtra 411009"
    )
    COMPANY_WEBSITE = "www.shekruweb.com"
    COMPANY_EMAIL = "hr@shekruweb.com"
    COMPANY_PHONE = "+91 7776827177"

    # ---------------- FOOTER ----------------

    def draw_footer(canvas, doc_obj):
        canvas.saveState()

        footer_font_size = 8
        horizontal_padding = 30
        footer_line_thickness = 0.5
        line_height = 11
        spacing_between_line_and_text = 8
        footer_bottom_padding = 15

        first_line_parts = []

        if COMPANY_ADDRESS:
            first_line_parts.append(COMPANY_ADDRESS)
        if COMPANY_WEBSITE:
            first_line_parts.append(f"Website: {COMPANY_WEBSITE}")
        if COMPANY_EMAIL:
            first_line_parts.append(f"Email: {COMPANY_EMAIL}")
        if COMPANY_PHONE:
            first_line_parts.append(f"Contact: {COMPANY_PHONE}")

        first_line_text = " | ".join(first_line_parts)

        copyright_text = (
            f"© {datetime.now().year} {COMPANY_NAME}. All rights reserved."
        )

        page_text = f"Page {canvas.getPageNumber()}"

        canvas.setFont("Helvetica", footer_font_size)
        canvas.setFillColor(colors.HexColor("#1e40af"))

        canvas.setFont("Helvetica-Bold", footer_font_size)

        page_num_width = canvas.stringWidth(
            page_text,
            "Helvetica-Bold",
            footer_font_size,
        )

        canvas.setFont("Helvetica", footer_font_size)

        available_width_line1 = (
            page_size[0] - (horizontal_padding * 2)
        )

        spacing_between_copyright_and_page = 15

        available_width_line2 = (
            page_size[0]
            - (horizontal_padding * 2)
            - page_num_width
            - spacing_between_copyright_and_page
        )

        first_line_final = first_line_text

        if canvas.stringWidth(
            first_line_text,
            "Helvetica",
            footer_font_size,
        ) > available_width_line1:

            parts = first_line_text.split(" | ")
            wrapped_lines = []
            current_line = ""

            for part in parts:
                separator = " | " if current_line else ""
                test_line = current_line + separator + part

                if canvas.stringWidth(
                    test_line,
                    "Helvetica",
                    footer_font_size,
                ) <= available_width_line1:
                    current_line = test_line
                else:
                    if current_line:
                        wrapped_lines.append(current_line)
                    current_line = part

            if current_line:
                wrapped_lines.append(current_line)

            first_line_final = (
                wrapped_lines[0] if wrapped_lines else first_line_text
            )

        copyright_final = copyright_text

        if canvas.stringWidth(
            copyright_text,
            "Helvetica",
            footer_font_size,
        ) > available_width_line2:

            max_chars = int(
                available_width_line2 / (footer_font_size * 0.6)
            )

            if len(copyright_text) > max_chars:
                copyright_final = copyright_text[:max_chars - 3] + "..."

        footer_text_bottom = footer_bottom_padding
        footer_text_top = footer_text_bottom + line_height

        footer_line_y = (
            footer_text_top + spacing_between_line_and_text
        )

        canvas.setStrokeColor(colors.HexColor("#1e40af"))
        canvas.setLineWidth(footer_line_thickness)

        canvas.line(
            horizontal_padding,
            footer_line_y,
            page_size[0] - horizontal_padding,
            footer_line_y,
        )

        canvas.setFont("Helvetica", footer_font_size)
        canvas.setFillColor(colors.HexColor("#1e40af"))

        canvas.drawString(
            horizontal_padding,
            footer_text_top,
            first_line_final,
        )

        canvas.drawString(
            horizontal_padding,
            footer_text_bottom,
            copyright_final,
        )

        canvas.setFont("Helvetica-Bold", footer_font_size)
        canvas.setFillColor(colors.HexColor("#1e40af"))

        page_x = page_size[0] - horizontal_padding

        canvas.drawRightString(
            page_x,
            footer_text_bottom,
            page_text,
        )

        canvas.restoreState()

    # ---------------- GENERATE PDF ----------------

    doc.build(
        elements,
        onFirstPage=draw_footer,
        onLaterPages=draw_footer,
    )

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                'attachment; filename="EMS_Tasks_Report.pdf"'
            )
        },
    )
