"""Boosty integration implemented inside the existing donations feature."""


def register_boosty_jobs(app):
    # Import the task/services graph after donation modules are initialized.
    from .jobs import register_boosty_jobs as register
    return register(app)


__all__ = ["register_boosty_jobs"]
