from . import models
from .models.ir_actions_report import ENGINE


def uninstall_hook(env):
    """Do not leave reports with an engine that is gone."""
    parameters = env["ir.config_parameter"].sudo()
    if parameters.get_str("report.pdf_engine_default") == ENGINE:
        parameters.set_str("report.pdf_engine_default", False)
