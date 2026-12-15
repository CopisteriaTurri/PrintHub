"""Gruppi di profili: un lavoro va al primo membro libero tra stampanti uguali."""

import importlib
from datetime import timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import ProtectedError, QuerySet
from django.db.utils import ConnectionDoesNotExist
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hub import services
from hub.models import Agent, Job, JobEvent, ProfileGroup
from printhub.asgi import application

from .helpers import PDF, PNG, TempMediaMixin, make_world
from .test_operations import STORAGE_SENZA_MANIFEST

FINITURA = {
    "finitura": {
        "label": "Finitura",
        "default": "lucida",
        "values": [
            {"value": "lucida", "label": "Lucida"},
            {"value": "opaca", "label": "Opaca"},
        ],
    }
}


def foto(name, printer, options=FINITURA):
    return {
        "name": name,
        "printer": printer,
        "accepts": ["application/pdf", "image/png"],
        "options": options,
    }


def make_group_world():
    """Il mondo dei test più due agenti con una stampante foto ciascuno e il
    gruppo `foto` che le raccoglie."""
    w = make_world()
    tenant = w["tenant"]
    a, a_token = Agent.create(tenant, "pc-foto-a")
    b, b_token = Agent.create(tenant, "pc-foto-b")
    services.sync_profiles(a, [foto("foto-a", "DNP A")])
    services.sync_profiles(b, [foto("foto-b", "DNP B")])
    options = services.validate_group(tenant, "foto", ["foto-a", "foto-b"])
    group = ProfileGroup.objects.create(
        tenant=tenant, name="foto", members=["foto-a", "foto-b"], options=options
    )
    w.update(a=a, a_token=a_token, b=b, b_token=b_token, group=group)
    return w


class GruppiTestCase(TempMediaMixin, TestCase):
    def setUp(self):
        self.w = make_group_world()
        self.a = self.w["a"]
        self.b = self.w["b"]

    def online(self, *agents):
        for agent in agents:
            services.agent_connected(agent, f"canale-{agent.name}")

    def offline(self, *agents):
        for agent in agents:
            services.agent_disconnected(agent, f"canale-{agent.name}")

    def job(self, key, profile="foto", data=PDF, **meta):
        upload = SimpleUploadedFile("f.pdf", data)
        job, _ = services.create_job(
            self.w["key"], key, upload, {"profile": profile, **meta}
        )
        return job

    def agent_of(self, job):
        job.refresh_from_db()
        return job.agent

    def make_old_offer(self, job):
        old = timezone.now() - timedelta(seconds=3600)
        Job.objects.filter(pk=job.pk).update(offered_at=old)


