from sqlalchemy import func, and_, or_, extract, false
from sqlalchemy.orm import Session
from typing import List, Optional
from app.utils.department_utils import department_tokens_lower
from app.db.models.shift import Shift, ShiftAssignment, ShiftNotification
from app.db.models.user import User
from app.db.models.leave import Leave
from app.enums import RoleEnum
from app.utils.timezone import now_ist


def get_shifts_by_departments(db: Session, departments: Optional[List[str]] = None) -> List[Shift]:
    """Retrieve shifts that belong to any of the supplied departments (case‑insensitive).
    Global shifts (department IS NULL) are always included.
    """
    query = db.query(Shift).filter(Shift.is_active == True)
    if departments:
        lower_depts = [d.lower() for d in departments]
        # Build a list of equality filters for each department token
        dept_filters = [func.lower(Shift.department) == d for d in lower_depts]
        # Include global shifts as well
        query = query.filter(or_(*dept_filters, Shift.department.is_(None)))
    else:
        query = query.filter(Shift.department.is_(None))
    return query.order_by(Shift.start_time).all()

from sqlalchemy import func, and_, or_, extract, false
from datetime import datetime, date, timedelta, time as dt_time
from typing import List, Optional
from app.db.models.shift import Shift, ShiftAssignment, ShiftNotification
from app.db.models.user import User
from app.db.models.leave import Leave
from app.enums import RoleEnum
from app.utils.timezone import now_ist
from app.utils.department_utils import department_tokens_lower, department_token_regex_pattern


def create_shift(
    db: Session,
    name: str,
    start_time: str,
    end_time: str,
    company_id: int,
    department: Optional[str] = None,
    description: Optional[str] = None,
    is_active: bool = True,
):
    """Create a new shift"""
    try:
        start = datetime.strptime(start_time, "%H:%M").time()
        end = datetime.strptime(end_time, "%H:%M").time()
        
        shift = Shift(
            name=name,
            start_time=start,
            end_time=end,
            company_id=company_id,
            department=department,
            description=description,
            is_active=is_active,
        )
        db.add(shift)
        db.commit()
        db.refresh(shift)
        return shift
    except Exception as e:
        db.rollback()
        raise ValueError(f"Failed to create shift: {str(e)}")


def get_shift(
    db: Session,
    shift_id: int,
    *,
    company_id: int | None = None,
) -> Optional[Shift]:
    """Get a shift by ID, optionally restricted to a company."""
    q = db.query(Shift).filter(Shift.shift_id == shift_id)
    if company_id is not None:
        q = q.filter(Shift.company_id == company_id)
    return q.first()


def get_shifts_by_department(
    db: Session,
    department: Optional[str] = None,
    *,
    company_id: int,
    allowed_departments: Optional[list[str]] = None,
) -> List[Shift]:
    """Get active shifts for a company and department (or company-global shifts if department is None)."""
    query = db.query(Shift).filter(
        Shift.is_active == True,
        Shift.company_id == company_id,
    )
    
    if department:
        # Get department-specific shifts and global shifts (where department is NULL)
        # Use case-insensitive comparison for department matching
        query = query.filter(
            or_(
                func.lower(Shift.department) == func.lower(department),
                Shift.department.is_(None)
            )
        )
    else:
        # If no department requested, return shifts for allowed departments + global shifts.
        if allowed_departments:
            lowered = [d.lower() for d in allowed_departments if d]
            query = query.filter(
                or_(
                    Shift.department.is_(None),
                    func.lower(Shift.department).in_(lowered),
                )
            )
        else:
            # Get only global shifts
            query = query.filter(Shift.department.is_(None))
    
    return query.order_by(Shift.start_time).all()


