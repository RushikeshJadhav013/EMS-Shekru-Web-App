import json
import csv

from datetime import datetime, date, timedelta
from io import BytesIO, StringIO
from typing import Optional, Literal
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse

from sqlalchemy import or_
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
        q = q.filter(Task.status == status_filter)

    if priority:
        q = q.filter(Task.priority == priority)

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
    
    today = date.today()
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
                "due_date": task.due_date.isoformat(),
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
    # Admin-only access
    if user.role != RoleEnum.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Admin can export all tasks"
        )

    # Validate date range
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="start_date cannot be after end_date"
        )

    # Fetch tasks using common filters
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

    # CSV Export
    if format == "csv":
        output = StringIO()
        writer = csv.writer(output)

        writer.writerow([
            "Task ID",
            "Title",
            "Description",
            "Status",
            "Priority",
            "Start Date",
            "Due Date",
            "Created At",
            "Assigned By ID",
            "Assigned By Name",
            "Assigned By Role",
            "Assigned To ID",
            "Assigned To Name",
            "Assigned To Role",
            "Project ID",
        ])

        for task in tasks:
            assigner = task.assigned_by_user
            assignee = task.assigned_to_user

            writer.writerow([
                task.task_id,
                task.title,
                task.description or "",
                task.status.value if hasattr(task.status, "value") else task.status,
                task.priority,
                task.start_date.date() if task.start_date else "",
                task.due_date.date() if task.due_date else "",
                task.created_at or "",
                task.assigned_by,
                assigner.name if assigner else "",
                assigner.role.value if assigner and hasattr(assigner.role, "value") else (assigner.role if assigner else ""),
                task.assigned_to,
                assignee.name if assignee else "",
                assignee.role.value if assignee and hasattr(assignee.role, "value") else (assignee.role if assignee else ""),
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

    # PDF Export
    buffer = BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=20,
        leftMargin=20,
        topMargin=25,
        bottomMargin=25,
    )

    
    styles = getSampleStyleSheet()

    # Title style
    title_style = ParagraphStyle(
        "TaskTitle",
        parent=styles["Title"],
        alignment=TA_CENTER,
        fontSize=16,
        leading=20,
        textColor=colors.HexColor("#1F1F1F"),
        spaceAfter=8,
    )

    # Metadata style
    meta_style = ParagraphStyle(
        "TaskMeta",
        parent=styles["Normal"],
        fontSize=8,
        leading=12,
    )

    # Table header style
    header_style = ParagraphStyle(
        "TaskHeader",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=6,
        leading=8,
        alignment=TA_CENTER,
        textColor=colors.black,
    )

    # Table cell style
    cell_style = ParagraphStyle(
        "TaskCell",
        parent=styles["Normal"],
        fontSize=6,
        leading=8,
        wordWrap="CJK",
        alignment=0,
    )

    elements = [
        Paragraph("EMS - Complete Task Report", title_style),
        Spacer(1, 10),
    ]

    # Report information
    report_info = [
        [
            Paragraph("<b>Total Tasks:</b>", meta_style),
            Paragraph(str(len(tasks)), meta_style),
        ],
        [
            Paragraph("<b>Generated On:</b>", meta_style),
            Paragraph(now_ist().strftime("%d-%m-%Y %I:%M %p"), meta_style),
        ],
        [
            Paragraph("<b>Report Type:</b>", meta_style),
            Paragraph("Task Directory", meta_style),
        ],
    ]

    info_table = Table(
        report_info,
        colWidths=[85, 150],
        hAlign="LEFT",
    )

    info_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    elements.append(info_table)
    elements.append(Spacer(1, 12))

    headers = [
        "Task ID",
        "Title",
        "Description",
        "Status",
        "Priority",
        "Start Date",
        "Due Date",
        "Created At",
        "Assigned By ID",
        "Assigned By Name",
        "Assigned By Role",
        "Assigned To ID",
        "Assigned To Name",
        "Assigned To Role",
        "Project ID",
    ]

    data = [[
        Paragraph(header, header_style)
        for header in headers
    ]]

    for task in tasks:
        assigner = task.assigned_by_user
        assignee = task.assigned_to_user

        row = [
            task.task_id,
            task.title or "",
            task.description or "",
            task.status.value if hasattr(task.status, "value") else str(task.status or ""),
            task.priority or "",
            str(task.start_date.date()) if task.start_date else "",
            str(task.due_date.date()) if task.due_date else "",
            str(task.created_at or ""),
            task.assigned_by or "",
            assigner.name if assigner else "",
            str(assigner.role.value if hasattr(assigner.role, "value") else assigner.role) if assigner else "",
            task.assigned_to or "",
            assignee.name if assignee else "",
            str(assignee.role.value if hasattr(assignee.role, "value") else assignee.role) if assignee else "",
            task.project_id or "",
        ]

        data.append([
            Paragraph(escape(str(value)), cell_style)
            for value in row
        ])

    # Column widths: total 802 points
    table = Table(
        data,
        repeatRows=1,
        colWidths=[
            32, 64, 101, 45, 37,
            51, 51, 75, 37, 69,
            51, 37, 69, 51, 32
        ],
        hAlign="CENTER",
    )

    table.setStyle(TableStyle([
        # Header background
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D9D9D9")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),

        # Alternate row background
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
            colors.white,
            colors.HexColor("#F2F2F2"),
        ]),

        # Borders
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#808080")),

        # Alignment
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (3, 0), (8, -1), "CENTER"),
        ("ALIGN", (11, 0), (14, -1), "CENTER"),

        # Padding
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    elements.append(table)

    doc.build(elements)

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="EMS_Tasks_Report.pdf"'
        },
    )
