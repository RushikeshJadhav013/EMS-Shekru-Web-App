from datetime import datetime
from app.utils.timezone import ISTDateTime
from pydantic import BaseModel


class CompanyAdminAssignmentBase(BaseModel):
    admin_user_id: int


class CompanyAdminAssignmentCreate(CompanyAdminAssignmentBase):
    pass


class CompanyAdminAssignmentOut(BaseModel):
    assignment_id: int
    admin_user_id: int
    company_id: int
    is_active: bool
    created_at: ISTDateTime | None = None
    created_by: int | None = None
    updated_at: ISTDateTime | None = None
    updated_by: int | None = None

    class Config:
        from_attributes = True