class DistribuzioneTests(GruppiTestCase):
    def test_due_agenti_online_si_dividono_i_lavori(self):
        self.online(self.a, self.b)
        jobs = [self.job(f"k{i}") for i in range(4)]
        agents = [self.agent_of(j) for j in jobs]
        self.assertEqual(agents.count(self.a), 2)
        self.assertEqual(agents.count(self.b), 2)
        for job in jobs:
            self.assertEqual(job.profile_name, "foto")
            self.assertEqual(job.group, self.w["group"])
            self.assertIn(job.assigned_profile, ("foto-a", "foto-b"))
            self.assertEqual(job.printer, "DNP A" if job.agent == self.a else "DNP B")

    def test_va_al_membro_con_meno_lavori_consegnati(self):
        self.online(self.a, self.b)
        first = self.job("k1")
        services.ack_job(first.agent, first.pk)
        busy = first.agent
        second = self.job("k2")
        self.assertNotEqual(self.agent_of(second), busy)
        # Il primo è `dispatched`, il secondo `queued`: a parità di consegnati
        # vince il membro con meno lavori in coda.
        third = self.job("k3")
        self.assertEqual(self.agent_of(third), self.agent_of(second))

    def test_con_un_agente_offline_vanno_tutti_all_altro(self):
        self.online(self.a)
        jobs = [self.job(f"k{i}") for i in range(3)]
        self.assertEqual({self.agent_of(j) for j in jobs}, {self.a})

    def test_evento_di_assegnazione(self):
        self.online(self.a)
        job = self.job("k1")
        event = JobEvent.objects.get(job=job, kind="assigned")
        self.assertEqual(
            event.details,
            {
                "agent": "pc-foto-a",
                "profile": "foto-a",
                "printer": "DNP A",
                "previous_agent": None,
            },
        )

    def test_senza_membri_online_aspetta_e_va_al_primo_che_si_collega(self):
        job = self.job("k1")
        self.assertIsNone(self.agent_of(job))
        self.assertIsNone(services.job_to_dict(job)["agent"])
        self.assertEqual(services.pending_offers(self.a), [])

        self.online(self.b)
        _, offers = services.hello(
            self.b,
            {"protocol": 1, "profiles": [foto("foto-b", "DNP B")]},
            channel_name="canale-pc-foto-b",
        )
        self.assertEqual(self.agent_of(job), self.b)
        self.assertEqual([o["job_id"] for o in offers], [job.pk])
        # L'agente riceve il nome del suo profilo, non quello del gruppo.
        self.assertEqual(offers[0]["profile"], "foto-b")

    def test_notifica_solo_all_agente_scelto(self):
        self.online(self.a)
        with mock.patch("hub.notify._send") as send:
            with self.captureOnCommitCallbacks(execute=True):
                job = self.job("k1")
        send.assert_called_once_with(self.a.pk, mock.ANY)
        self.assertEqual(send.call_args.args[1]["job_id"], job.pk)

    def test_lavoro_scaduto_non_viene_assegnato(self):
        job = self.job("k1", expires_in=10)
        Job.objects.filter(pk=job.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.online(self.a)
        services.assign_group_jobs(self.w["tenant"].pk)
        self.assertIsNone(self.agent_of(job))

    def test_il_client_sceglie_un_membro_preciso(self):
        self.online(self.a, self.b)
        job = self.job("k1", profile="foto-b")
        self.assertEqual(job.agent, self.b)
        self.assertIsNone(job.group)
        self.offline(self.b)
        self.make_old_offer(job)
        # Un lavoro su un profilo singolo resta al suo agente come oggi.
        services.assign_group_jobs(self.w["tenant"].pk)
        self.assertEqual(self.agent_of(job), self.b)

    def test_opzioni_e_tipi_del_gruppo(self):
        self.online(self.a)
        job = self.job("k1", data=PNG, options={"finitura": "opaca"})
        self.assertEqual(job.options, {"finitura": "opaca"})
        with self.assertRaises(services.HubError) as ctx:
            self.job("k2", options={"finitura": "satinata"})
        self.assertEqual(ctx.exception.code, "invalid_option")

    def test_gruppo_senza_membri_attivi_e_sconosciuto(self):
        services.revoke_agent(self.a)
        services.revoke_agent(self.b)
        with self.assertRaises(services.HubError) as ctx:
            self.job("k1")
        self.assertEqual(ctx.exception.code, "unknown_profile")

    def test_api_key_limitata_al_gruppo(self):
        self.w["key"].allowed_profiles = ["foto"]
        self.w["key"].save()
        self.job("k1")
        with self.assertRaises(services.HubError) as ctx:
            self.job("k2", profile="foto-a")
        self.assertEqual(ctx.exception.code, "profile_not_allowed")


class RiassegnazioneTests(GruppiTestCase):
    def test_agente_offline_prima_del_download_il_lavoro_passa_all_altro(self):
        self.online(self.a)
        job = self.job("k1")
        self.assertEqual(self.agent_of(job), self.a)
        self.offline(self.a)
        self.online(self.b)
        self.assertEqual(services.assign_group_jobs(self.w["tenant"].pk), 1)
        self.assertEqual(self.agent_of(job), self.b)
        self.assertEqual(job.assigned_profile, "foto-b")
        self.assertIsNone(job.offered_at)
        event = JobEvent.objects.filter(job=job, kind="assigned").last()
        self.assertEqual(event.details["previous_agent"], "pc-foto-a")
        # Il vecchio agente non può più scaricare il file, il nuovo sì.
        self.assertIsNone(services.download_job_file(self.a, job.pk))
        self.assertIsNotNone(services.download_job_file(self.b, job.pk))
        self.assertEqual(services.pending_offers(self.a), [])

    def test_agente_che_non_conferma_entro_reoffer_after(self):
        self.online(self.a)
        job = self.job("k1")
        services.pending_offers(self.a, job_id=job.pk)
        self.online(self.b)
        # Offerto da poco: resta ad A anche se B è libero.
        services.assign_group_jobs(self.w["tenant"].pk)
        self.assertEqual(self.agent_of(job), self.a)

        self.make_old_offer(job)
        offers = services.stale_offers(self.b)
        self.assertEqual(self.agent_of(job), self.b)
        self.assertEqual([o["job_id"] for o in offers], [job.pk])
        self.assertEqual(services.stale_offers(self.a), [])

    def test_unico_membro_che_non_conferma_tiene_il_lavoro(self):
        self.online(self.a)
        job = self.job("k1")
        services.pending_offers(self.a, job_id=job.pk)
        self.make_old_offer(job)
        offers = services.stale_offers(self.a)
        self.assertEqual(self.agent_of(job), self.a)
        self.assertEqual([o["job_id"] for o in offers], [job.pk])
        self.assertEqual(JobEvent.objects.filter(job=job, kind="assigned").count(), 1)

    def test_lettura_fallita_lascia_il_lavoro_riassegnabile(self):
        self.online(self.a)
        job = self.job("k1")
        with mock.patch.object(job.file.storage, "open", side_effect=OSError):
            with self.assertRaises(OSError):
                services.download_job_file(self.a, job.pk)
        job.refresh_from_db()
        self.assertIsNone(job.downloaded_at)
        self.assertFalse(JobEvent.objects.filter(job=job, kind="downloaded").exists())

        self.offline(self.a)
        self.online(self.b)
        self.assertTrue(services.assign_group_job(job.pk))
        self.assertEqual(self.agent_of(job), self.b)

    def test_scadenza_tra_selezione_e_assegnazione(self):
        job = self.job("k1")
        self.online(self.a)
        with mock.patch.object(
            services.timezone, "now", side_effect=[job.created_at, job.expires_at]
        ):
            self.assertEqual(services.assign_group_jobs(job.tenant_id), 0)
        self.assertIsNone(self.agent_of(job))
        self.assertFalse(JobEvent.objects.filter(job=job, kind="assigned").exists())

    def test_notifica_fallita_non_annulla_assegnazione(self):
        job = self.job("k1")
        self.online(self.a)
        with mock.patch.object(
            services.notify, "job_created", side_effect=RuntimeError
        ):
            with self.assertLogs("django.test", level="ERROR"):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertTrue(services.assign_group_job(job.pk))
        self.assertEqual(
            [o["job_id"] for o in services.pending_offers(self.a)], [job.pk]
        )

    def test_opzioni_salvate_non_piu_ammesse_dal_gruppo(self):
        job = self.job("k1", options={"finitura": "lucida"})
        group = self.w["group"]
        opzioni = {
            "finitura": {"default": "opaca", "values": [{"value": "opaca"}]},
        }
        services.sync_profiles(self.b, [foto("foto-b", "DNP B", opzioni)])
        group.options = opzioni
        group.members = ["foto-b"]
        group.save(update_fields=["options", "members"])
        self.online(self.b)

        self.assertFalse(services.assign_group_job(job.pk))
        job.refresh_from_db()
        self.assertIsNone(job.agent)
        self.assertEqual(job.options, {"finitura": "lucida"})

    def test_lavoro_scaricato_non_passa_mai_a_un_altro_agente(self):
        self.online(self.a)
        job = self.job("k1")
        self.assertIsNotNone(services.download_job_file(self.a, job.pk))
        job.refresh_from_db()
        self.assertIsNotNone(job.downloaded_at)
        self.assertTrue(JobEvent.objects.filter(job=job, kind="downloaded").exists())

        self.offline(self.a)
        self.online(self.b)
        self.make_old_offer(job)
        self.assertEqual(services.assign_group_jobs(self.w["tenant"].pk), 0)
        self.assertEqual(self.agent_of(job), self.a)
        self.assertEqual(services.stale_offers(self.b), [])

    def test_lavoro_consegnato_non_passa_mai_a_un_altro_agente(self):
        self.online(self.a)
        job = self.job("k1")
        services.download_job_file(self.a, job.pk)
        services.ack_job(self.a, job.pk)
        self.offline(self.a)
        self.online(self.b)
        self.make_old_offer(job)
        services.assign_group_jobs(self.w["tenant"].pk)
        job.refresh_from_db()
        self.assertEqual(job.agent, self.a)
        self.assertEqual(job.state, Job.State.DISPATCHED)
        self.assertEqual(services.pending_offers(self.b), [])
        # Torna all'agente originale quando si ricollega.
        self.assertEqual(
            [o["job_id"] for o in services.pending_offers(self.a)], [job.pk]
        )

    def test_consegnato_senza_download_registrato_resta_all_agente(self):
        # Anche se il download non risultasse, un lavoro `dispatched` non si sposta.
        self.online(self.a)
        job = self.job("k1")
        services.ack_job(self.a, job.pk)
        self.offline(self.a)
        self.online(self.b)
        services.assign_group_jobs(self.w["tenant"].pk)
        self.assertEqual(self.agent_of(job), self.a)

    def test_download_prima_della_riassegnazione_nella_stessa_corsa(self):
        """La riassegnazione ha già scelto il lavoro, ma il download arriva
        prima che prenda il lock: il controllo sotto lock lo lascia all'agente."""
        self.online(self.a)
        job = self.job("k1")
        self.offline(self.a)
        self.online(self.b)
        real = services.assign_group_job

        def download_in_mezzo(job_id):
            self.assertIsNotNone(services.download_job_file(self.a, job_id))
            return real(job_id)

        with mock.patch.object(services, "assign_group_job", download_in_mezzo):
            self.assertEqual(services.assign_group_jobs(self.w["tenant"].pk), 0)
        self.assertEqual(self.agent_of(job), self.a)
        self.assertFalse(JobEvent.objects.filter(job=job, kind="assigned").count() > 1)

    def test_riassegnazione_prima_del_download_nella_stessa_corsa(self):
        """Il vecchio agente ha ricevuto l'offerta ma il lavoro è passato a un
        altro membro prima del download: il file non gli viene più servito."""
        self.online(self.a)
        job = self.job("k1")
        services.pending_offers(self.a, job_id=job.pk)
        self.offline(self.a)
        self.online(self.b)
        self.assertTrue(services.assign_group_job(job.pk))
        self.assertIsNone(services.download_job_file(self.a, job.pk))
        job.refresh_from_db()
        self.assertIsNone(job.downloaded_at)
        # Gli aggiornamenti del vecchio agente vengono ignorati.
        self.assertFalse(services.ack_job(self.a, job.pk))
        self.assertEqual(self.agent_of(job), self.b)


class IdempotenzaGruppiTests(GruppiTestCase):
    def test_stessa_richiesta_restituisce_lo_stesso_lavoro(self):
        self.online(self.a, self.b)
        upload = SimpleUploadedFile("f.pdf", PDF)
        first, created = services.create_job(
            self.w["key"], "k1", upload, {"profile": "foto"}
        )
        self.assertTrue(created)
        again, created = services.create_job(
            self.w["key"], "k1", SimpleUploadedFile("f.pdf", PDF), {"profile": "foto"}
        )
        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(Job.objects.count(), 1)

    def test_stessa_chiave_contenuto_diverso(self):
        self.job("k1")
        with self.assertRaises(services.HubError) as ctx:
            self.job("k1", copies=2)
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_blocca_cancellazione_del_gruppo_con_lavori_senza_agente(self):
        job = self.job("k1")
        group = self.w["group"]
        with self.assertRaises(ProtectedError):
            group.delete()
        with self.assertRaises(ProtectedError):
            ProfileGroup.objects.filter(pk=group.pk).delete()
        job.refresh_from_db()
        self.assertEqual(job.group, group)
        self.assertIsNone(job.agent)

    def test_idempotenza_anche_se_il_gruppo_sparisce(self):
        job = self.job("k1")
        services.cancel_job(self.w["key"], job.pk)
        self.w["group"].delete()
        job.refresh_from_db()
        self.assertIsNone(job.group)
        again = self.job("k1")
        self.assertEqual(again.pk, job.pk)


class ProfiliSingoliTests(GruppiTestCase):
    def test_profilo_singolo_funziona_come_prima(self):
        job = self.job("k1", profile="fattura")
        self.assertEqual(job.agent, self.w["agent"])
        self.assertIsNone(job.group)
        self.assertEqual(job.assigned_profile, "fattura")
        self.assertEqual(job.printer, "HP LaserJet Pro")
        offer = services.offer_message(job)
        self.assertEqual(offer["profile"], "fattura")
        self.assertFalse(JobEvent.objects.filter(job=job, kind="assigned").exists())


class ProfiliDelGruppoTests(GruppiTestCase):
    def test_un_agente_non_puo_dichiarare_il_nome_di_un_gruppo(self):
        rejected = services.sync_profiles(self.a, [foto("foto", "DNP A")])
        self.assertEqual(
            rejected,
            [
                {
                    "name": "foto",
                    "code": "profile_conflict",
                    "message": "nome usato da un gruppo di profili dell'hub",
                }
            ],
        )

    def test_due_agenti_con_lo_stesso_profilo_ricevono_ancora_conflitto(self):
        rejected = services.sync_profiles(self.b, [foto("foto-a", "DNP B")])
        self.assertEqual(rejected[0]["code"], "profile_conflict")
        self.assertEqual(rejected[0]["owner"], "pc-foto-a")

    def test_membro_diventato_incompatibile_esce_dalla_distribuzione(self):
        altre = {"finitura": {**FINITURA["finitura"], "default": "opaca"}}
        # La sincronizzazione non viene rifiutata.
        self.assertEqual(
            services.sync_profiles(self.b, [foto("foto-b", "DNP B", altre)]), []
        )
        self.online(self.a, self.b)
        jobs = [self.job(f"k{i}") for i in range(3)]
        self.assertEqual({self.agent_of(j) for j in jobs}, {self.a})
        status = {
            m["name"]: m["status"]
            for m in services.group_members_status(self.w["group"])
        }
        self.assertEqual(status, {"foto-a": "ok", "foto-b": "incompatible"})
        # Il suo profilo singolo continua a funzionare.
        self.assertEqual(self.job("k9", profile="foto-b").agent, self.b)

    def test_validazione_del_gruppo(self):
        tenant = self.w["tenant"]
        services.sync_profiles(
            self.b,
            [
                foto("foto-b", "DNP B"),
                foto("foto-c", "DNP C", {}),
            ],
        )
        casi = [
            ("fattura", ["foto-a"], "esiste già un profilo"),
            ("foto", ["foto-a"], "esiste già un gruppo"),
            ("foto-2", ["foto-a", "foto-c"], "opzioni diverse"),
            ("foto-2", ["foto-a", "foto-z"], "inesistenti"),
            ("foto-2", [], "almeno un membro"),
            ("Foto 2", ["foto-a"], "nome non valido"),
        ]
        for name, members, message in casi:
            with self.subTest(name=name, members=members):
                with self.assertRaises(services.HubError) as ctx:
                    services.validate_group(tenant, name, members)
                self.assertIn(message, ctx.exception.message)
        self.assertEqual(
            services.validate_group(
                tenant, "foto", ["foto-a"], group_pk=self.w["group"].pk
            ),
            FINITURA,
        )


class ProfiliApiTests(GruppiTestCase):
    def get_profiles(self):
        response = self.client.get(
            "/api/v1/profiles",
            headers={"Authorization": f"Bearer {self.w['key_value']}"},
        )
        self.assertEqual(response.status_code, 200)
        return {p["name"]: p for p in response.json()["profiles"]}

    def test_il_gruppo_compare_come_un_profilo_con_i_membri(self):
        self.online(self.b)
        profiles = self.get_profiles()
        self.assertEqual(
            profiles["foto"],
            {
                "name": "foto",
                "agent": None,
                "description": "",
                "accepts": ["application/pdf", "image/png"],
                "online": True,
                "options": FINITURA,
                "members": [
                    {"name": "foto-a", "online": False},
                    {"name": "foto-b", "online": True},
                ],
            },
        )
        # I membri restano visibili e utilizzabili come profili singoli.
        self.assertIn("foto-a", profiles)
        self.assertIn("fattura", profiles)
        self.assertNotIn("members", profiles["fattura"])

    def test_gruppo_offline_se_nessun_membro_e_online(self):
        self.assertFalse(self.get_profiles()["foto"]["online"])

    def test_gruppo_offline_se_i_membri_non_condividono_formati(self):
        tenant = self.w["tenant"]
        tenant.profiles.filter(name="foto-a").update(accepts=["application/pdf"])
        tenant.profiles.filter(name="foto-b").update(accepts=["image/png"])
        self.online(self.a)
        group = self.get_profiles()["foto"]
        self.assertEqual(group["accepts"], [])
        self.assertFalse(group["online"])
        self.assertTrue(group["members"][0]["online"])

    def test_gruppo_non_ammesso_dalla_api_key(self):
        self.w["key"].allowed_profiles = ["fattura"]
        self.w["key"].save()
        self.assertEqual(list(self.get_profiles()), ["fattura"])

    def test_creazione_via_api(self):
        self.online(self.a)
        response = self.client.post(
            "/api/v1/jobs",
            {
                "file": SimpleUploadedFile("f.pdf", PDF),
                "meta": '{"profile": "foto"}',
            },
            headers={
                "Authorization": f"Bearer {self.w['key_value']}",
                "Idempotency-Key": "k1",
            },
        )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["profile"], "foto")
        self.assertEqual(body["agent"], "pc-foto-a")
        self.assertEqual(body["printer"], "DNP A")

    def test_download_del_vecchio_agente_dopo_la_riassegnazione(self):
        self.online(self.a)
        job = self.job("k1")
        self.offline(self.a)
        self.online(self.b)
        services.assign_group_jobs(self.w["tenant"].pk)
        url = f"/agent/v1/jobs/{job.pk}/file"
        old = self.client.get(
            url, headers={"Authorization": f"Bearer {self.w['a_token']}"}
        )
        self.assertEqual(old.status_code, 404)
        new = self.client.get(
            url, headers={"Authorization": f"Bearer {self.w['b_token']}"}
        )
        self.assertEqual(new.status_code, 200)
        self.assertEqual(new.content, PDF)


