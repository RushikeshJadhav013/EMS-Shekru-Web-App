
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
    UploadFile,
    File,
    Form,
    Request,
)
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session, aliased
from sqlalchemy import or_
from typing import List, Optional
from datetime import datetime
from pathlib import Path
from pydantic import BaseModel
import uuid

from app.db.database import get_db
from app.db.models.task import Task, TaskHistory
from app.db.models.task_comment import TaskComment
from app.db.models.user import User
from app.db.models.project_member import ProjectMember
from app.enums import RoleEnum
from app.dependencies import get_current_user, get_tenant_scope
from app.utils.department_utils import department_tokens_lower
from app.utils.team_lead_scope import team_lead_can_view_task


router = APIRouter(prefix="/tasks", tags=["Task Comments"])


# ---------------------------------------------------------
# STORAGE CONFIGURATION
# ---------------------------------------------------------

UPLOAD_DIR = Path("uploads/task_comments")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

LEGACY_UPLOAD_DIR = Path("static/task_comments")

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}

MAX_FILE_SIZE = 5 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024


# ---------------------------------------------------------
# SCHEMAS
# ---------------------------------------------------------

class TaskCommentOut(BaseModel):
    id: int
    task_id: int
    user_id: int
    user_name: str
    user_role: str
    comment: Optional[str] = None
    file_url: Optional[str] = None
    file_name: Optional[str] = None
    file_type: Optional[str] = None
    file_size: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


# ---------------------------------------------------------
# TASK ACCESS HELPERS
# ---------------------------------------------------------

def _task_in_scope_query(db: Session, scope: dict):
    query = db.query(Task).filter(
        Task.company_id == int(scope["company_id"])
    )

    branch_id = scope.get("branch_id")

    if branch_id is not None:
        creator = aliased(User)
        assignee = aliased(User)

        query = (
            query.outerjoin(
                creator,
                Task.assigned_by == creator.user_id
            )
            .outerjoin(
                assignee,
                Task.assigned_to == assignee.user_id
            )
            .filter(
                or_(
                    creator.branch_id == int(branch_id),
                    assignee.branch_id == int(branch_id),
                )
            )
        )

    return query


def _check_task_access(
    db: Session,
    task: Task,
    current_user: User,
    scope: dict,
):
    user_id = current_user.user_id
    role = current_user.role

    # 1. ADMIN access
    # Company and branch scope is validated by get_tenant_scope.
    if role == RoleEnum.ADMIN:
        return

    # 2. Direct task participants
    if (
        task.assigned_by == user_id
        or task.assigned_to == user_id
        or task.last_passed_by == user_id
        or task.last_passed_to == user_id
    ):
        return

    # 3. Previous task participants
    participated = (
        db.query(TaskHistory)
        .filter(
            TaskHistory.task_id == task.task_id,
            TaskHistory.user_id == user_id,
        )
        .first()
    )

    if participated:
        return

    # 4. HR visibility
    if role == RoleEnum.HR:
        creator = task.assigned_by_user
        assignee = task.assigned_to_user

        restricted = (
            creator is not None
            and assignee is not None
            and creator.role == RoleEnum.ADMIN
            and assignee.role == RoleEnum.HR
            and task.assigned_to != user_id
        )

        if restricted:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this task",
            )

        return

    # 5. MANAGER visibility
    if role == RoleEnum.MANAGER:
        manager_tokens = set(
            department_tokens_lower(
                getattr(current_user, "department", None)
            )
        )

        if not manager_tokens:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this task",
            )

        for participant in (
            task.assigned_by_user,
            task.assigned_to_user,
        ):
            if participant and participant.department:
                participant_tokens = set(
                    department_tokens_lower(participant.department)
                )

                if manager_tokens.intersection(participant_tokens):
                    return

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this task",
        )

    # 6. TEAM_LEAD visibility
    if role == RoleEnum.TEAM_LEAD:

        if task.project_id is not None:
            membership = (
                db.query(ProjectMember)
                .filter(
                    ProjectMember.project_id == task.project_id,
                    ProjectMember.user_id == user_id,
                    ProjectMember.is_active.is_(True),
                )
                .first()
            )

            if not membership:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not a member of this project",
                )

        allowed = team_lead_can_view_task(
            db,
            current_user,
            task,
            company_id=int(scope["company_id"]),
            branch_id=scope.get("branch_id"),
        )

        if allowed:
            return

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only access tasks for employees in your project team",
        )

    # 7. EMPLOYEE and other roles
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You don't have access to this task",
    )


def _get_task_or_404(db: Session, task_id: int, scope: dict):
    task = (
        _task_in_scope_query(db, scope)
        .filter(Task.task_id == task_id)
        .first()
    )

    if not task:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found"
        )

    return task


