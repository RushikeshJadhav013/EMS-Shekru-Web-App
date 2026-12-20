
from pathlib import Path
from typing import List
import uuid
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File,
    Form,
    Request,
    status,
)
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models.task import Task
from app.db.models.task_attachment import TaskAttachment
from app.db.models.user import User
from app.dependencies import get_current_user, get_tenant_scope
from app.enums import RoleEnum

from app.routes.task_comment_routes import (
    _get_task_or_404,
    _check_task_access,
)


router = APIRouter(
    prefix="/tasks",
    tags=["Task Attachments"],
)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

UPLOAD_DIR = Path("uploads/task_attachments")

MAX_FILES = 15
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_TOTAL_SIZE = MAX_FILES * MAX_FILE_SIZE
CHUNK_SIZE = 1024 * 1024

ALLOWED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".txt",
}

ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/csv",
    "text/plain",
    "application/octet-stream",
}


# --------------------------------------------------
# RESPONSE FORMAT
# --------------------------------------------------

def _attachment_response(
    item: TaskAttachment,
    request: Request,
):
    base_path = request.url.path.rstrip("/")

    return {
        "id": item.id,
        "task_id": item.task_id,
        "company_id": item.company_id,
        "uploaded_by": item.uploaded_by,
        "file_name": item.file_name,
        "file_type": item.file_type,
        "file_size": item.file_size,
        "created_at": item.created_at,
        "file_url": f"{base_path}/{item.id}/file",
    }


# --------------------------------------------------
# SAVE FILE
# --------------------------------------------------

async def _save_file(
    upload: UploadFile,
    task: Task,
    current_user: User,
):
    if not upload.filename:
        raise HTTPException(
            status_code=400,
            detail="File name is required",
        )

    original_name = Path(upload.filename).name
    extension = Path(original_name).suffix.lower()

    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format: {extension}",
        )

    content_type = (
        upload.content_type or "application/octet-stream"
    ).lower()

    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported content type: {content_type}",
        )

    folder = (
        UPLOAD_DIR
        / str(task.company_id)
        / str(task.task_id)
    )

    folder.mkdir(parents=True, exist_ok=True)

    stored_name = f"{uuid.uuid4().hex}{extension}"
    file_path = folder / stored_name

    total_size = 0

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
                        detail=f"{original_name} exceeds 5 MB limit",
                    )

                output.write(chunk)

        if total_size == 0:
            raise HTTPException(
                status_code=400,
                detail=f"{original_name} is empty",
            )

        return {
            "file_name": original_name,
            "stored_name": stored_name,
            "file_path": str(file_path),
            "file_type": content_type,
            "file_size": total_size,
        }

    except Exception:
        if file_path.exists():
            file_path.unlink()

        raise

    finally:
        await upload.close()


# --------------------------------------------------
# UPLOAD MULTIPLE TASK ATTACHMENTS
# --------------------------------------------------

@router.post(
    "/{task_id}/attachments",
    status_code=status.HTTP_201_CREATED,
)
async def upload_task_attachments(
    task_id: int,
    request: Request,
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(
        db,
        task,
        current_user,
        scope,
    )

    if not files:
        raise HTTPException(
            status_code=400,
            detail="At least one file is required",
        )

    if len(files) > MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {MAX_FILES} files allowed per request",
        )

    saved_files = []
    created_records = []

    try:
        # Save all files first
        for upload in files:
            saved = await _save_file(
                upload=upload,
                task=task,
                current_user=current_user,
            )

            saved_files.append(saved)

        # Create database records
        for saved in saved_files:
            attachment = TaskAttachment(
                task_id=task.task_id,
                company_id=task.company_id,
                uploaded_by=current_user.user_id,
                file_name=saved["file_name"],
                stored_name=saved["stored_name"],
                file_path=saved["file_path"],
                file_type=saved["file_type"],
                file_size=saved["file_size"],
            )

            db.add(attachment)
            created_records.append(attachment)

        db.commit()

        for item in created_records:
            db.refresh(item)

        return {
            "message": "Task attachments uploaded successfully",
            "total_uploaded": len(created_records),
            "attachments": [
                _attachment_response(item, request)
                for item in created_records
            ],
        }

    except Exception:
        db.rollback()

        # Remove already saved files if upload/database operation fails
        for saved in saved_files:
            path = Path(saved["file_path"])

            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass

        raise

    finally:
        # Close every upload, including files not yet processed
        for upload in files:
            try:
                await upload.close()
            except Exception:
                pass


# --------------------------------------------------
# GET TASK ATTACHMENTS
# --------------------------------------------------

