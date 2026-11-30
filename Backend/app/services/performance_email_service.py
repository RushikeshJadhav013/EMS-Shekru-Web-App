"""Email previous-month performance report PDFs. SMTP runs in production only."""
import io
import logging
import smtplib
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from app.core.config import settings

logger = logging.getLogger(__name__)

try:
    from app.config.company_config import COMPANY_NAME
except ImportError:
    COMPANY_NAME = "Shekru Labs India Pvt Ltd"

_MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _month_name(month: int) -> str:
    return _MONTHS[month - 1] if 1 <= month <= 12 else ""


def _validate_smtp_config() -> bool:
    return all([
        settings.SMTP_HOST,
        settings.SMTP_USERNAME,
        settings.SMTP_PASSWORD,
        settings.SMTP_FROM_EMAIL,
    ])


def send_performance_report_email(
    to_email: str,
    employee_name: str,
    month: int,
    year: int,
    pdf_buffer: io.BytesIO,
) -> bool:
    """
    Send one employee's performance report PDF.

    Production: SMTP.
    Local / testing: log only, never open SMTP.
    """
    month_name = _month_name(month)
    safe_name = (employee_name or "employee").replace(" ", "_")
    filename = f"Performance_Report_{month_name}_{year}_{safe_name}.pdf"

    if not settings.is_production:
        logger.info(
            "[%s] Performance report email would be sent to %s (%s %s)",
            settings.ENVIRONMENT.upper(),
            to_email,
            month_name,
            year,
        )
        print(f"\n📧 [{settings.ENVIRONMENT.upper()}] PERFORMANCE REPORT EMAIL (dry run)")
        print(f"To: {to_email}")
        print(f"Employee: {employee_name}")
        print(f"Period: {month_name} {year}")
        print(f"Attachment: {filename}")
        print("=" * 50)
        return True

    if not _validate_smtp_config():
        logger.error("SMTP settings not configured for production")
        return False

    try:
        msg = MIMEMultipart()
        msg["From"] = settings.SMTP_FROM_EMAIL
        msg["To"] = to_email
        msg["Subject"] = f"Performance Report - {month_name} {year} | {COMPANY_NAME}"
        msg.attach(MIMEText(_email_body(employee_name, month_name, year), "html"))

        pdf_buffer.seek(0)
        attachment = MIMEApplication(pdf_buffer.read(), _subtype="pdf")
        attachment.add_header("Content-Disposition", "attachment", filename=filename)
        msg.attach(attachment)

        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT) as server:
            server.starttls()
            server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            server.send_message(msg)

        logger.info("Performance report email sent to %s", to_email)
        return True
    except Exception as exc:
        logger.error("Failed to send performance report email to %s: %s", to_email, exc)
        return False


def _email_body(employee_name: str, month_name: str, year: int) -> str:
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Performance Report</title>
        <style>
            body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
            .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
            .header {{ background: #1e40af; color: white; padding: 20px; text-align: center; }}
            .content {{ padding: 20px; background: #f9f9f9; }}
            .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>{COMPANY_NAME}</h1>
                <p>Performance Report - {month_name} {year}</p>
            </div>
            <div class="content">
                <h2>Dear {employee_name},</h2>
                <p>Please find attached your individual performance report for
                <strong>{month_name} {year}</strong>.</p>
                <p>If you have questions about this report, please contact HR.</p>
                <p>Best regards,<br>HR Department<br>{COMPANY_NAME}</p>
            </div>
            <div class="footer">
                <p>This is an automated email. Please do not reply directly to this email.</p>
                <p>© {datetime.now().year} {COMPANY_NAME}. All rights reserved.</p>
            </div>
        </div>
    </body>
    </html>
    """
