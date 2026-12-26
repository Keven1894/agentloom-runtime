"""Workflows in which code decides and models of different vendors do the judging.

A workflow is ordinary Python. It asks a model only for the parts code cannot settle, through one
``Engine`` that:

* refuses a worker and a reviewer from the same model family (``config``);
* runs a leak check on every text before it leaves the machine (``guard``);
* stops before a call that could pass the money limit, and never pays twice for the same call (``runlog``);
* writes the exact request before it is sent, and the reply after, so a run can be replayed (``runlog``);
* gives the models no tools: they receive text and return JSON in a fixed shape (``engine``).

``memory`` is what makes a workflow cheaper with use: accepted results are kept per block of text and
applied by code next time. ``review`` checks every quoted finding against the text, and ``approval``
lets nothing leave without a named person's yes to exactly this content. See ``docs/workflow/``.
"""

from agentloom_runtime.workflow.approval import ApprovalMissing, approve, request_approval, require_approval
from agentloom_runtime.workflow.config import ConfigError, ModelSpec, WorkflowConfig, load_config
from agentloom_runtime.workflow.engine import Blocked, CallFailed, Engine
from agentloom_runtime.workflow.guard import Guard, load_terms
from agentloom_runtime.workflow.memory import BlockMemory, fingerprint, split_blocks
from agentloom_runtime.workflow.review import FINDINGS_SCHEMA, Finding, Outcome, check_findings, work_and_review
from agentloom_runtime.workflow.runlog import BudgetExceeded, Ledger, Run

__all__ = [
    "ApprovalMissing", "Blocked", "BlockMemory", "BudgetExceeded", "CallFailed", "ConfigError", "Engine",
    "FINDINGS_SCHEMA", "Finding", "Guard", "Ledger", "ModelSpec", "Outcome", "Run", "WorkflowConfig", "approve",
    "check_findings", "fingerprint", "load_config", "load_terms", "request_approval", "require_approval",
    "split_blocks", "work_and_review",
]
