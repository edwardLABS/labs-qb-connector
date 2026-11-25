"""Entry point when hosted. Start with:
    gunicorn --bind=0.0.0.0:8000 --workers 1 --threads 8 --timeout 180 app:app
One worker keeps writes to QuickBooks in order; threads handle several users at once.
"""
from connector.server import create_app

app = create_app()
