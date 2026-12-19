import csv
from io import BytesIO, StringIO
from datetime import date, datetime
from typing import Literal, Optional
from html import escape
from app.db.models.expense import Expense

from fastapi.responses import StreamingResponse

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.styles import (
    getSampleStyleSheet,
    ParagraphStyle,
)
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)
from decimal import Decimal
from typing import Annotated
from app.db.models.notification import ExpenseNotification

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Path,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.dependencies import (
    get_current_user,
    get_tenant_scope,
    require_roles,
)
from app.enums import RoleEnum
from app.db.models.user import User

from app.schemas.expense_schema import (
    ExpenseCreate,
    ExpenseOut,
    ExpenseUpdate,
    ExpenseNotificationOut,
)

from app.crud.expense_crud import (
    EXPENSE_CATEGORIES,
    create_expense,
    get_expenses,
    get_expense,
    update_expense,
    delete_expense,
    approve_expense,
    reject_expense,
    pay_expense,
    get_expense_dashboard,
    get_expense_report_data,
)


router = APIRouter(
    prefix="/expenses",
    tags=["Expenses"],
)


class ExpenseReject(BaseModel):
    rejection_reason: str = Field(
        ...,
        min_length=1,
        max_length=1000,
    )


class ExpenseApprove(BaseModel):
    approved_amount: Decimal | None = Field(
        default=None,
        gt=0,
    )


class ExpensePayment(BaseModel):
    payment_mode: str = Field(
        ...,
        min_length=1,
        max_length=50,
    )
    payment_date: date
    transaction_reference: str | None = Field(
        default=None,
        max_length=150,
    )


def get_company_id(scope: dict) -> int:
    company_id = scope.get("company_id")

    if company_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Company scope is missing.",
        )

    return int(company_id)


def create_expense_notifications(
    db: Session,
    expense_id: int,
    company_id: int,
    creator_role: RoleEnum,
):
    if creator_role == RoleEnum.HR:
        recipient_roles = [RoleEnum.ADMIN]
    else:
        recipient_roles = [
            RoleEnum.ADMIN,
            RoleEnum.HR,
        ]

    recipients = (
        db.query(User)
        .filter(
            User.company_id == company_id,
            User.is_active.is_(True),
            User.role.in_(recipient_roles),
        )
        .all()
    )

    for recipient in recipients:

        # Check whether notification already exists
        existing_notification = (
            db.query(ExpenseNotification)
            .filter(
                ExpenseNotification.user_id == recipient.user_id,
                ExpenseNotification.expense_id == expense_id,
                ExpenseNotification.notification_type == "expense_created",
            )
            .first()
        )

        if existing_notification:
            continue

        notification = ExpenseNotification(
            user_id=recipient.user_id,
            expense_id=expense_id,
            notification_type="expense_created",
            title="New Expense Submitted",
            message=(
                f"Expense #{expense_id} has been submitted "
                f"and is awaiting approval."
            ),
        )

        db.add(notification)

    db.commit()


# GET LOGGED-IN USER'S EXPENSE NOTIFICATIONS
@router.get(
    "/notifications",
    response_model=list[ExpenseNotificationOut],
)
def get_expense_notifications(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    company_id = get_company_id(scope)

    notifications = (
        db.query(ExpenseNotification)
        .join(
            User,
            ExpenseNotification.user_id == User.user_id,
        )
        .filter(
            ExpenseNotification.user_id == current_user.user_id,
            User.company_id == company_id,
        )
        .order_by(ExpenseNotification.created_at.desc())
        .all()
    )

    return notifications


# MARK EXPENSE NOTIFICATION AS READ
@router.put(
    "/notifications/{notification_id}/read",
    response_model=ExpenseNotificationOut,
)
def mark_expense_notification_as_read(
    notification_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    company_id = get_company_id(scope)

    notification = (
        db.query(ExpenseNotification)
        .join(
            User,
            ExpenseNotification.user_id == User.user_id,
        )
        .filter(
            ExpenseNotification.notification_id == notification_id,
            ExpenseNotification.user_id == current_user.user_id,
            User.company_id == company_id,
        )
        .first()
    )

    if notification is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Notification not found.",
        )

    notification.is_read = True
    db.commit()
    db.refresh(notification)

    return notification


# FIXED EXPENSE CATEGORIES
@router.get("/categories")
def get_expense_categories(
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    return {
        "categories": EXPENSE_CATEGORIES
    }


# CREATE EXPENSE
@router.post(
    "/",
    response_model=ExpenseOut,
    status_code=status.HTTP_201_CREATED,
)
def create_expense_record(
    expense: Annotated[ExpenseCreate, Form()],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    if current_user.role == RoleEnum.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin is not allowed to create expenses.",
        )

    created = create_expense(
        db=db,
        company_id=get_company_id(scope),
        user_id=current_user.user_id,
        category=expense.category,
        sub_category=expense.sub_category,
        expense_date=expense.expense_date,
        amount=expense.amount,
        description=expense.description,
        vendor_id=expense.vendor_id,
        invoice_number=expense.invoice_number,
        invoice_date=expense.invoice_date,
        gst_number=expense.gst_number,
        gst_amount=expense.gst_amount,
        cost_center=expense.cost_center,
        project_name=expense.project_name,
        client_name=expense.client_name,
    )

    if created is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid category, sub-category, expense date, "
                "amount, or vendor for this company."
            ),
        )

    create_expense_notifications(
        db=db,
        expense_id=created.expense_id,
        company_id=get_company_id(scope),
        creator_role=current_user.role,
    )

    return created


