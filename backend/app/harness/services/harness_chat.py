"""P1 admission and read-side services, shared with the independent Worker."""

from psycopg.conninfo import make_conninfo

from app.core.exceptions import ChatRunError
from app.llm.adapters.provider_adapter import ProviderAdapter
from app.harness.services.agent_run_service import AgentRunService
from app.conversation.services.chat_context_service import ChatContextService
from app.conversation.services.memory_maintenance import MemoryMaintenance
from app.harness.services.harness_events import HarnessEvents
from app.harness.services.harness_approvals import HarnessApprovals
from app.harness.services.harness_scheduling import HarnessScheduling


def harness_conninfo(config):
    if not config.harness_enabled or config.db_name != "harness_p1_dev":
        raise RuntimeError("Harness P1 仅允许在批准的隔离开发库启用")
    return make_conninfo(
        host=config.db_host,
        port=config.db_port,
        user=config.db_user,
        password=config.db_password.get_secret_value(),
        dbname=config.db_name,
        connect_timeout=5,
    )


class HarnessChat:
    def __init__(self, sessions, models, verified_assets, config):
        self.events = HarnessEvents(sessions, harness_conninfo(config), include_interactions=True)
        self.runs = AgentRunService(sessions, self.events)
        self.requests = HarnessScheduling(self.runs, validate=self.validate)
        self.approvals = HarnessApprovals(self.requests)
        self.requests.approvals = self.approvals
        self.models = models
        self.maintenance = MemoryMaintenance(sessions, models, config.memory_model_id)
        self.media = ProviderAdapter(models, sessions, verified_assets)
        self.history = ChatContextService(
            self.runs,
            summaries=True,
            get_summary_model=models.get_summary_model,
            get_budget=models.get_budget,
            policy=config.chat_memory,
            scheduled=True,
        )
        self.history.memory.summary_model_id = config.session_summary_model_id or models.summary_model_id
        self.history.memory.run_summary_model_id = config.run_summary_model_id or models.summary_model_id
        self.history.memory.models = models

    def validate(self, model_id, request):
        try:
            entry = self.models.get_entry(model_id)
        except ValueError:
            raise ChatRunError("model_unavailable", "当前模型不可用", 422) from None
        if entry.model is None or entry.provider is None:
            raise ChatRunError("model_unavailable", "当前模型不可用", 422)
        if request.planning_mode == "required" and not entry.supports_tools:
            raise ChatRunError("planning_unavailable", "所选模型不支持规划工具", 422)
        self.media.validate(model_id, request.content_blocks)

    async def admit(self, scope, request, *, queue=False, origin_device_id=None):
        return await self.requests.submit(scope, request, kind="queue" if queue else "start",
                                          origin_device_id=origin_device_id)
