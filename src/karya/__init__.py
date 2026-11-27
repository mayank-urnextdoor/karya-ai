"""karya - agentic business automation with a human-in-the-loop safety model.

The stable public API is re-exported here; see ARCHITECTURE.md for the contracts.
"""

from karya.approvals import ApprovalPolicy, ToolGate, ToolOutcome
from karya.clock import Clock, FakeClock, SystemClock
from karya.engine import ApprovalError, Engine, EngineResult
from karya.events import Attachment, Contact, Event
from karya.models import Approval, Risk
from karya.pack import Pack, discover_packs, get_pack
from karya.profile import BusinessProfile, KaryaConfig, load_config, load_profile
from karya.scheduler import Scheduler
from karya.storage import Database
from karya.tools import Tool, ToolContext, ToolError, tool
from karya.workflows import Router, Workflow, WorkflowContext, on_event, on_message, on_schedule

__version__ = "0.1.0"

__all__ = [
    "Approval",
    "ApprovalError",
    "ApprovalPolicy",
    "Attachment",
    "BusinessProfile",
    "Clock",
    "Contact",
    "Database",
    "Engine",
    "EngineResult",
    "Event",
    "FakeClock",
    "KaryaConfig",
    "Pack",
    "Risk",
    "Router",
    "Scheduler",
    "SystemClock",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolGate",
    "ToolOutcome",
    "Workflow",
    "WorkflowContext",
    "__version__",
    "discover_packs",
    "get_pack",
    "load_config",
    "load_profile",
    "on_event",
    "on_message",
    "on_schedule",
    "tool",
]