@override_settings(STORAGES=STORAGE_SENZA_MANIFEST)
class GruppiAdminTests(TestCase):
    def setUp(self):
        self.w = make_group_world()
        self.user = User.objects.create_superuser("admin", "a@example.invalid", "x")
        self.client.force_login(self.user)

    def profile_pks(self, *names):
        return [
            str(p.pk)
            for p in self.w["tenant"].profiles.filter(name__in=names).order_by("name")
        ]

    def test_admin_blocca_cancellazione_singola_e_multipla(self):
        group = self.w["group"]
        with self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())):
            job, _ = services.create_job(
                self.w["key"],
                "in-attesa",
                SimpleUploadedFile("f.pdf", PDF),
                {"profile": "foto"},
            )
        single = self.client.post(
            reverse("admin:hub_profilegroup_delete", args=[group.pk]), {"post": "yes"}
        )
        self.assertEqual(single.status_code, 200)
        bulk = self.client.post(
            reverse("admin:hub_profilegroup_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [group.pk],
                "post": "yes",
            },
        )
        self.assertEqual(bulk.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.group, group)

    def test_crea_un_gruppo_con_membri_compatibili(self):
        services.sync_profiles(
            self.w["b"], [foto("foto-b", "DNP B"), foto("foto-b2", "DNP B2")]
        )
        response = self.client.post(
            reverse("admin:hub_profilegroup_add"),
            {
                "tenant": self.w["tenant"].pk,
                "name": "stampe-foto",
                "description": "10x15",
                "member_profiles": self.profile_pks("foto-b", "foto-b2"),
            },
        )
        self.assertEqual(response.status_code, 302, response.content)
        group = ProfileGroup.objects.get(name="stampe-foto")
        self.assertEqual(group.members, ["foto-b", "foto-b2"])
        self.assertEqual(group.options, FINITURA)

    def test_rifiuta_membri_con_opzioni_diverse(self):
        services.sync_profiles(
            self.w["b"], [foto("foto-b", "DNP B"), foto("foto-c", "DNP C", {})]
        )
        response = self.client.post(
            reverse("admin:hub_profilegroup_add"),
            {
                "tenant": self.w["tenant"].pk,
                "name": "stampe-foto",
                "member_profiles": self.profile_pks("foto-b", "foto-c"),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "opzioni diverse")
        self.assertFalse(ProfileGroup.objects.filter(name="stampe-foto").exists())

    def test_rifiuta_il_nome_di_un_profilo(self):
        response = self.client.post(
            reverse("admin:hub_profilegroup_add"),
            {
                "tenant": self.w["tenant"].pk,
                "name": "fattura",
                "member_profiles": self.profile_pks("foto-a"),
            },
        )
        self.assertContains(response, "esiste già un profilo")

    def test_segnala_il_membro_incompatibile(self):
        services.sync_profiles(self.w["b"], [foto("foto-b", "DNP B", {})])
        changelist = self.client.get(reverse("admin:hub_profilegroup_changelist"))
        self.assertContains(changelist, "foto-b")
        change = self.client.get(
            reverse("admin:hub_profilegroup_change", args=[self.w["group"].pk])
        )
        self.assertContains(change, "escluso: opzioni diverse da quelle del gruppo")

    def group_change_url(self):
        return reverse("admin:hub_profilegroup_change", args=[self.w["group"].pk])

    def change_group(self, **data):
        url = self.group_change_url()
        if "members_snapshot" not in data:
            form = self.client.get(url).context["adminform"].form
            data["members_snapshot"] = form["members_snapshot"].value()
        return self.client.post(url, {"name": "foto", "description": "10x15", **data})

    def test_il_form_aperto_prima_del_ritorno_di_un_membro_va_ricaricato(self):
        services.sync_profiles(self.w["b"], [])
        form = self.client.get(self.group_change_url()).context["adminform"].form
        services.sync_profiles(self.w["b"], [foto("foto-b", "DNP B")])

        stale = self.change_group(
            member_profiles=self.profile_pks("foto-a"),
            members_snapshot=form["members_snapshot"].value(),
        )
        self.assertContains(stale, "Ricarica la pagina")
        group = self.w["group"]
        group.refresh_from_db()
        self.assertEqual(group.members, ["foto-a", "foto-b"])
        self.assertEqual(group.description, "")

        fresh = self.change_group(member_profiles=self.profile_pks("foto-a", "foto-b"))
        self.assertEqual(fresh.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.description, "10x15")
        self.assertEqual(group.members, ["foto-a", "foto-b"])

    def test_salvare_il_gruppo_conserva_i_membri_assenti(self):
        # L'agente di foto-b è revocato: il suo profilo non esiste più.
        services.revoke_agent(self.w["b"])
        change = self.client.get(
            reverse("admin:hub_profilegroup_change", args=[self.w["group"].pk])
        )
        self.assertContains(change, "togli i membri assenti")
        self.assertContains(change, "Senza un profilo attivo oggi: foto-b")

        response = self.change_group(member_profiles=self.profile_pks("foto-a"))
        self.assertEqual(response.status_code, 302, response.content)
        group = ProfileGroup.objects.get(pk=self.w["group"].pk)
        self.assertEqual(group.description, "10x15")
        self.assertEqual(group.members, ["foto-a", "foto-b"])
        self.assertEqual(group.options, FINITURA)

        # Togliere il membro assente è una scelta esplicita.
        response = self.change_group(
            member_profiles=self.profile_pks("foto-a"), remove_absent="on"
        )
        self.assertEqual(response.status_code, 302, response.content)
        group.refresh_from_db()
        self.assertEqual(group.members, ["foto-a"])

    def test_gruppo_con_tutti_i_membri_assenti_si_salva_lo_stesso(self):
        services.revoke_agent(self.w["a"])
        services.revoke_agent(self.w["b"])
        response = self.change_group()
        self.assertEqual(response.status_code, 302, response.content)
        group = ProfileGroup.objects.get(pk=self.w["group"].pk)
        self.assertEqual(group.members, ["foto-a", "foto-b"])
        self.assertEqual(group.options, FINITURA)
        # Senza membri il gruppo non si può salvare.
        response = self.change_group(remove_absent="on")
        self.assertContains(response, "almeno un membro")

    def test_senza_membri_assenti_la_casella_non_compare(self):
        change = self.client.get(
            reverse("admin:hub_profilegroup_change", args=[self.w["group"].pk])
        )
        self.assertNotContains(change, "togli i membri assenti")


class OpzioniDiTipoMistoTests(TempMediaMixin, TestCase):
    def test_firma_con_valori_di_tipo_misto(self):
        opzioni = {
            "carta": {
                "default": "a",
                "values": [{"value": 1}, {"value": "a"}, {"value": True}],
            }
        }
        rovesciate = {
            "carta": {
                "default": "a",
                "values": [{"value": True}, {"value": "a"}, {"value": 1}],
            }
        }
        self.assertEqual(
            services.options_signature(opzioni), services.options_signature(rovesciate)
        )
        # 1, "1" e true restano valori diversi.
        stringhe = {
            "carta": {
                "default": "a",
                "values": [{"value": "1"}, {"value": "a"}, {"value": "true"}],
            }
        }
        self.assertNotEqual(
            services.options_signature(opzioni), services.options_signature(stringhe)
        )

    def test_gruppo_con_membro_dalle_opzioni_miste(self):
        w = make_world()
        opzioni = {"carta": {"default": "a", "values": [{"value": 1}, {"value": "a"}]}}
        agent, _ = Agent.create(w["tenant"], "pc-misto")
        rejected = services.sync_profiles(agent, [foto("misto", "X", opzioni)])
        self.assertEqual(rejected, [])
        options = services.validate_group(w["tenant"], "gruppo-misto", ["misto"])
        group = ProfileGroup.objects.create(
            tenant=w["tenant"], name="gruppo-misto", members=["misto"], options=options
        )
        valori = services.group_to_dict(group)["options"]["carta"]["values"]
        self.assertEqual([v["value"] for v in valori], [1, "a"])
        services.agent_connected(agent, "canale-misto")
        job, _ = services.create_job(
            w["key"],
            "k1",
            SimpleUploadedFile("f.pdf", PDF),
            {"profile": "gruppo-misto"},
        )
        self.assertEqual(job.agent, agent)

    def test_default_numerico_equivalente_si_puo_assegnare(self):
        w = make_group_world()
        tenant = w["tenant"]
        opzioni = {"carta": {"default": 1.0, "values": [{"value": 1}]}}
        a, b = w["a"], w["b"]
        for agent, name in ((a, "foto-a"), (b, "foto-b")):
            self.assertEqual(
                services.sync_profiles(agent, [foto(name, "DNP", opzioni)]), []
            )
        group = w["group"]
        group.options = services.validate_group(
            tenant, group.name, group.members, group_pk=group.pk
        )
        group.save(update_fields=["options"])
        job, _ = services.create_job(
            w["key"], "k1", SimpleUploadedFile("f.pdf", PDF), {"profile": "foto"}
        )
        self.assertIsNone(job.agent)
        self.assertEqual(job.options, {"carta": 1.0})

        services.agent_connected(b, "canale-b")
        self.assertTrue(services.assign_group_job(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.agent, b)
        self.assertEqual(job.options, {"carta": 1.0})

        with self.assertRaises(services.HubError) as error:
            services.resolve_options(group, {"carta": "1"})
        self.assertEqual(error.exception.code, "invalid_option")


class LockSugliAgentiTests(GruppiTestCase):
    """Su PostgreSQL scrivere `job.agent_id` prende FOR KEY SHARE sulla riga
    dell'agente: un FOR UPDATE tenuto da `hello` lo bloccherebbe e `hello` e il
    giro di assegnazione andrebbero in deadlock. SQLite non ha lock di riga e
    non può riprodurlo: qui si verifica che ogni lock su Agent sia FOR NO KEY
    UPDATE, compatibile con quello della chiave esterna."""

    def test_i_lock_sugli_agenti_non_bloccano_la_chiave_esterna(self):
        chiamate = []
        originale = QuerySet.select_for_update

        def registra(qs, *args, **kwargs):
            chiamate.append((qs.model, kwargs.get("no_key", False)))
            return originale(qs, *args, **kwargs)

        with mock.patch.object(QuerySet, "select_for_update", registra):
            self.online(self.a, self.b)
            self.job("k1")
            services.create_job(
                self.w["key"],
                "k2",
                SimpleUploadedFile("f.pdf", PDF),
                {"profile": "foto-a"},
            )
            services.hello(
                self.a,
                {"protocol": 1, "profiles": [foto("foto-a", "DNP A")]},
                channel_name="canale-pc-foto-a",
            )
            services.revoke_agent(self.b)
        sugli_agenti = [no_key for model, no_key in chiamate if model is Agent]
        # agent_connected ×2, create_job del profilo singolo, hello,
        # sync_profiles, revoke_agent.
        self.assertGreaterEqual(len(sugli_agenti), 6)
        self.assertTrue(all(sugli_agenti), chiamate)


class Migrazione0008Tests(TestCase):
    def test_il_backfill_scrive_sul_database_che_si_sta_migrando(self):
        modulo = importlib.import_module("hub.migrations.0008_gruppi_di_profili")
        from django.apps import apps

        # Un alias diverso da `default` va usato davvero, non ignorato.
        editor = SimpleNamespace(connection=SimpleNamespace(alias="copia"))
        with self.assertRaises(ConnectionDoesNotExist):
            modulo.copia_profilo_assegnato(apps, editor)

        w = make_world()
        job, _ = services.create_job(
            w["key"], "k1", SimpleUploadedFile("f.pdf", PDF), {"profile": "fattura"}
        )
        Job.objects.filter(pk=job.pk).update(assigned_profile="")
        editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))
        modulo.copia_profilo_assegnato(apps, editor)
        job.refresh_from_db()
        self.assertEqual(job.assigned_profile, "fattura")


