"""Previous-month performance report data and email dispatch."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import List, Optional, Set

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.crud.leave_calendar_crud import list_holidays
from app.db.models.attendance import Attendance
from app.db.models.company import Company
from app.db.models.leave import Leave
from app.db.models.performance_report_email_log import PerformanceReportEmailLog
from app.db.models.task import Task
from app.db.models.user import User
from app.enums import RoleEnum, TaskStatus
from app.services.performance_email_service import send_performance_report_email
from app.utils.timezone import now_ist

logger = logging.getLogger(__name__)


@dataclass
class PreviousMonthPeriod:
    start: datetime
    end: datetime
    report_month: int
    report_year: int
    start_date_str: str
    end_date_str: str

    @property
    def period_start(self) -> date:
        return self.start.date()

    @property
    def period_end(self) -> date:
        return self.end.date()


@dataclass
class SendReportsResult:
    report_month: int
    report_year: int
    dry_run: bool
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    details: List[dict] = field(default_factory=list)


def previous_month_is_available(today: Optional[date] = None) -> bool:
    today = today or now_ist().date()
    return today.day >= 5


def previous_month_period(today: Optional[date] = None) -> PreviousMonthPeriod:
    today = today or now_ist().date()
    if today.month == 1:
        report_month = 12
        report_year = today.year - 1
    else:
        report_month = today.month - 1
        report_year = today.year

    start = datetime(report_year, report_month, 1)
    current_month_start = datetime(today.year, today.month, 1)
    end = current_month_start - timedelta(seconds=1)
    return PreviousMonthPeriod(
        start=start,
        end=end,
        report_month=report_month,
        report_year=report_year,
        start_date_str=start.strftime("%Y-%m-%d"),
        end_date_str=end.strftime("%Y-%m-%d"),
    )


def _is_report_working_day(day: date, holiday_dates: Set[date]) -> bool:
    return day.weekday() < 5 and day not in holiday_dates


def _role_value(user: User) -> str:
    role = getattr(user, "role", None)
    if hasattr(role, "value"):
        return role.value
    return str(role) if role is not None else ""


def eligible_performance_email_users(
    db: Session,
    company_id: int,
    period: PreviousMonthPeriod,
    employee_id: Optional[str] = None,
) -> List[User]:
    """Active non-admin users whose employment overlaps the report month."""
    query = db.query(User).filter(
        User.is_active.is_(True),
        User.company_id == company_id,
        User.role != RoleEnum.ADMIN,
        or_(User.joining_date.is_(None), User.joining_date <= period.end.date()),
        or_(User.resignation_date.is_(None), User.resignation_date >= period.start.date()),
    )
    if employee_id:
        query = query.filter(User.employee_id == employee_id)
    return query.all()


def _working_day_stats(db: Session, company_id: int, period: PreviousMonthPeriod) -> dict:
    holiday_dates = {
        h.date
        for h in list_holidays(
            db,
            company_id=int(company_id),
            start=period.period_start,
            end=period.period_end,
        )
    }

    total_working_days = 0
    company_holiday_days = 0
    weekend_holiday_days = 0
    current_day = period.period_start
    while current_day <= period.period_end:
        if current_day.weekday() >= 5:
            weekend_holiday_days += 1
        elif current_day in holiday_dates:
            company_holiday_days += 1
        else:
            total_working_days += 1
        current_day += timedelta(days=1)

    return {
        "holiday_dates": holiday_dates,
        "total_working_days": total_working_days,
        "company_holiday_days": company_holiday_days,
        "weekend_holiday_days": weekend_holiday_days,
        "late_cutoff": datetime.strptime("09:30", "%H:%M").time(),
        "early_cutoff": datetime.strptime("18:00", "%H:%M").time(),
    }


def build_report_data(
    db: Session,
    employees: List[User],
    company_id: int,
    period: PreviousMonthPeriod,
) -> List[dict]:
    stats = _working_day_stats(db, company_id, period)
    holiday_dates = stats["holiday_dates"]
    total_working_days = stats["total_working_days"]
    late_cutoff = stats["late_cutoff"]
    early_cutoff = stats["early_cutoff"]
    report_data = []

    for emp in employees:
        attendance_records = db.query(Attendance).filter(
            Attendance.user_id == emp.user_id,
            Attendance.company_id == int(company_id),
            Attendance.check_in >= period.start,
            Attendance.check_in <= period.end,
        ).all()

        working_day_records = [
            att
            for att in attendance_records
            if att.check_in and _is_report_working_day(att.check_in.date(), holiday_dates)
        ]

        attendance_days = len({att.check_in.date() for att in working_day_records})
        attendance_score = (
            round((attendance_days / total_working_days) * 100)
            if total_working_days > 0
            else 0
        )
        late_count = sum(1 for att in working_day_records if att.check_in.time() > late_cutoff)
        early_departure_count = sum(
            1
            for att in working_day_records
            if att.check_out and att.check_out.time() < early_cutoff
        )

        tasks = db.query(Task).filter(
            Task.assigned_to == emp.user_id,
            Task.company_id == int(company_id),
        ).all()
        total_tasks = len(tasks)
        pending_tasks = sum(1 for t in tasks if t.status == TaskStatus.PENDING.value)
        in_progress_tasks = sum(1 for t in tasks if t.status == TaskStatus.IN_PROGRESS.value)
        completed_tasks = sum(1 for t in tasks if t.status == TaskStatus.COMPLETED.value)
        task_completion_rate = (
            round((completed_tasks / total_tasks) * 100) if total_tasks > 0 else 0
        )

        leaves = db.query(Leave).filter(
            Leave.user_id == emp.user_id,
            Leave.company_id == int(company_id),
            Leave.start_date >= period.start,
            Leave.end_date <= period.end,
        ).all()
        total_leaves = len(leaves)
        approved_leaves = sum(1 for leave in leaves if leave.status == "approved")
        pending_leaves = sum(1 for leave in leaves if leave.status == "pending")
        rejected_leaves = sum(1 for leave in leaves if leave.status == "rejected")
        leave_types = {}
        for leave in leaves:
            leave_type = leave.leave_type or "unspecified"
            leave_types[leave_type] = leave_types.get(leave_type, 0) + 1
        total_leave_days = sum(
            (leave.end_date - leave.start_date).days + 1
            for leave in leaves
            if leave.status == "approved"
        )

        performance_score = round((attendance_score + task_completion_rate) / 2)
        report_data.append({
            "employee_id": emp.employee_id or str(emp.user_id),
            "name": emp.name,
            "email": emp.email,
            "department": emp.department or "N/A",
            "designation": emp.designation or "N/A",
            "role": _role_value(emp),
            "working_days": total_working_days,
            "company_holiday_days": stats["company_holiday_days"],
            "weekend_holiday_days": stats["weekend_holiday_days"],
            "attendance_days": attendance_days,
            "attendance_score": attendance_score,
            "late_arrivals": late_count,
            "early_departures": early_departure_count,
            "absent_days": total_working_days - attendance_days,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "pending_tasks": pending_tasks,
            "in_progress_tasks": in_progress_tasks,
            "task_completion_rate": task_completion_rate,
            "total_leaves": total_leaves,
            "approved_leaves": approved_leaves,
            "pending_leaves": pending_leaves,
            "rejected_leaves": rejected_leaves,
            "total_leave_days": total_leave_days,
            "leave_types": leave_types,
            "performance_score": performance_score,
        })

    return report_data


def _pdf_buffer(report_data: List[dict], period: PreviousMonthPeriod, employee_id: Optional[str]):
    from app.routes.report_routes import build_performance_pdf_buffer

    return build_performance_pdf_buffer(
        report_data,
        period.start_date_str,
        period.end_date_str,
        employee_id,
    )


def _get_log(
    db: Session,
    company_id: int,
    user_id: int,
    report_year: int,
    report_month: int,
) -> Optional[PerformanceReportEmailLog]:
    return (
        db.query(PerformanceReportEmailLog)
        .filter(
            PerformanceReportEmailLog.company_id == company_id,
            PerformanceReportEmailLog.user_id == user_id,
            PerformanceReportEmailLog.report_year == report_year,
            PerformanceReportEmailLog.report_month == report_month,
        )
        .first()
    )


def _upsert_log(
    db: Session,
    company_id: int,
    user_id: int,
    report_year: int,
    report_month: int,
    status: str,
    error_message: Optional[str] = None,
) -> None:
    row = _get_log(db, company_id, user_id, report_year, report_month)
    if row:
        row.status = status
        row.error_message = error_message
        row.sent_at = now_ist()
    else:
        db.add(
            PerformanceReportEmailLog(
                company_id=company_id,
                user_id=user_id,
                report_year=report_year,
                report_month=report_month,
                status=status,
                error_message=error_message,
                sent_at=now_ist(),
            )
        )
    db.commit()


def send_previous_month_reports_for_company(
    db: Session,
    company_id: int,
    employee_id: Optional[str] = None,
    force: bool = False,
    today: Optional[date] = None,
) -> SendReportsResult:
    """Email last month's individual PDF to every non-admin in the company."""
    from app.core.config import settings

    today = today or now_ist().date()
    period = previous_month_period(today)
    result = SendReportsResult(
        report_month=period.report_month,
        report_year=period.report_year,
        dry_run=not settings.is_production,
    )

    if not previous_month_is_available(today) and not force:
        result.details.append({
            "status": "blocked",
            "message": "Previous month reports are emailed from the 5th of the current month.",
        })
        return result

    employees = eligible_performance_email_users(db, company_id, period, employee_id=employee_id)
    if not employees:
        result.details.append({
            "status": "empty",
            "message": "No eligible non-admin employees found.",
        })
        return result

    for emp in employees:
        email = (emp.email or "").strip()
        if not email:
            result.skipped += 1
            result.details.append({
                "employee_id": emp.employee_id,
                "status": "skipped",
                "reason": "missing_email",
            })
            continue

        existing = _get_log(
            db, company_id, emp.user_id, period.report_year, period.report_month
        )
        if existing and existing.status == "sent" and not force:
            result.skipped += 1
            result.details.append({
                "employee_id": emp.employee_id,
                "email": email,
                "status": "skipped",
                "reason": "already_sent",
            })
            continue

        try:
            report_data = build_report_data(db, [emp], company_id, period)
            pdf_buffer = _pdf_buffer(report_data, period, emp.employee_id)
            ok = send_performance_report_email(
                to_email=email,
                employee_name=emp.name,
                month=period.report_month,
                year=period.report_year,
                pdf_buffer=pdf_buffer,
            )
            if ok:
                _upsert_log(
                    db, company_id, emp.user_id, period.report_year, period.report_month, "sent"
                )
                result.sent += 1
                result.details.append({
                    "employee_id": emp.employee_id,
                    "email": email,
                    "status": "sent" if settings.is_production else "dry_run",
                })
            else:
                _upsert_log(
                    db,
                    company_id,
                    emp.user_id,
                    period.report_year,
                    period.report_month,
                    "failed",
                    "smtp_send_failed",
                )
                result.failed += 1
                result.details.append({
                    "employee_id": emp.employee_id,
                    "email": email,
                    "status": "failed",
                    "reason": "smtp_send_failed",
                })
        except Exception as exc:
            logger.exception(
                "Failed performance report email for user_id=%s company_id=%s",
                emp.user_id,
                company_id,
            )
            _upsert_log(
                db,
                company_id,
                emp.user_id,
                period.report_year,
                period.report_month,
                "failed",
                str(exc),
            )
            result.failed += 1
            result.details.append({
                "employee_id": emp.employee_id,
                "email": email,
                "status": "failed",
                "reason": str(exc),
            })

    return result


def send_previous_month_reports_all_companies(
    db: Session,
    force: bool = False,
    company_id: Optional[int] = None,
) -> List[dict]:
    today = now_ist().date()
    query = db.query(Company).filter(
        Company.status.is_(True),
        Company.is_deleted.is_(False),
    )
    if company_id is not None:
        query = query.filter(Company.company_id == company_id)
    companies = query.all()

    summaries = []
    for company in companies:
        company_result = send_previous_month_reports_for_company(
            db,
            company_id=company.company_id,
            force=force,
            today=today,
        )
        summaries.append({
            "company_id": company.company_id,
            "company_name": company.company_name,
            "report_month": company_result.report_month,
            "report_year": company_result.report_year,
            "dry_run": company_result.dry_run,
            "sent": company_result.sent,
            "skipped": company_result.skipped,
            "failed": company_result.failed,
        })
    return summaries