# GET ALL EXPENSES - WITHOUT FILTERS AND PAGINATION
@router.get(
    "/",
    response_model=list[ExpenseOut],
)
def list_expenses(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    company_id = get_company_id(scope)

    if current_user.role in [RoleEnum.ADMIN, RoleEnum.HR]:
        return get_expenses(
            db=db,
            company_id=company_id,
        )

    return (
        db.query(Expense)
        .filter(
            Expense.company_id == company_id,
            Expense.user_id == current_user.user_id,
        )
        .all()
    )

# EXPENSE REPORT - PDF / CSV
@router.get("/report")
def export_expense_report(
    format: Literal["pdf", "csv"] = "pdf",
    status_filter: Optional[
        Literal["Pending", "Approved", "Rejected", "Paid", "Closed"]
    ] = None,
    month: Optional[int] = None,
    category: Optional[
    Literal[
        "Travel & Conveyance",
        "Food & Refreshments",
        "Office Supplies",
        "Stationery",
        "Electricity",
        "Internet & Telephone",
        "Rent & Maintenance",
        "Software / Subscription",
        "Employee Welfare",
        "Client Meeting",
        "Marketing",
        "Courier",
        "Repairs & Maintenance",
        "Miscellaneous",
    ]
] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(RoleEnum.ADMIN, RoleEnum.HR)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    company_id = get_company_id(scope)

    # Validate month
    if month is not None and not 1 <= month <= 12:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Month must be between 1 and 12.",
        )

    # Validate status
    valid_statuses = [
        "Pending",
        "Approved",
        "Rejected",
        "Paid",
        "Closed",
    ]

    if status_filter and status_filter not in valid_statuses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid expense status.",
        )

    # Validate category
    if category and category not in EXPENSE_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid expense category.",
        )

    # Get branch scope
    branch_id = scope.get("branch_id")

    expenses = get_expense_report_data(
        db=db,
        company_id=company_id,
        branch_id=branch_id,
        status_filter=status_filter,
        month=month,
        category=category,
    )

    def format_datetime(value):
        return (
            value.strftime("%Y-%m-%d %H:%M:%S")
            if value else ""
        )

    def format_date(value):
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        return ""

    def get_status(value):
        return (
            value.value
            if hasattr(value, "value")
            else str(value or "")
        )

    def get_amount(value):
        return str(value) if value is not None else ""

    headers = [
        "Expense ID",
        "Employee Name",
        "Category",
        "Sub Category",
        "Expense Date",
        "Description",
        "Amount",
        "Approved Amount",
        "Status",
        "Submitted At",
        "Approved At",
        "Rejection Reason",
    ]

    # ---------------- CSV EXPORT ----------------
    if format == "csv":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)

        for expense in expenses:
            writer.writerow([
                expense.expense_id,
                expense.user.name if expense.user else "",
                expense.category or "",
                expense.sub_category or "",
                format_date(expense.expense_date),
                expense.description or "",
                get_amount(expense.amount),
                get_amount(expense.approved_amount),
                get_status(expense.status),
                format_datetime(expense.created_at),
                format_datetime(expense.approved_at),
                expense.rejection_reason or "",
            ])

        output.seek(0)

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    'attachment; filename="EMS_Expenses_Report.csv"'
                )
            },
        )

    
    
    # ---------------- PDF EXPORT ----------------

    buffer = BytesIO()

    page_size = landscape(A4)
    page_width, page_height = page_size

    doc = SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        leftMargin=25,
        rightMargin=25,
        topMargin=25,
        bottomMargin=65,
    )

    styles = getSampleStyleSheet()
    elements = []

    # ---------------- STYLES ----------------

    title_style = ParagraphStyle(
        "ExpenseReportTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=16,
        leading=19,
        alignment=TA_CENTER,
        textColor=colors.black,
        spaceAfter=12,
    )

    meta_style = ParagraphStyle(
        "ExpenseReportMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=11,
        textColor=colors.black,
    )

    header_style = ParagraphStyle(
        "ExpenseTableHeader",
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
        "ExpenseTableCell",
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
        Paragraph("Expense Management Report", title_style)
    )

    # ---------------- REPORT PERIOD ----------------

    if month:
        period = f"Month: {month}"
    else:
        period = "All Time"

    # ---------------- TABLE COLUMN WIDTHS ----------------

    col_widths = [
        38, 65, 65, 65, 55, 90,
        45, 55, 48, 85, 85, 75,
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
            Paragraph("<b>Status</b>", meta_style),
            ":",
            Paragraph(escape(status_filter or "All"), meta_style),
        ],
        [
            Paragraph("<b>Category</b>", meta_style),
            ":",
            Paragraph(escape(category or "All"), meta_style),
        ],
        [
            Paragraph("<b>Generated On</b>", meta_style),
            ":",
            Paragraph(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), meta_style),
        ],
        [
            Paragraph("<b>Generated By</b>", meta_style),
            ":",
            Paragraph(escape(current_user.name or ""), meta_style),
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
        Paragraph(
            "Expense<br/>ID" if header == "Expense ID" else escape(header),
            header_style,
        )
        for header in headers
    ]]

    # ---------------- TABLE ROWS ----------------

    for expense in expenses:
        row = [
            expense.expense_id,
            expense.user.name if expense.user else "",
            expense.category or "",
            expense.sub_category or "",
            format_date(expense.expense_date),
            expense.description or "",
            get_amount(expense.amount),
            get_amount(expense.approved_amount),
            get_status(expense.status),
            format_datetime(expense.created_at),
            format_datetime(expense.approved_at),
            expense.rejection_reason or "",
        ]

        data.append([
            Paragraph(
                escape(str(value)) if value is not None else "",
                cell_style,
            )
            for value in row
        ])

    # ---------------- EXPENSE TABLE ----------------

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
        ("ALIGN", (4, 0), (4, -1), "CENTER"),
        ("ALIGN", (6, 0), (8, -1), "CENTER"),
        ("ALIGN", (9, 0), (10, -1), "CENTER"),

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

    def add_footer(canvas, doc_obj):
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

        page_num_width = canvas.stringWidth(
            page_text,
            "Helvetica-Bold",
            footer_font_size,
        )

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
        onFirstPage=add_footer,
        onLaterPages=add_footer,
    )

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                'attachment; filename="EMS_Expenses_Report.pdf"'
            )
        },
    )