def get_shifts_for_department_tokens(
    db: Session,
    department_tokens: List[str],
    *,
    company_id: int,
) -> List[Shift]:
    """Return active shifts for any of the given department tokens (plus company-global shifts)."""
    tokens = [t.strip().lower() for t in department_tokens if t and t.strip()]
    if not tokens:
        return get_shifts_by_department(db, None, company_id=company_id)

    query = db.query(Shift).filter(
        Shift.is_active == True,
        Shift.company_id == company_id,
    )
    query = query.filter(
        or_(
            Shift.department.is_(None),
            func.lower(Shift.department).in_(tokens),
        )
    )
    return query.order_by(Shift.start_time).all()


def user_has_department_token(user_department: Optional[str], department: str) -> bool:
    """True if user's comma-separated departments include the given department token."""
    token = (department or "").strip().lower()
    if not token:
        return False
    return token in department_tokens_lower(user_department)


def _department_token_rlike_filter(department: str):
    """SQLAlchemy filter: User.department contains department as a comma-separated token."""
    pattern = department_token_regex_pattern(department.strip())
    return and_(User.department.isnot(None), User.department.op("RLIKE")(pattern))


def update_shift(
    db: Session,
    shift_id: int,
    name: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    description: Optional[str] = None,
    is_active: Optional[bool] = None,
):
    """Update a shift"""
    shift = db.query(Shift).filter(Shift.shift_id == shift_id).first()
    if not shift:
        return None
    
    if name:
        shift.name = name
    if start_time:
        shift.start_time = datetime.strptime(start_time, "%H:%M").time()
    if end_time:
        shift.end_time = datetime.strptime(end_time, "%H:%M").time()
    if description is not None:
        shift.description = description
    if is_active is not None:
        shift.is_active = is_active
    
    db.commit()
    db.refresh(shift)
    return shift


def delete_shift(db: Session, shift_id: int) -> bool:
    """Permanently delete a shift and cascade related records"""
    shift = db.query(Shift).filter(Shift.shift_id == shift_id).first()
    if not shift:
        return False
    
    try:
        db.delete(shift)
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def assign_shift(
    db: Session,
    user_id: int,
    shift_id: int,
    assignment_date: date,
    assigned_by: int,
    notes: Optional[str] = None,
) -> ShiftAssignment:
    """Assign a user to a shift for a specific date"""
    # Check if user already has an assignment for this date
    existing = db.query(ShiftAssignment).filter(
        ShiftAssignment.user_id == user_id,
        ShiftAssignment.assignment_date == assignment_date
    ).first()
    
    is_reassigned = False
    if existing:
        # Update existing assignment (reassignment)
        existing.shift_id = shift_id
        existing.assigned_by = assigned_by
        existing.notes = notes
        existing.is_reassigned = True
        existing.updated_at = now_ist()
        db.commit()
        db.refresh(existing)
        return existing
    else:
        # Create new assignment
        assignment = ShiftAssignment(
            user_id=user_id,
            shift_id=shift_id,
            assignment_date=assignment_date,
            assigned_by=assigned_by,
            notes=notes,
            is_reassigned=False,
        )
        db.add(assignment)
        db.commit()
        db.refresh(assignment)
        return assignment


def bulk_assign_shift(
    db: Session,
    user_ids: List[int],
    shift_id: int,
    assignment_date: date,
    assigned_by: int,
    notes: Optional[str] = None,
) -> List[ShiftAssignment]:
    """Bulk assign multiple users to a shift"""
    assignments = []
    for user_id in user_ids:
        assignment = assign_shift(db, user_id, shift_id, assignment_date, assigned_by, notes)
        assignments.append(assignment)
    return assignments


def get_shift_assignment(db: Session, assignment_id: int) -> Optional[ShiftAssignment]:
    """Get a shift assignment by ID"""
    return db.query(ShiftAssignment).filter(ShiftAssignment.assignment_id == assignment_id).first()


