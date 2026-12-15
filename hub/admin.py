"""Admin: consultazione di agenti, profili e lavori, revoca delle credenziali.

API key e token degli agenti si creano con i comandi `create_api_key` e
`create_agent`, che mostrano il valore in chiaro una sola volta.
"""

from django import forms
from django.contrib import admin
from django.core.signing import Signer
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from . import services
from .models import (
    Agent,
    ApiKey,
    Job,
    JobEvent,
    MaintenanceStatus,
    Profile,
    ProfileGroup,
    Tenant,
    WebhookAttempt,
    WebhookDelivery,
    WebhookDestination,
)


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "max_copies", "created_at"]
    prepopulated_fields = {"slug": ["name"]}


@admin.action(description="Revoca le credenziali selezionate")
def revoke(modeladmin, request, queryset):
    now = timezone.now()
    for obj in queryset.filter(revoked_at__isnull=True):
        if isinstance(obj, Agent):
            services.revoke_agent(obj)
        else:
            obj.revoked_at = now
            obj.save(update_fields=["revoked_at"])


@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "tenant",
        "hint",
        "allowed_profiles",
        "last_used_at",
        "revoked_at",
    ]
    list_filter = ["tenant"]
    readonly_fields = ["hint", "created_at", "last_used_at"]
    actions = [revoke]

    def has_add_permission(self, request):
        return False  # si creano con `manage.py create_api_key`


class ProfileInline(admin.TabularInline):
    model = Profile
    fields = ["name", "printer", "description", "accepts", "options"]
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False  # li dichiara l'agente


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "tenant",
        "is_online",
        "agent_version",
        "os",
        "last_seen_at",
        "revoked_at",
    ]
    list_filter = ["tenant"]
    readonly_fields = [
        "hint",
        "created_at",
        "connected_at",
        "last_seen_at",
        "agent_version",
        "os",
        "printers",
    ]
    inlines = [ProfileInline]
    actions = [revoke]

    @admin.display(boolean=True, description="online")
    def is_online(self, obj):
        return obj.online

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # Revocare dalla scheda deve disconnettere come l'azione «Revoca».
        if obj.revoked_at and "revoked_at" in form.changed_data:
            services.revoke_agent(obj)

    def has_add_permission(self, request):
        return False  # si creano con `manage.py create_agent`


