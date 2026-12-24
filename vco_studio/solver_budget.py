"""Moved to vco_studio/kernel/solver_budget.py; this file keeps the old import path."""
import sys
from .kernel import solver_budget

sys.modules[__name__] = solver_budget
