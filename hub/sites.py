"""Sito admin con le statistiche operative nella home."""

from django.contrib.admin import AdminSite

from . import stats


class HubAdminSite(AdminSite):
    index_template = "admin/hub/index.html"

    def index(self, request, extra_context=None):
        extra_context = dict(extra_context or {})
        # Stessa regola delle liste dell'admin: i lavori richiedono
        # `hub.view_job`, gli agenti `hub.view_agent`. Ciò che non si può
        # vedere non si calcola nemmeno.
        can_jobs = request.user.has_perm("hub.view_job")
        can_agents = request.user.has_perm("hub.view_agent")
        if can_jobs or can_agents:
            extra_context["stats"] = stats.dashboard_stats(
                request.GET.get("periodo"), jobs=can_jobs, agents=can_agents
            )
        return super().index(request, extra_context)