@router.get("/{task_id}/attachments")
def get_task_attachments(
    task_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(
        db,
        task,
        current_user,
        scope,
    )

    attachments = (
        db.query(TaskAttachment)
        .filter(
            TaskAttachment.task_id == task_id,
            TaskAttachment.company_id == int(scope["company_id"]),
        )
        .order_by(TaskAttachment.created_at.desc())
        .all()
    )

    return {
        "task_id": task_id,
        "total": len(attachments),
        "attachments": [
            _attachment_response(item, request)
            for item in attachments
        ],
    }


# --------------------------------------------------
# DOWNLOAD / PREVIEW ATTACHMENT
# --------------------------------------------------

@router.get(
    "/{task_id}/attachments/{attachment_id}/file"
)
def get_task_attachment_file(
    task_id: int,
    attachment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(
        db,
        task,
        current_user,
        scope,
    )

    attachment = (
        db.query(TaskAttachment)
        .filter(
            TaskAttachment.id == attachment_id,
            TaskAttachment.task_id == task_id,
            TaskAttachment.company_id == int(scope["company_id"]),
        )
        .first()
    )

    if not attachment:
        raise HTTPException(
            status_code=404,
            detail="Attachment not found",
        )

    file_path = Path(attachment.file_path)

    if not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Attachment file not found on server",
        )

    content_type = (
        attachment.file_type or "application/octet-stream"
    )

    inline_types = {
        "image/jpeg",
        "image/png",
        "image/webp",
        "application/pdf",
    }

    return FileResponse(
        path=str(file_path),
        media_type=content_type,
        filename=attachment.file_name,
        content_disposition_type=(
            "inline"
            if content_type in inline_types
            else "attachment"
        ),
    )


# --------------------------------------------------
# UPDATE TASK ATTACHMENTS
# KEEP EXISTING + DELETE SELECTED + ADD NEW
# --------------------------------------------------


@router.put("/{task_id}/attachments")
async def update_task_attachments(
    task_id: int,
    request: Request,
    keep_attachment_ids: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(db, task, current_user, scope)

    try:
        keep_ids_list = [
            int(value.strip())
            for value in keep_attachment_ids.split(",")
            if value.strip()
        ]

        if len(keep_ids_list) != len(set(keep_ids_list)):
            raise HTTPException(
                status_code=400,
                detail="Duplicate attachment IDs are not allowed",
            )

        keep_ids = set(keep_ids_list)

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid attachment IDs. Use comma-separated integer IDs.",
        )

    existing_attachments = (
        db.query(TaskAttachment)
        .filter(
            TaskAttachment.task_id == task_id,
            TaskAttachment.company_id == int(scope["company_id"]),
        )
        .with_for_update()
        .all()
    )

    existing_by_id = {
        item.id: item for item in existing_attachments
    }

    invalid_ids = keep_ids - set(existing_by_id)

    if invalid_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid attachment IDs: {sorted(invalid_ids)}",
        )

    attachments_to_delete = [
        item
        for item in existing_attachments
        if item.id not in keep_ids
    ]

    # Validate permission before deleting any existing attachment
    for attachment in attachments_to_delete:
        if (
            current_user.role != RoleEnum.ADMIN
            and attachment.uploaded_by != current_user.user_id
            and task.assigned_by != current_user.user_id
        ):
            raise HTTPException(
                status_code=403,
                detail="You cannot delete one or more existing attachments",
            )

    if len(files) > MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {MAX_FILES} new files allowed",
        )

    if len(keep_ids) + len(files) > MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {MAX_FILES} attachments allowed per task",
        )

    saved_files = []
    created_records = []
    committed = False

    old_file_paths = [
        Path(item.file_path)
        for item in attachments_to_delete
    ]

    try:
        # Save new files first
        for upload in files:
            saved = await _save_file(
                upload=upload,
                task=task,
                current_user=current_user,
            )
            saved_files.append(saved)

        # Delete selected existing database records
        for attachment in attachments_to_delete:
            db.delete(attachment)

        # Add new attachment records
        for saved in saved_files:
            attachment = TaskAttachment(
                task_id=task.task_id,
                company_id=task.company_id,
                uploaded_by=current_user.user_id,
                file_name=saved["file_name"],
                stored_name=saved["stored_name"],
                file_path=saved["file_path"],
                file_type=saved["file_type"],
                file_size=saved["file_size"],
            )

            db.add(attachment)
            created_records.append(attachment)

        db.commit()
        committed = True

    except Exception:
        if not committed:
            db.rollback()

            # Remove new files only when DB transaction failed
            for saved in saved_files:
                path = Path(saved["file_path"])

                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass

        raise

    finally:
        for upload in files:
            try:
                await upload.close()
            except Exception:
                pass

    # Delete old physical files after successful DB commit
    for path in old_file_paths:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass

    final_attachments = (
        db.query(TaskAttachment)
        .filter(
            TaskAttachment.task_id == task_id,
            TaskAttachment.company_id == int(scope["company_id"]),
        )
        .order_by(TaskAttachment.created_at.desc())
        .all()
    )

    return {
        "message": "Task attachments updated successfully",
        "total": len(final_attachments),
        "deleted": len(attachments_to_delete),
        "added": len(created_records),
        "attachments": [
            _attachment_response(item, request)
            for item in final_attachments
        ],
    }


# --------------------------------------------------
# DELETE TASK ATTACHMENT
# --------------------------------------------------

@router.delete(
    "/{task_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_task_attachment(
    task_id: int,
    attachment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    task = _get_task_or_404(db, task_id, scope)

    _check_task_access(
        db,
        task,
        current_user,
        scope,
    )

    attachment = (
        db.query(TaskAttachment)
        .filter(
            TaskAttachment.id == attachment_id,
            TaskAttachment.task_id == task_id,
            TaskAttachment.company_id == int(scope["company_id"]),
        )
        .first()
    )

    if not attachment:
        raise HTTPException(
            status_code=404,
            detail="Attachment not found",
        )

    # Only uploader, task creator or Admin can delete
    if (
        current_user.role != RoleEnum.ADMIN
        and attachment.uploaded_by != current_user.user_id
        and task.assigned_by != current_user.user_id
    ):
        raise HTTPException(
            status_code=403,
            detail="You cannot delete this attachment",
        )

    file_path = Path(attachment.file_path)

    db.delete(attachment)
    db.commit()

    if file_path.is_file():
        try:
            file_path.unlink()
        except OSError:
            pass

    return None
