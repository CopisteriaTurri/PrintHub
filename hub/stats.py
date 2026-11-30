"""Statistiche della home dell'admin: solo aggregazioni sui dati reali.

Ogni funzione fa un numero fisso di query, qualunque sia il numero di lavori.
Le statistiche sono globali: l'admin Django elenca già lavori e agenti di tutti
i tenant a chi ha il permesso di vederli, e qui non si espone altro.
"""

from datetime import timedelta

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from .models import Agent, Job

# Periodi selezionabili (giorni, il giorno in corso compreso) e predefinito.
PERIODS = (7, 30)
DEFAULT_PERIOD = 7

# Esiti che contano per il tasso di successo; gli annullati sono una scelta
# di chi usa il client, non un esito della stampa.
_OUTCOME_STATES = (Job.State.COMPLETED, Job.State.FAILED, Job.State.EXPIRED)


def parse_period(value):
    """Il periodo richiesto in query string, o quello predefinito se non valido."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PERIOD
    return days if days in PERIODS else DEFAULT_PERIOD


def period_start(days, now=None):
    """Mezzanotte (ora locale) del primo giorno del periodo."""
    today = timezone.localtime(now or timezone.now()).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return today - timedelta(days=days - 1)


def job_stats(days, now=None):
    """Lavori creati nel periodo: totali per stato e andamento giornaliero.

    Una sola query: (giorno, stato) → conteggio.
    """
    start = period_start(days, now)
    rows = (
        Job.objects.filter(created_at__gte=start)
        .annotate(day=TruncDate("created_at"))
        .values("day", "state")
        .annotate(n=Count("pk"))
        .order_by()
    )
    by_state = dict.fromkeys(Job.State.values, 0)
    by_day = {}
    for row in rows:
        by_state[row["state"]] += row["n"]
        by_day[row["day"]] = by_day.get(row["day"], 0) + row["n"]

    # Anche i giorni senza lavori compaiono, a zero: l'asse resta continuo.
    first_day = start.date()
    series = [{"day": first_day + timedelta(days=i), "count": 0} for i in range(days)]
    for point in series:
        point["count"] = by_day.get(point["day"], 0)
    peak = max((p["count"] for p in series), default=0)
    for point in series:
        point["height"] = round(point["count"] * 100 / peak) if peak else 0

    outcomes = sum(by_state[s] for s in _OUTCOME_STATES)
    return {
        "days": days,
        "start": start,
        "total": sum(by_state.values()),
        "by_state": [
            (state, label, by_state[state]) for state, label in Job.State.choices
        ],
        "completed": by_state[Job.State.COMPLETED],
        "failed": by_state[Job.State.FAILED],
        "success_rate": (
            round(by_state[Job.State.COMPLETED] * 100 / outcomes) if outcomes else None
        ),
        "series": series,
    }


def attention_stats(now=None):
    """Lavori che chiedono attenzione adesso (a prescindere dal periodo)."""
    return Job.objects.aggregate(
        queued=Count("pk", filter=Q(state=Job.State.QUEUED)),
        stalled=Count("pk", filter=Job.stalled_filter(now)),
    )


def agent_stats():
    """Agenti non revocati e quanti sono online (una query)."""
    agents = list(
        Agent.objects.filter(revoked_at__isnull=True)
        .select_related("tenant")
        .order_by("tenant__name", "name")
    )
    return {
        "agents": agents,
        "online": sum(1 for a in agents if a.online),
        "total": len(agents),
    }


def dashboard_stats(period=None, now=None, jobs=True, agents=True):
    """Statistiche della home; le parti non richieste non fanno query."""
    days = parse_period(period)
    return {
        "jobs": job_stats(days, now) if jobs else None,
        "attention": attention_stats(now) if jobs else None,
        "agent_stats": agent_stats() if agents else None,
        "periods": PERIODS,
    }
