"""Statistiche della home dell'admin."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hub import services, stats
from hub.models import Agent, Job, Tenant

from .helpers import PDF, TempMediaMixin, make_world
from .test_operations import STORAGE_SENZA_MANIFEST


class StatsTests(TempMediaMixin, TestCase):
    def setUp(self):
        self.w = make_world()
        self.n = 0
        # Mezzogiorno locale: nessun lavoro cambia giorno vicino alla mezzanotte.
        self.now = timezone.localtime().replace(
            hour=12, minute=0, second=0, microsecond=0
        )

    def lavoro(self, state=Job.State.QUEUED, days_ago=0, **extra):
        self.n += 1
        job, _ = services.create_job(
            self.w["key"],
            f"k{self.n}",
            SimpleUploadedFile("x.pdf", PDF),
            {"profile": "fattura"},
        )
        Job.objects.filter(pk=job.pk).update(
            state=state,
            created_at=self.now - timedelta(days=days_ago, minutes=1),
            **extra,
        )
        return job

    def test_periodo_non_valido_torna_al_predefinito(self):
        for valore in (None, "", "abc", "5", "-7", "9999"):
            self.assertEqual(stats.parse_period(valore), stats.DEFAULT_PERIOD)
        self.assertEqual(stats.parse_period("30"), 30)

    def test_conteggi_per_stato_e_tasso_di_successo(self):
        for _ in range(3):
            self.lavoro(Job.State.COMPLETED)
        self.lavoro(Job.State.FAILED)
        self.lavoro(Job.State.CANCELED)
        risultato = stats.job_stats(7, self.now)
        self.assertEqual(risultato["total"], 5)
        self.assertEqual(risultato["completed"], 3)
        self.assertEqual(risultato["failed"], 1)
        # 3 stampati su 4 conclusi: l'annullato non conta.
        self.assertEqual(risultato["success_rate"], 75)

    def test_periodo_esclude_lavori_piu_vecchi(self):
        self.lavoro(Job.State.COMPLETED, days_ago=2)
        self.lavoro(Job.State.COMPLETED, days_ago=20)
        self.assertEqual(stats.job_stats(7, self.now)["total"], 1)
        self.assertEqual(stats.job_stats(30, self.now)["total"], 2)

    def test_serie_giornaliera_continua_con_giorni_a_zero(self):
        self.lavoro(days_ago=0)
        serie = stats.job_stats(7, self.now)["series"]
        self.assertEqual(len(serie), 7)
        self.assertEqual(sum(p["count"] for p in serie), 1)
        self.assertEqual(serie[-1]["height"], 100)
        self.assertEqual(serie[0]["height"], 0)

    def test_alternativa_testuale_del_grafico_con_i_conteggi(self):
        w = make_world("grafico")
        Job.objects.all().delete()
        self.lavoro(days_ago=0)
        self.lavoro(days_ago=0)
        serie = stats.job_stats(7, self.now)["series"]
        self.assertEqual(serie[-1]["count"], 2)
        user = get_user_model().objects.create_superuser("a2", "a2@e.invalid", "pw")
        self.client.force_login(user)
        with override_settings(STORAGES=STORAGE_SENZA_MANIFEST):
            with mock.patch("django.utils.timezone.now", return_value=self.now):
                html = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn("hub-visually-hidden", html)
        self.assertIn(f"<td>{self.now:%d/%m/%Y}</td><td>2</td>", html)
        self.assertIn(w["agent"].name, html)

    def test_senza_lavori_niente_tasso_e_serie_vuota(self):
        risultato = stats.job_stats(7, self.now)
        self.assertEqual(risultato["total"], 0)
        self.assertIsNone(risultato["success_rate"])
        self.assertTrue(all(p["height"] == 0 for p in risultato["series"]))

    def test_in_coda_e_bloccati(self):
        self.lavoro(Job.State.QUEUED)
        self.lavoro(Job.State.SPOOLED, agent_seen_at=self.now - timedelta(hours=1))
        self.lavoro(Job.State.SPOOLED, agent_seen_at=self.now)
        self.assertEqual(stats.attention_stats(self.now), {"queued": 1, "stalled": 1})

    def test_agenti_online_senza_revocati(self):
        agent = self.w["agent"]
        Agent.objects.filter(pk=agent.pk).update(
            channel_name="ch", last_seen_at=timezone.now()
        )
        revocato, _ = Agent.create(self.w["tenant"], "pc-revocato")
        Agent.objects.filter(pk=revocato.pk).update(revoked_at=timezone.now())
        risultato = stats.agent_stats()
        self.assertEqual((risultato["online"], risultato["total"]), (1, 1))

    def test_numero_di_query_fisso_con_molti_lavori_e_agenti(self):
        altro = make_world("altro")
        for i in range(12):
            self.lavoro(Job.State.COMPLETED, days_ago=i % 5)
        Agent.create(altro["tenant"], "pc-extra")
        with self.assertNumQueries(3):
            stats.dashboard_stats("30", self.now)


@override_settings(STORAGES=STORAGE_SENZA_MANIFEST)
class HomeAdminTests(TestCase):
    def setUp(self):
        self.url = reverse("admin:index")
        User = get_user_model()
        self.superuser = User.objects.create_superuser("admin", "a@e.invalid", "pw")

    def test_stato_vuoto(self):
        self.client.force_login(self.superuser)
        html = self.client.get(self.url).content.decode()
        self.assertIn("Nessun lavoro negli ultimi 7 giorni", html)
        self.assertIn("Nessun agente registrato", html)

    def test_mostra_i_dati_reali_e_il_periodo_scelto(self):
        w = make_world()
        Job.objects.all().delete()
        self.client.force_login(self.superuser)
        response = self.client.get(self.url, {"periodo": "30"})
        self.assertEqual(response.context["stats"]["jobs"]["days"], 30)
        self.assertContains(response, w["agent"].name)
        self.assertContains(response, "Ultimi 30 giorni")

    def staff_con(self, *codenames):
        staff = get_user_model().objects.create_user(
            "staff", password="pw", is_staff=True
        )
        staff.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        self.client.force_login(staff)

    def test_staff_senza_permessi_non_vede_le_statistiche(self):
        Tenant.objects.create(slug="x", name="X")
        self.staff_con()
        response = self.client.get(self.url)
        self.assertNotIn("stats", response.context)
        self.assertNotContains(response, "Panoramica")

    def test_staff_con_solo_view_job_non_vede_gli_agenti(self):
        w = make_world()
        self.staff_con("view_job")
        with self.assertNumQueries(2):
            stats.dashboard_stats(jobs=True, agents=False)
        response = self.client.get(self.url)
        self.assertIsNotNone(response.context["stats"]["jobs"])
        self.assertIsNone(response.context["stats"]["agent_stats"])
        self.assertContains(response, "lavori negli ultimi")
        self.assertNotContains(response, "agenti online")
        self.assertNotContains(response, "<h3>Agenti</h3>")
        self.assertNotContains(response, w["agent"].name)

    def test_staff_con_view_agent_vede_gli_agenti_ma_non_i_lavori(self):
        w = make_world()
        self.staff_con("view_agent")
        response = self.client.get(self.url)
        self.assertIsNone(response.context["stats"]["jobs"])
        self.assertContains(response, "agenti online")
        self.assertContains(response, "<h3>Agenti</h3>")
        self.assertContains(response, w["agent"].name)
        self.assertNotContains(response, "lavori negli ultimi")

    def test_staff_con_entrambi_i_permessi_vede_tutto(self):
        make_world()
        self.staff_con("view_job", "view_agent")
        response = self.client.get(self.url)
        self.assertContains(response, "lavori negli ultimi")
        self.assertContains(response, "agenti online")
