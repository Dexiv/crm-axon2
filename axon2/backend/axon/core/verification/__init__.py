"""Детерминированная проверка ответа ассистента (К-6).

Пакет свободен от фреймворка (ADR-0022) и ни к чему не обращается: всё, против
чего сверяется текст, подаётся ему на вход. Это и есть граница, отделяющая
проверку фактов от «проверки моделью».
"""

from axon.core.verification.contract import Finding, Group, Report, Verdict
from axon.core.verification.engine import verify_reply

__all__ = ("Finding", "Group", "Report", "Verdict", "verify_reply")
