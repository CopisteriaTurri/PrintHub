"""Sito admin con le statistiche operative nella home."""

from django.contrib.admin import AdminSite

from . import stats


class HubAdminSite(AdminSite):
    index_template = "admin/hub/index.html"

    def index(self, request, extra_context=None):
        extra_context = dict(extra_context or {})
        # Stessa regola della lista lavori: chi non può vederli non vede
        # nemmeno i numeri.
        if request.user.has_perm("hub.view_job"):
            extra_context["stats"] = stats.dashboard_stats(request.GET.get("periodo"))
        return super().index(request, extra_context)