def get_user_shift_assignments(
    db: Session,
    user_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> List[ShiftAssignment]:
    """Get shift assignments for a user within a date range"""
    query = db.query(ShiftAssignment).filter(ShiftAssignment.user_id == user_id)
    
    if start_date:
        query = query.filter(ShiftAssignment.assignment_date >= start_date)
    if end_date:
        query = query.filter(ShiftAssignment.assignment_date <= end_date)
    
    return query.order_by(ShiftAssignment.assignment_date.desc()).all()


def _department_scope_filter(
    department: Optional[str] = None,
    allowed_departments: Optional[List[str]] = None,
):
    """Build SQLAlchemy filter for one department token or a list of allowed tokens."""
    if department:
        return _department_token_rlike_filter(department)
    if allowed_departments is not None:
        tokens = [d.strip() for d in allowed_departments if d and d.strip()]
        if not tokens:
            return false()
        return or_(*[_department_token_rlike_filter(d) for d in tokens])
    return None


def get_department_shift_schedule(
    db: Session,
    department: Optional[str] = None,
    schedule_date: date = None,
    *,
    company_id: int | None = None,
    branch_id: int | None = None,
    allowed_departments: Optional[List[str]] = None,
) -> dict:
    """Get shift schedule for a department (or all allowed departments when department is None)."""
    if company_id is None:
        raise ValueError("company_id is required for department shift schedule")

    if department:
        shifts = get_shifts_by_department(db, department, company_id=company_id)
        schedule_label = department
    elif allowed_departments is not None:
        shifts = get_shifts_for_department_tokens(db, allowed_departments, company_id=company_id)
        schedule_label = "All Departments"
    else:
        shifts = (
            db.query(Shift)
            .filter(Shift.is_active == True, Shift.company_id == company_id)
            .order_by(Shift.start_time)
            .all()
        )
        schedule_label = "All Departments"

    dept_filter = _department_scope_filter(department, allowed_departments)

    # Get all assignments for this date
    assignments_q = (
        db.query(ShiftAssignment)
        .join(User, User.user_id == ShiftAssignment.user_id)
        .filter(ShiftAssignment.assignment_date == schedule_date)
    )
    if dept_filter is not None:
        assignments_q = assignments_q.filter(dept_filter)
    if company_id is not None:
        assignments_q = assignments_q.filter(User.company_id == company_id)
    if branch_id is not None:
        assignments_q = assignments_q.filter(User.branch_id == branch_id)
    assignments = assignments_q.all()

    # Get users whose department list matches the requested scope
    dept_users_q = db.query(User).filter(
        User.is_active == True,
        User.role.in_([RoleEnum.EMPLOYEE, RoleEnum.TEAM_LEAD]),
    )
    if dept_filter is not None:
        dept_users_q = dept_users_q.filter(dept_filter)
    if company_id is not None:
        dept_users_q = dept_users_q.filter(User.company_id == company_id)
    if branch_id is not None:
        dept_users_q = dept_users_q.filter(User.branch_id == branch_id)
    department_users = dept_users_q.all()

    # Get users on leave for this date
    users_on_leave_q = db.query(User).join(Leave).filter(
        User.is_active == True,
        Leave.start_date <= schedule_date,
        Leave.end_date >= schedule_date,
        Leave.status == "Approved",
    )
    if dept_filter is not None:
        users_on_leave_q = users_on_leave_q.filter(dept_filter)
    if company_id is not None:
        users_on_leave_q = users_on_leave_q.filter(User.company_id == company_id)
    if branch_id is not None:
        users_on_leave_q = users_on_leave_q.filter(User.branch_id == branch_id)
    users_on_leave = users_on_leave_q.distinct().all()

    # Build shift schedule
    shift_schedule = []
    assigned_user_ids = set()

    for shift in shifts:
        shift_assignments = [a for a in assignments if a.shift_id == shift.shift_id]
        assigned_user_ids.update([a.user_id for a in shift_assignments])

        shift_schedule.append({
            "shift": shift,
            "assignments": shift_assignments,
            "total_assigned": len(shift_assignments),
        })

    # Find unassigned users
    unassigned_users = [u for u in department_users if u.user_id not in assigned_user_ids]

    return {
        "department": schedule_label,
        "date": schedule_date,
        "shifts": shift_schedule,
        "users_on_leave": users_on_leave,
        "unassigned_users": unassigned_users,
    }


def get_department_shift_schedule_range(
    db: Session,
    department: Optional[str] = None,
    start_date: date = None,
    end_date: date = None,
    *,
    company_id: int | None = None,
    branch_id: int | None = None,
    allowed_departments: Optional[List[str]] = None,
) -> dict:
    """Get shift schedules for a department (or all allowed departments) across a date range."""
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")

    days = []
    current_date = start_date
    while current_date <= end_date:
        day_schedule = get_department_shift_schedule(
            db,
            department,
            current_date,
            company_id=company_id,
            branch_id=branch_id,
            allowed_departments=allowed_departments,
        )
        days.append(day_schedule)
        current_date += timedelta(days=1)

    schedule_label = department if department else "All Departments"
    return {
        "department": schedule_label,
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
    }


def update_shift_assignment(
    db: Session,
    assignment_id: int,
    shift_id: Optional[int] = None,
    assignment_date: Optional[date] = None,
    notes: Optional[str] = None,
) -> Optional[ShiftAssignment]:
    """Update a shift assignment"""
    assignment = db.query(ShiftAssignment).filter(ShiftAssignment.assignment_id == assignment_id).first()
    if not assignment:
        return None
    
    if shift_id:
        assignment.shift_id = shift_id
        assignment.is_reassigned = True
    if assignment_date:
        assignment.assignment_date = assignment_date
    if notes is not None:
        assignment.notes = notes
    
    assignment.updated_at = now_ist()
    db.commit()
    db.refresh(assignment)
    return assignment


def delete_shift_assignment(db: Session, assignment_id: int) -> bool:
    """Delete a shift assignment"""
    assignment = db.query(ShiftAssignment).filter(ShiftAssignment.assignment_id == assignment_id).first()
    if not assignment:
        return False
    
    db.delete(assignment)
    db.commit()
    return True


def create_shift_notification(
    db: Session,
    user_id: int,
    shift_assignment_id: int,
    notification_type: str,
    title: str,
    message: str,
) -> ShiftNotification:
    """Create a notification for shift assignment"""
    notification = ShiftNotification(
        user_id=user_id,
        shift_assignment_id=shift_assignment_id,
        notification_type=notification_type,
        title=title,
        message=message,
        is_read=False,
    )
    db.add(notification)
    db.commit()
    db.refresh(notification)
    return notification


def get_shift_notifications(
    db: Session,
    user_id: int,
    *,
    company_id: int | None = None,
    branch_id: int | None = None,
) -> List[ShiftNotification]:
    """Get all shift notifications for a user"""
    q = (
        db.query(ShiftNotification)
        .join(ShiftAssignment, ShiftAssignment.assignment_id == ShiftNotification.shift_assignment_id)
        .join(Shift, Shift.shift_id == ShiftAssignment.shift_id)
        .filter(ShiftNotification.user_id == user_id)
    )
    if company_id is not None:
        q = q.filter(Shift.company_id == int(company_id))
    return q.order_by(ShiftNotification.created_at.desc()).all()


def mark_notification_as_read(
    db: Session,
    notification_id: int,
    user_id: int,
    *,
    company_id: int | None = None,
    branch_id: int | None = None,
) -> bool:
    """Mark a notification as read"""
    q = (
        db.query(ShiftNotification)
        .join(ShiftAssignment, ShiftAssignment.assignment_id == ShiftNotification.shift_assignment_id)
        .join(Shift, Shift.shift_id == ShiftAssignment.shift_id)
        .filter(
            ShiftNotification.notification_id == notification_id,
            ShiftNotification.user_id == user_id,
        )
    )
    if company_id is not None:
        q = q.filter(Shift.company_id == int(company_id))
    notification = q.first()
    
    if not notification:
        return False
    
    notification.is_read = True
    db.commit()
    return True