# EXPENSE DASHBOARD
@router.get("/dashboard")
def expense_dashboard(
    db: Session = Depends(get_db),
    current_user: User = Depends(
         require_roles(RoleEnum.ADMIN, RoleEnum.HR)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    return get_expense_dashboard(
        db=db,
        company_id=get_company_id(scope),
    )


# GET EXPENSE BY ID
@router.get(
    "/{expense_id}",
    response_model=ExpenseOut,
)
def get_expense_record(
    expense_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(RoleEnum.ADMIN, RoleEnum.HR)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    expense = get_expense(       
        db=db,
        expense_id=expense_id,
        company_id=get_company_id(scope),
    )

    if expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    return expense

# UPDATE PENDING EXPENSE
@router.put(
    "/{expense_id}",
    response_model=ExpenseOut,
)
def update_expense_record(
    expense: ExpenseUpdate,
    expense_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    # Admin is not allowed to edit expenses
    if current_user.role == RoleEnum.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin is not allowed to edit expenses.",
        )

    update_data = expense.model_dump(exclude_unset=True)

    if not update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one field must be provided for update.",
        )

    company_id = get_company_id(scope)

    existing_expense = get_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
    )

    if existing_expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    # Allow users to edit only their own expenses
    if existing_expense.user_id != current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not allowed to edit another user's expense.",
        )

    # Validate effective expense and invoice dates
    effective_expense_date = update_data.get(
        "expense_date",
        existing_expense.expense_date,
    )

    effective_invoice_date = update_data.get(
        "invoice_date",
        existing_expense.invoice_date,
    )

    if (
        effective_invoice_date is not None
        and effective_expense_date is not None
        and effective_invoice_date > effective_expense_date.date()
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Invoice date cannot be later than expense date. "
                "Future dates are not allowed."
            ),
        )

    updated = update_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
        **update_data,
    )

    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Expense not found, invalid category/sub-category "
                "or vendor, or expense is not Pending."
            ),
        )

    return updated