class GruppiSocketTests(TempMediaMixin, TransactionTestCase):
    """Due agenti collegati davvero: ognuno riceve la sua parte dei lavori."""

    def setUp(self):
        self.w = make_group_world()

    async def open(self, token, profile):
        ws = WebsocketCommunicator(
            application,
            "/agent/v1",
            headers=[(b"authorization", f"Bearer {token}".encode())],
        )
        connected, _ = await ws.connect()
        self.assertTrue(connected)
        await ws.send_json_to({"type": "hello", "protocol": 1, "profiles": [profile]})
        welcome = await ws.receive_json_from()
        self.assertEqual(welcome["type"], "welcome", welcome)
        self.assertNotIn("rejected_profiles", welcome)
        return ws

    @sync_to_async
    def create_job(self, key):
        upload = SimpleUploadedFile("f.pdf", PDF)
        job, _ = services.create_job(self.w["key"], key, upload, {"profile": "foto"})
        return job.id

    async def test_i_lavori_si_dividono_tra_due_agenti_collegati(self):
        ws_a = await self.open(self.w["a_token"], foto("foto-a", "DNP A"))
        ws_b = await self.open(self.w["b_token"], foto("foto-b", "DNP B"))
        ids = {await self.create_job("k1"), await self.create_job("k2")}
        offer_a = await ws_a.receive_json_from()
        offer_b = await ws_b.receive_json_from()
        self.assertEqual(offer_a["profile"], "foto-a")
        self.assertEqual(offer_b["profile"], "foto-b")
        self.assertEqual({offer_a["job_id"], offer_b["job_id"]}, ids)
        await ws_a.disconnect()
        await ws_b.disconnect()

    async def test_con_un_agente_scollegato_vanno_tutti_all_altro(self):
        ws_a = await self.open(self.w["a_token"], foto("foto-a", "DNP A"))
        ids = [await self.create_job("k1"), await self.create_job("k2")]
        received = [(await ws_a.receive_json_from())["job_id"] for _ in ids]
        self.assertEqual(received, ids)
        await ws_a.disconnect()
