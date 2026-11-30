"""Configurazione dell'app admin al posto di `django.contrib.admin`."""

from django.contrib.admin.apps import AdminConfig


class HubAdminConfig(AdminConfig):
    """L'admin di Django con il sito che aggiunge le statistiche (hub.sites)."""

    default_site = "hub.sites.HubAdminSite"
