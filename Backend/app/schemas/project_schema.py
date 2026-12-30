from datetime import date, datetime
from typing import Optional, Literal

from pydantic import BaseModel, Field, constr, field_validator, model_validator
from app.utils.timezone import ISTDateTime

ProjectStatusLiteral = Literal["planned", "in_progress", "completed", "archived", "cancelled"]
MIN_PROJECT_DATE = date(1900, 1, 1)
MAX_PROJECT_DATE = date(2100, 12, 31)


def validate_project_date_bounds(value: Optional[date], field_label: str) -> Optional[date]:
    """Ensure project dates stay within calendar years 1900-2100."""
    if value is None:
        return None
    if value < MIN_PROJECT_DATE or value > MAX_PROJECT_DATE:
        raise ValueError(
            f"{field_label} must be between {MIN_PROJECT_DATE.isoformat()} and {MAX_PROJECT_DATE.isoformat()}"
        )
    return value


class _ProjectDateValidationMixin:
    @field_validator("start_date")
    @classmethod
    def _validate_start_date_bounds(cls, v: Optional[date]) -> Optional[date]:
        return validate_project_date_bounds(v, "start_date")

    @field_validator("end_date")
    @classmethod
    def _validate_end_date_bounds(cls, v: Optional[date]) -> Optional[date]:
        return validate_project_date_bounds(v, "end_date")


class ProjectBase(BaseModel):
    name: constr(min_length=3, max_length=255, strip_whitespace=True) = Field(
        ..., description="Project name (3-255 characters)"
    )
    description: Optional[constr(max_length=5000, strip_whitespace=True)] = Field(
        None, description="Project description"
    )
    start_date: Optional[date] = Field(None, description="Planned start date")
    end_date: Optional[date] = Field(None, description="Planned end date")


class ProjectCreate(_ProjectDateValidationMixin, ProjectBase):
    """Payload for creating a project. PIC is always Admin/HR (current user)."""


class ProjectUpdate(_ProjectDateValidationMixin, BaseModel):
    name: Optional[constr(min_length=3, max_length=255, strip_whitespace=True)] = None
    description: Optional[constr(max_length=5000, strip_whitespace=True)] = None
    status: Optional[ProjectStatusLiteral] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class ProjectOut(ProjectBase):
    project_id: int = Field(..., gt=0)
    status: ProjectStatusLiteral
    is_active: bool
    person_in_charge_id: Optional[int] = Field(None, gt=0)
    person_in_charge_name: Optional[str] = None
    created_by: Optional[int] = Field(None, gt=0)
    created_at: ISTDateTime
    updated_at: Optional[ISTDateTime] = None

    # Denormalized counts
    member_count: Optional[int] = None
    task_count: Optional[int] = None

    model_config = {"from_attributes": True}


class ProjectStatusUpdate(BaseModel):
    """Schema for updating a project's workflow status and/or active flag."""
    is_active: Optional[bool] = None
    status: Optional[ProjectStatusLiteral] = None

    @model_validator(mode="after")
    def validate_at_least_one_field(self):
        if self.is_active is None and self.status is None:
            raise ValueError("Provide at least one of 'is_active' or 'status'")
        return self


class ProjectNotificationOut(BaseModel):
    notification_id: int = Field(..., gt=0)
    user_id: int = Field(..., gt=0)
    project_id: Optional[int] = Field(None, gt=0)
    notification_type: str
    title: constr(min_length=1, max_length=255)
    message: constr(min_length=1, max_length=1000)
    is_read: bool
    created_at: ISTDateTime

    model_config = {"from_attributes": True}

