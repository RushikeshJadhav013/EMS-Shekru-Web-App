# Cron (production server only, 5th of each month, e.g. 09:00 IST):
# 0 9 5 * * cd /path/to/Backend && ENV_FILE=.env.production ENVIRONMENT=production python -m app.jobs.send_monthly_performance_reports