# ---------------------------------------------------------
# FILE VALIDATION AND STORAGE
# ---------------------------------------------------------

def _validate_image_signature(header: bytes, extension: str):
    if extension in {".jpg", ".jpeg"}:
        return header.startswith(b"\xff\xd8\xff")

    if extension == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")

    if extension == ".webp":
        return (
            len(header) >= 12
            and header[:4] == b"RIFF"
            and header[8:12] == b"WEBP"
        )

    return False


async def _save_uploaded_image(
    upload: UploadFile,
    task_id: int,
    company_id: int,
    user_id: int,
):
    if not upload.filename:
        raise HTTPException(
            status_code=400,
            detail="Invalid file name"
        )

    original_name = Path(upload.filename).name
    extension = Path(original_name).suffix.lower()

    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image format: {extension}"
        )

    if upload.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Only JPG, JPEG, PNG and WEBP images are allowed"
        )

    task_folder = (
        UPLOAD_DIR
        / str(company_id)
        / str(task_id)
    )
    task_folder.mkdir(parents=True, exist_ok=True)

    unique_filename = f"{uuid.uuid4().hex}{extension}"
    file_path = task_folder / unique_filename

    total_size = 0
    first_bytes = b""

    try:
        with file_path.open("wb") as output:
            while True:
                chunk = await upload.read(CHUNK_SIZE)

                if not chunk:
                    break

                total_size += len(chunk)

                if total_size > MAX_FILE_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail=f"{original_name} exceeds the 5 MB limit"
                    )

                if len(first_bytes) < 12:
                    first_bytes += chunk[:12 - len(first_bytes)]

                output.write(chunk)

        if total_size == 0:
            raise HTTPException(
                status_code=400,
                detail="Empty files are not allowed"
            )

        if not _validate_image_signature(first_bytes, extension):
            raise HTTPException(
                status_code=400,
                detail=f"{original_name} is not a valid image"
            )

        return {
            "stored_name": unique_filename,
            "file_name": original_name,
            "file_type": upload.content_type,
            "file_size": total_size,
            "file_path": file_path,
        }

    except Exception:
        if file_path.exists():
            file_path.unlink()
        raise

    finally:
        await upload.close()


def _get_attachment_path(comment: TaskComment, task: Task):
    if not comment.file_url:
        return None

    if comment.file_url.startswith("/static/task_comments/"):
        filename = Path(comment.file_url).name

        if not filename:
            return None

        return LEGACY_UPLOAD_DIR / filename

    filename = Path(comment.file_url).name

    if not filename:
        return None

    return (
        UPLOAD_DIR
        / str(task.company_id)
        / str(task.task_id)
        / filename
    )


def _comment_response(
    comment: TaskComment,
    user: Optional[User],
    request: Request,
):
    file_url = None

    if comment.file_url:
        base_path = request.url.path.rstrip("/")

        if not base_path.endswith("/comments"):
            base_path = base_path.rsplit("/", 1)[0]

        file_url = f"{base_path}/{comment.id}/file"

    return TaskCommentOut(
        id=comment.id,
        task_id=comment.task_id,
        user_id=comment.user_id,
        user_name=user.name if user else "Unknown User",
        user_role=(
            user.role.value
            if user and hasattr(user.role, "value")
            else str(user.role) if user else "Unknown"
        ),
        comment=comment.comment,
        file_url=file_url,
        file_name=comment.file_name,
        file_type=comment.file_type,
        file_size=comment.file_size,
        created_at=comment.created_at,
        updated_at=comment.updated_at,
    )


# ---------------------------------------------------------
# GET TASK COMMENTS
# ---------------------------------------------------------