class ProfileGroupForm(forms.ModelForm):
    """I membri si scelgono tra i profili esistenti; si salvano per nome."""

    member_profiles = forms.ModelMultipleChoiceField(
        label="membri",
        queryset=Profile.objects.select_related("tenant", "agent").order_by(
            "tenant__name", "name"
        ),
        widget=admin.widgets.FilteredSelectMultiple("profili", is_stacked=False),
        help_text="Profili con le stesse opzioni, dello stesso tenant del gruppo.",
    )

    remove_absent = forms.BooleanField(
        label="togli i membri assenti",
        required=False,
    )

    members_snapshot = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = ProfileGroup
        fields = ["tenant", "name", "description"]

    @staticmethod
    def member_availability(group):
        present = Profile.objects.filter(
            tenant_id=group.tenant_id,
            name__in=group.members,
            agent__revoked_at__isnull=True,
        )
        names = {p.name for p in present}
        return present, [name for name in group.members if name not in names]

    @staticmethod
    def snapshot(group, absent):
        return Signer(salt="hub.ProfileGroupForm").sign_object(
            [group.pk, group.members, absent]
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["member_profiles"]
        field.label_from_instance = lambda p: f"{p.tenant} / {p.name} ({p.agent})"
        # Membri salvati senza un profilo attivo oggi (agente revocato, profilo
        # tolto per un momento): non sono tra le scelte, ma salvando restano
        # nel gruppo, salvo scelta esplicita.
        self.absent = []
        if self.instance.pk:
            field.initial, self.absent = self.member_availability(self.instance)
            self.initial["members_snapshot"] = self.snapshot(self.instance, self.absent)
        if self.absent:
            field.required = False
            self.fields["remove_absent"].help_text = (
                "Senza un profilo attivo oggi: "
                + ", ".join(self.absent)
                + ". Restano nel gruppo e riprendono a ricevere lavori quando un "
                "agente li offre di nuovo; spunta per toglierli."
            )

    def clean(self):
        data = super().clean()
        tenant = data.get("tenant") or (
            self.instance.tenant if self.instance.tenant_id else None
        )
        profiles = data.get("member_profiles")
        if tenant is None or profiles is None or "name" not in data:
            return data
        if any(p.tenant_id != tenant.pk for p in profiles):
            raise forms.ValidationError(
                "I membri devono appartenere al tenant del gruppo."
            )
        # Il POST della scheda admin resta in transazione fino al salvataggio.
        services.lock_profile_names(tenant.pk)
        absent = []
        if self.instance.pk:
            current = ProfileGroup.objects.filter(
                pk=self.instance.pk, tenant=tenant
            ).first()
            if current is None:
                raise forms.ValidationError("Il gruppo è stato eliminato.")
            _, absent = self.member_availability(current)
            if data.get("members_snapshot") != self.snapshot(current, absent):
                raise forms.ValidationError(
                    "I membri disponibili sono cambiati. Ricarica la pagina prima di salvare."
                )
            if data.get("remove_absent"):
                absent = []
        members = sorted({p.name for p in profiles} | set(absent))
        try:
            options = services.validate_group(
                tenant, data["name"], members, group_pk=self.instance.pk, absent=absent
            )
        except services.HubError as exc:
            raise forms.ValidationError(exc.message) from None
        if options is not None:
            self.instance.options = options
        self.instance.members = members
        return data


@admin.register(ProfileGroup)
class ProfileGroupAdmin(admin.ModelAdmin):
    form = ProfileGroupForm
    list_display = ["name", "tenant", "member_names", "excluded_members"]
    list_filter = ["tenant"]

    def get_readonly_fields(self, request, obj=None):
        # Il tenant non cambia: i membri e i lavori del gruppo restano suoi.
        if obj is not None:
            return ["tenant", "members_status"]
        return []

    def get_fields(self, request, obj=None):
        fields = ["tenant", "name", "description", "member_profiles"]
        if obj is None:
            return fields
        if any(m["status"] == "missing" for m in services.group_members_status(obj)):
            fields.append("remove_absent")
        return fields + ["members_snapshot", "members_status"]

    @admin.display(description="membri")
    def member_names(self, obj):
        return ", ".join(obj.members)

    @admin.display(description="fuori dalla distribuzione")
    def excluded_members(self, obj):
        excluded = [
            m["name"] for m in services.group_members_status(obj) if m["status"] != "ok"
        ]
        return ", ".join(excluded) or "—"

    @admin.display(description="stato dei membri")
    def members_status(self, obj):
        labels = {
            "ok": "riceve i lavori del gruppo",
            "incompatible": "escluso: opzioni diverse da quelle del gruppo",
            "missing": "escluso: profilo non offerto da nessun agente attivo",
        }
        return format_html(
            "<ul>{}</ul>",
            format_html_join(
                "",
                "<li>{} ({}, {}): {}</li>",
                (
                    (
                        m["name"],
                        m["agent"] or "nessun agente",
                        "online" if m["online"] else "offline",
                        labels[m["status"]],
                    )
                    for m in services.group_members_status(obj)
                ),
            ),
        )


class StalledFilter(admin.SimpleListFilter):
    title = "potenzialmente bloccato"
    parameter_name = "stalled"

    def lookups(self, request, model_admin):
        return [("yes", "Sì"), ("no", "No")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(Job.stalled_filter())
        if self.value() == "no":
            return queryset.exclude(Job.stalled_filter())
        return queryset


class JobEventInline(admin.TabularInline):
    model = JobEvent
    fields = ["timestamp", "kind", "source", "details"]
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "state",
        "stalled",
        "agent_seen_at",
        "elapsed",
        "profile_name",
        "agent",
        "title",
        "copies",
        "api_key",
        "created_at",
    ]
    list_filter = [StalledFilter, "state", "tenant", "agent", "api_key"]
    list_select_related = ["agent", "api_key", "tenant"]
    inlines = [JobEventInline]
    search_fields = ["id", "title", "client_ref", "idempotency_key"]
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in Job._meta.fields]

    @admin.display(boolean=True, description="potenzialmente bloccato")
    def stalled(self, obj):
        return obj.is_stalled

    @admin.display(description="tempo dall’ultimo riscontro")
    def elapsed(self, obj):
        return timezone.now() - (obj.agent_seen_at or obj.created_at)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False  # lo storico non si modifica a mano


@admin.register(MaintenanceStatus)
class MaintenanceStatusAdmin(admin.ModelAdmin):
    list_display = ["last_attempt_at", "last_success_at", "failed", "is_stale"]
    readonly_fields = [f.name for f in MaintenanceStatus._meta.fields]

    @admin.display(boolean=True, description="manutenzione in ritardo")
    def is_stale(self, obj):
        return obj.stale

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class SuperuserOnlyAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(WebhookDestination)
class WebhookDestinationAdmin(SuperuserOnlyAdmin):
    list_display = ["name", "tenant", "api_key", "enabled"]

    def get_readonly_fields(self, request, obj=None):
        # Le consegne in coda puntano alla destinazione: cambiarne tenant, key o
        # URL dopo la creazione manderebbe payload già accodati altrove. Per un
        # altro destinatario si crea una destinazione nuova.
        if obj is not None:
            return ["tenant", "api_key", "url"]
        return []


class WebhookAttemptInline(admin.TabularInline):
    model = WebhookAttempt
    fields = ["timestamp", "result"]
    readonly_fields = fields
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(WebhookDelivery)
class WebhookDeliveryAdmin(SuperuserOnlyAdmin):
    list_display = ["event", "destination", "attempts", "result", "next_attempt_at"]
    inlines = [WebhookAttemptInline]
    readonly_fields = [f.name for f in WebhookDelivery._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
