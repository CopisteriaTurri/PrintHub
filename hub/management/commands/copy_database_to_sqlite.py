import os
from itertools import islice, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, models, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models.functions import Collate

TARGET_ALIAS = "sqlite_copy"
BATCH_SIZE = 500


class Command(BaseCommand):
    help = "Copia PostgreSQL in un nuovo file SQLite e verifica tutte le righe."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("path", type=Path, help="Percorso del nuovo file SQLite")

    def handle(self, *, path, verbosity, **options):
        source = connections[DEFAULT_DB_ALIAS]
        if source.vendor != "postgresql":
            raise CommandError("DATABASE_URL deve puntare a PostgreSQL.")
        if any(
            os.path.lexists(f"{path}{suffix}")
            for suffix in ("", "-wal", "-shm", "-journal")
        ):
            raise CommandError("La destinazione SQLite esiste già o ha file ausiliari.")

        try:
            with TemporaryDirectory(prefix=".printhub-copy-", dir=path.parent) as temp:
                staged = Path(temp) / "copy.sqlite3"
                staged.touch(mode=0o600, exist_ok=False)
                connections.databases[TARGET_ALIAS] = source.settings_dict | {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": staged,
                    "USER": "",
                    "PASSWORD": "",
                    "HOST": "",
                    "PORT": "",
                    "OPTIONS": {},
                }
                target = connections[TARGET_ALIAS]
                try:
                    call_command(
                        "migrate", database=TARGET_ALIAS, interactive=False, verbosity=0
                    )
                    self.copy_data(source, target, verbosity)
                finally:
                    target.close()
                    del connections[TARGET_ALIAS]
                    del connections.databases[TARGET_ALIAS]

                # Pubblica il file verificato senza sovrascrivere una destinazione
                # che possa essere comparsa durante la copia.
                os.link(staged, path)
        except (DatabaseError, OSError) as exc:
            raise CommandError(f"Copia SQLite interrotta: {exc}") from exc

        self.stdout.write(self.style.SUCCESS(f"Copia SQLite verificata: {path}"))

    def copy_data(self, source, target, verbosity):
        tables = [
            model
            for model in apps.get_models(include_auto_created=True)
            if model._meta.can_migrate(target)
        ]
        tables.append(MigrationRecorder.Migration)
        expected = {model._meta.db_table for model in tables}

        with (
            transaction.atomic(using=source.alias),
            transaction.atomic(using=target.alias),
        ):
            with source.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )

            if set(source.introspection.table_names()) != expected:
                raise CommandError(
                    "Le tabelle PostgreSQL non corrispondono allo schema di PrintHub."
                )

            source_migrations = MigrationRecorder(source).applied_migrations()
            target_migrations = MigrationRecorder(target).applied_migrations()
            if source_migrations.keys() != target_migrations.keys():
                raise CommandError(
                    "Usa un'immagine PrintHub con le stesse migrazioni di PostgreSQL."
                )

            with target.cursor() as cursor:
                cursor.execute("PRAGMA defer_foreign_keys = ON")
                # Sostituisci le righe create da migrate con quelle originali.
                for model in tables:
                    table = target.ops.quote_name(model._meta.db_table)
                    cursor.execute(f"DELETE FROM {table}")
                cursor.execute("DELETE FROM sqlite_sequence")
                for model in tables:
                    count = copy_table(model, source, target, cursor)
                    if verbosity:
                        self.stdout.write(
                            f"{model._meta.db_table}: {count} righe verificate"
                        )

                target.check_constraints()
                cursor.execute("PRAGMA integrity_check")
                if cursor.fetchall() != [("ok",)]:
                    raise CommandError("Il controllo di integrità SQLite è fallito.")


def copy_table(model, source, target, cursor):
    fields = model._meta.concrete_fields
    table_name = model._meta.db_table
    with source.cursor() as source_cursor:
        source_fields = source.introspection.get_table_description(
            source_cursor, table_name
        )
    if {field.name for field in source_fields} != {field.column for field in fields}:
        raise CommandError(f"Le colonne PostgreSQL di {table_name} non corrispondono.")

    quote = target.ops.quote_name
    table = quote(table_name)
    columns = ", ".join(quote(field.column) for field in fields)
    placeholders = ", ".join(["%s"] * len(fields))
    insert = f"INSERT INTO {table} ({columns}) VALUES ({placeholders})"
    names = [field.attname for field in fields]
    # La collation di PostgreSQL può ordinare diversamente gli ID testuali.
    source_order = (
        Collate("pk", "C") if isinstance(model._meta.pk, models.CharField) else "pk"
    )
    manager = model._base_manager
    original = manager.using(source.alias).order_by(source_order).values_list(*names)
    copied = manager.using(target.alias).order_by("pk").values_list(*names)

    for batch in batched_rows(original):
        cursor.executemany(
            insert,
            [
                [
                    field.get_db_prep_save(value, connection=target)
                    for field, value in zip(fields, row, strict=True)
                ]
                for row in batch
            ],
        )

    if isinstance(
        model._meta.pk, (models.AutoField, models.BigAutoField, models.SmallAutoField)
    ):
        copy_sequence(model, source, cursor)

    count = 0
    for before, after in zip_longest(original.iterator(), copied.iterator()):
        if before != after:
            raise CommandError(
                f"I dati copiati differiscono nella tabella {table_name}."
            )
        count += 1
    return count


def batched_rows(queryset):
    rows = queryset.iterator(chunk_size=BATCH_SIZE)
    while batch := list(islice(rows, BATCH_SIZE)):
        yield batch


def copy_sequence(model, source, target_cursor):
    table = model._meta.db_table
    with source.cursor() as cursor:
        cursor.execute(
            "SELECT pg_sequence_last_value(pg_get_serial_sequence(%s, %s)::regclass)",
            [table, model._meta.pk.column],
        )
        (last_value,) = cursor.fetchone()
    if last_value is not None:
        # Conserva anche gli ID già assegnati e poi cancellati.
        target_cursor.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = %s", [table]
        )
        current = target_cursor.fetchone()
        if current is None:
            target_cursor.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES (%s, %s)",
                [table, last_value],
            )
        elif current[0] < last_value:
            target_cursor.execute(
                "UPDATE sqlite_sequence SET seq = %s WHERE name = %s",
                [last_value, table],
            )