@router.get(
    "/{task_id}/comments",
    response_model=List[TaskCommentOut]
)
def get_task_comments(
    task_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    comments = (
        db.query(TaskComment)
        .filter(TaskComment.task_id == task_id)
        .order_by(TaskComment.created_at.asc())
        .all()
    )

    result = []

    for comment in comments:
        user = (
            db.query(User)
            .filter(User.user_id == comment.user_id)
            .first()
        )

        result.append(
            _comment_response(comment, user, request)
        )

    return result


# ---------------------------------------------------------
# CREATE COMMENT AND MULTIPLE IMAGE ATTACHMENTS
# ---------------------------------------------------------

@router.post(
    "/{task_id}/comments",
    response_model=List[TaskCommentOut],
    status_code=status.HTTP_201_CREATED
)
async def create_task_comment(
    task_id: int,
    request: Request,
    comment: Optional[str] = Form(None),
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    uploaded_files = list(files or [])

    if file:
        uploaded_files.append(file)

    clean_comment = comment.strip() if comment else None

    if not clean_comment and not uploaded_files:
        raise HTTPException(
            status_code=400,
            detail="Either comment text or at least one image is required"
        )

    saved_files = []
    created_comments = []

    try:
        for upload in uploaded_files:
            saved = await _save_uploaded_image(
                upload=upload,
                task_id=task_id,
                company_id=task.company_id,
                user_id=current_user.user_id,
            )

            saved_files.append(saved)

        if not saved_files:
            new_comment = TaskComment(
                task_id=task_id,
                user_id=current_user.user_id,
                comment=clean_comment,
            )

            db.add(new_comment)
            created_comments.append(new_comment)

        else:
            for index, saved in enumerate(saved_files):
                new_comment = TaskComment(
                    task_id=task_id,
                    user_id=current_user.user_id,
                    comment=clean_comment if index == 0 else None,
                    file_url=saved["stored_name"],
                    file_name=saved["file_name"],
                    file_type=saved["file_type"],
                    file_size=saved["file_size"],
                )

                db.add(new_comment)
                created_comments.append(new_comment)

        db.commit()

        for item in created_comments:
            db.refresh(item)

        return [
            _comment_response(item, current_user, request)
            for item in created_comments
        ]

    except Exception:
        db.rollback()

        for saved in saved_files:
            path = saved["file_path"]

            if path.exists():
                path.unlink()

        raise


# ---------------------------------------------------------
# AUTHENTICATED IMAGE PREVIEW / DOWNLOAD
# ---------------------------------------------------------

@router.get(
    "/{task_id}/comments/{comment_id}/file"
)
def get_task_comment_file(
    task_id: int,
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    attachment = (
        db.query(TaskComment)
        .filter(
            TaskComment.id == comment_id,
            TaskComment.task_id == task_id,
        )
        .first()
    )

    if not attachment or not attachment.file_url:
        raise HTTPException(
            status_code=404,
            detail="Attachment not found"
        )

    file_path = _get_attachment_path(attachment, task)

    if not file_path or not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Attachment file not found on server"
        )

    return FileResponse(
        path=str(file_path),
        media_type=attachment.file_type or "application/octet-stream",
        filename=attachment.file_name or file_path.name,
        content_disposition_type="inline",
    )


# ---------------------------------------------------------
# UPDATE COMMENT AND REPLACE IMAGE
# ---------------------------------------------------------

@router.put(
    "/{task_id}/comments/{comment_id}",
    response_model=TaskCommentOut
)
async def update_task_comment(
    task_id: int,
    comment_id: int,
    request: Request,
    comment: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    attachment = (
        db.query(TaskComment)
        .filter(
            TaskComment.id == comment_id,
            TaskComment.task_id == task_id,
        )
        .first()
    )

    if not attachment:
        raise HTTPException(
            status_code=404,
            detail="Comment not found"
        )

    if attachment.user_id != current_user.user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only edit your own comments"
        )

    if comment is None and file is None:
        raise HTTPException(
            status_code=400,
            detail="Provide comment text or a new image to update"
        )

    new_file = None
    old_file_path = None

    try:
        if file is not None:
            new_file = await _save_uploaded_image(
                upload=file,
                task_id=task_id,
                company_id=task.company_id,
                user_id=current_user.user_id,
            )

            old_file_path = _get_attachment_path(
                attachment,
                task
            )

            attachment.file_url = new_file["stored_name"]
            attachment.file_name = new_file["file_name"]
            attachment.file_type = new_file["file_type"]
            attachment.file_size = new_file["file_size"]

        if comment is not None:
            attachment.comment = comment.strip() or None

        db.commit()
        db.refresh(attachment)

    except Exception:
        db.rollback()

        if new_file and new_file["file_path"].exists():
            new_file["file_path"].unlink()

        raise

    if (
        new_file
        and old_file_path
        and old_file_path.is_file()
        and old_file_path != new_file["file_path"]
    ):
        try:
            old_file_path.unlink()
        except OSError:
            pass

    return _comment_response(
        attachment,
        current_user,
        request
    )


# ---------------------------------------------------------
# DELETE COMMENT AND PHYSICAL ATTACHMENT
# ---------------------------------------------------------

@router.delete(
    "/{task_id}/comments/{comment_id}",
    status_code=status.HTTP_204_NO_CONTENT
)
def delete_task_comment(
    task_id: int,
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    attachment = (
        db.query(TaskComment)
        .filter(
            TaskComment.id == comment_id,
            TaskComment.task_id == task_id,
        )
        .first()
    )

    if not attachment:
        raise HTTPException(
            status_code=404,
            detail="Comment not found"
        )

    if attachment.user_id != current_user.user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only delete your own comments"
        )

    file_path = _get_attachment_path(attachment, task)

    db.delete(attachment)
    db.commit()

    if file_path and file_path.is_file():
        try:
            file_path.unlink()
        except OSError:
            pass

    return None
