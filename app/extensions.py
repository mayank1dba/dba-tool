"""
Flask extensions, instantiated here (not in app/__init__.py) to avoid
circular imports. Models and routes import `db` from this module.
"""

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