# DELETE PENDING EXPENSE
@router.delete(
    "/{expense_id}",
    status_code=status.HTTP_200_OK,
)
def delete_expense_record(
    expense_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    scope: dict = Depends(get_tenant_scope),
):
    # Admin is not allowed to delete expenses
    if current_user.role == RoleEnum.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin is not allowed to delete expenses.",
        )

    company_id = get_company_id(scope)

    # Get existing expense
    existing_expense = get_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
    )

    if existing_expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    # Allow users to delete only their own expenses
    if existing_expense.user_id != current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not allowed to delete another user's expense.",
        )

    result = delete_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
    )

    if result == "not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    if result == "not_pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only Pending expenses can be deleted.",
        )

    return {
        "message": "Expense deleted successfully."
    }


# APPROVE EXPENSE
@router.post(
    "/{expense_id}/approve",
    response_model=ExpenseOut,
)
def approve_expense_record(
    expense_id: int = Path(..., gt=0),
    approval: ExpenseApprove | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(RoleEnum.ADMIN, RoleEnum.HR)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    company_id = get_company_id(scope)

    existing_expense = get_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
    )

    if existing_expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    # HR cannot approve expenses created by HR users
    if (
        existing_expense.user.role == RoleEnum.HR
        and current_user.role != RoleEnum.ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Admin can approve HR expenses.",
        )

    if existing_expense.status != "Pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only Pending expenses can be approved.",
        )

    if not existing_expense.documents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Approval cannot proceed until the required "
                "supporting document is attached."
            ),
        )

    expense = approve_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
        approved_by=current_user.user_id,
        approved_amount=(
            approval.approved_amount
            if approval is not None
            else None
        ),
    )

    if expense is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid approved amount. It must be greater "
                "than zero and cannot exceed the expense amount."
            ),
        )

    db.add(
        ExpenseNotification(
            user_id=existing_expense.user_id,
            expense_id=existing_expense.expense_id,
            notification_type="expense_approved",
            title="Expense Approved",
            message=f"Your expense #{existing_expense.expense_id} has been approved.",
        )
    )
    db.commit()

    return expense


# REJECT EXPENSE
@router.post(
    "/{expense_id}/reject",
    response_model=ExpenseOut,
)
def reject_expense_record(
    rejection: ExpenseReject,
    expense_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(RoleEnum.ADMIN, RoleEnum.HR)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    reason = rejection.rejection_reason.strip()

    if not reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Rejection reason cannot be empty.",
        )

    company_id = get_company_id(scope)

    existing_expense = get_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
    )

    if existing_expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found.",
        )

    # HR cannot reject expenses created by HR users
    if (
        existing_expense.user.role == RoleEnum.HR
        and current_user.role != RoleEnum.ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Admin can reject HR expenses.",
        )

    if existing_expense.status != "Pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only Pending expenses can be rejected.",
        )

    if not existing_expense.documents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Rejection cannot proceed until the required "
                "supporting document is attached."
            ),
        )

    expense = reject_expense(
        db=db,
        expense_id=expense_id,
        company_id=company_id,
        rejection_reason=reason,
    )

    if expense is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to reject expense.",
        )

    db.add(
        ExpenseNotification(
            user_id=existing_expense.user_id,
            expense_id=existing_expense.expense_id,
            notification_type="expense_rejected",
            title="Expense Rejected",
            message=(
                f"Your expense #{existing_expense.expense_id} "
                f"has been rejected. Reason: {reason}"
            ),
        )
    )
    db.commit()

    return expense

# PAY APPROVED EXPENSE
@router.post(
    "/{expense_id}/pay",
    response_model=ExpenseOut,
)
def pay_expense_record(
    payment: ExpensePayment,
    expense_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_roles(RoleEnum.ADMIN)
    ),
    scope: dict = Depends(get_tenant_scope),
):
    payment_mode = payment.payment_mode.strip()

    if not payment_mode:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Payment mode cannot be empty.",
        )

    expense = pay_expense(
        db=db,
        expense_id=expense_id,
        company_id=get_company_id(scope),
        payment_mode=payment_mode,
        payment_date=payment.payment_date,
        transaction_reference=payment.transaction_reference,
        paid_by=current_user.user_id,
    )

    if expense is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Expense not found or only Approved "
                "expenses can be paid."
            ),
        )

    return expense
