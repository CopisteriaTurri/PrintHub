<p align="center"><img src="hub/static/hub/logo.svg" alt="Print Hub" width="360"></p>

# Print Hub

Smista i lavori di stampa dalle applicazioni (CopyaGo, altri gestionali, script, n8n…) agli agenti CLIPrint installati sui PC con le stampanti.

```
[CopyaGo] ──HTTPS──▶ [Print Hub] ◀──WebSocket in uscita── [CLIPrint sul PC]
```

- I client mandano un file pronto (PDF, PNG, JPEG) con il nome di un **profilo**: `POST /api/v1/jobs`.
- Gli agenti si collegano **loro** all'hub, quindi non hanno porte aperte, e ricevono i lavori appena arrivano.
- Contro le stampe doppie: `Idempotency-Key` obbligatoria, scadenza dei lavori, stati che non tornano mai indietro.

## API in breve

Autenticazione: `Authorization: Bearer phk_…` (API key del client).

| Metodo | Percorso | Cosa fa |
|---|---|---|
| `GET` | `/api/v1/profiles` | Profili e gruppi utilizzabili, con opzioni e stato online |
| `POST` | `/api/v1/jobs` | Nuovo lavoro: multipart con `file` e `meta` (JSON), header `Idempotency-Key` |
| `GET` | `/api/v1/jobs/<id>` | Stato di un lavoro |
| `GET` | `/api/v1/jobs?client_ref=…` | Lavori di un documento (es. per chiedere «ristampare?») |
| `POST` | `/api/v1/jobs/<id>/cancel` | Annulla |

Esempio:

```bash
curl -H "Authorization: Bearer $KEY" -H "Idempotency-Key: fattura-2026-0412-1" \
     -F file=@fattura.pdf \
     -F 'meta={"profile":"fattura","title":"Fattura 2026/0412","client_ref":"fatture.Fattura:4521"}' \
     https://printhub.example.com/api/v1/jobs
```

Gli errori hanno sempre la forma `{"error": {"code": "...", "message": "..."}}`, con i codici del protocollo (§7).

Agenti: WebSocket su `/agent/v1` con `Authorization: Bearer pha_…`; il file di un lavoro si scarica da `/agent/v1/jobs/<id>/file`.

## Credenziali

Si creano da riga di comando. Il valore in chiaro viene mostrato **una sola volta**; nel database resta solo l'hash.

```bash
python manage.py create_tenant copisteria "Copisteria Turri"
python manage.py create_agent copisteria pc-banco                  # token per CLIPrint
python manage.py create_api_key copisteria CopyaGo                 # key per un'applicazione
python manage.py create_api_key copisteria telefono --profile etichetta   # limitata a un profilo
```

La revoca si fa dall'admin (`/admin/`, azione «Revoca» o campo `revoked_at` nella scheda): un agente revocato viene disconnesso subito e non riceve né aggiorna più lavori.

**Gruppi di stampanti uguali** (es. due stampanti foto 10×15): nell'admin, «Gruppi di profili», si raccolgono sotto un nome nuovo (`foto-10x15`) i profili già dichiarati dagli agenti, con opzioni uguali. Il client manda i lavori al nome del gruppo e l'hub li dà al membro online meno carico; il nome di un membro resta utilizzabile per una stampante precisa. Un membro le cui opzioni cambiano esce dalla distribuzione e l'admin lo segnala. Dettagli in `ARCHITECTURE.md` §3.

## Sviluppo

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv -r requirements-dev.txt
export DJANGO_DEBUG=1
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/uvicorn printhub.asgi:application --reload
```

Senza `DATABASE_URL` usa SQLite; senza `CHANNEL_LAYER_URL` i canali restano in memoria.

Test, formattazione e lint:

```bash
.venv/bin/python manage.py test --noinput hub
.venv/bin/python -m black .
.venv/bin/ruff check --fix .
```

## Produzione

`docker-compose.yml` avvia l'hub (uvicorn, HTTP e WebSocket sulla stessa porta)
con SQLite. Le variabili sono in `.env`: parti da [.env.example](.env.example).
Per un'installazione nuova, crea la directory dati e inizializza SQLite una
volta prima di avviare il servizio:

```bash
sudo install -d -m 0700 -o 1000 /mnt/nvme/docker/printhub/sqlite
sudo docker compose run --rm --no-deps --entrypoint python printhub manage.py migrate --noinput
```

Il file `/mnt/nvme/docker/printhub/sqlite/printhub.sqlite3` resta sull'host
quando ricrei il container. Il Compose abilita WAL. Django usa transazioni
`IMMEDIATE` con un timeout di 20 secondi. Questa configurazione è pensata per
un solo host, con disco locale e un volume contenuto di scritture. SQLite
serializza le scritture anche durante il salvataggio dei file di stampa.
Il servizio richiede un file dati già presente per evitare che un avvio
anticipato durante il passaggio crei un database vuoto.
Per installazioni che usano già PostgreSQL, la procedura qui sotto va eseguita
prima di avviare il nuovo Compose.

- **Un solo processo** con canali in memoria: basta per molti agenti e qualche migliaio di lavori al giorno.
- **Per scalare** su più processi (`WEB_CONCURRENCY > 1`) serve un channel layer condiviso: [Valkey](https://valkey.io), il fork di Redis con licenza BSD, impostando `CHANNEL_LAYER_URL=redis://…` (va bene anche Redis). Senza, l'hub si rifiuta di partire: un lavoro creato in un processo non avviserebbe l'agente collegato a un altro. Le istruzioni sono in testa a `docker-compose.yml`.
- **Rete di sicurezza**: ogni connessione controlla nel database ogni 5 secondi se ci sono lavori non consegnati. Se una notifica va persa, il lavoro arriva comunque, con qualche secondo di ritardo.
- **Manutenzione** (`manage.py housekeeping`, ogni ora): segna scaduti i lavori non partiti e cancella i file più vecchi di `PRINTHUB_FILE_RETENTION_DAYS` (default 7). Fatture e foto contengono dati personali: dei lavori vecchi restano solo i metadati. Va lanciata dal cron dell'host (su TrueNAS: System → Advanced → Cron Jobs, utente `root`, ogni ora):

  ```bash
  docker compose -f /percorso/printhub/docker-compose.yml exec -T printhub python manage.py housekeeping
  ```

  `-T` perché cron non ha un terminale. Se un'ora salta (hub spento) non si perde niente: il giro successivo recupera tutto quello che è scaduto nel frattempo.
- **File dei lavori** in `/app/media`, montato sull'host: devono sopravvivere quando il container viene ricreato a ogni deploy, altrimenti i lavori in coda in quel momento perdono il file e l'agente non riesce a scaricarlo. La cartella dev'essere scrivibile dall'utente del container: `chown 1000:1000 /mnt/nvme/docker/printhub/media`.
- Dietro cloudflared, HTTPS e WebSocket (`wss://`) passano senza configurazioni particolari.
- **Solo LAN su `http://`**: `PRINTHUB_SECURE_COOKIES=False`, altrimenti il browser non rimanda il cookie di sessione e il login all'admin fallisce. Client e agenti non usano cookie: per loro non cambia niente. Gli agenti in questo caso vogliono `allow_insecure = true` in `agent.toml`.
- **Versione**: il builder passa `--build-arg APP_VERSION=$(git describe --tags --always)`; si vede nell'header dell'admin e in `/healthz`.

### Passare da PostgreSQL a SQLite

La procedura usa l'immagine PrintHub che contiene il comando
`copy_database_to_sqlite`. Il comando richiede le stesse migrazioni applicate
in PostgreSQL e nell'immagine. Copia e confronta tutte le righe, comprese
credenziali, utenti, sessioni, storico e webhook, e controlla le chiavi esterne
e l'integrità di SQLite prima di pubblicare il file. Se una verifica fallisce,
PostgreSQL resta intatto e il file di destinazione non viene creato.

1. Nella directory del progetto Compose di produzione, salva il file attuale
   come `docker-compose.postgres.yml` prima di sostituirlo. Conserva anche
   `POSTGRES_PASSWORD` nel `.env` usato dal vecchio Compose. Nei comandi
   seguenti, usa lo stesso progetto Compose del deploy (lo stesso `-p`, se
   esplicito) e adatta i percorsi al tuo host.

   ```bash
   sudo install -d -m 0700 -o 1000 /mnt/nvme/docker/printhub/sqlite
   sudo docker compose -f docker-compose.postgres.yml run --rm --no-deps \
     --entrypoint python printhub \
     manage.py copy_database_to_sqlite --help
   ```

2. Sospendi l'invio dei lavori e lascia terminare quelli in corso. Sospendi anche
   i task programmati che scrivono sul database (housekeeping e consegna
   webhook, se pianificata). Ferma l'hub e salva PostgreSQL e il volume dei
   file di stampa in un percorso riservato. Continua dopo che tutti i
   comandi sono riusciti.

   ```bash
   sudo docker compose -f docker-compose.postgres.yml stop printhub
   umask 077
   backup=$(mktemp -d "$HOME/printhub-pre-sqlite.XXXXXX")
   sudo docker compose -f docker-compose.postgres.yml exec -T printhub-db sh -ec \
     'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$backup/printhub.dump"
   sudo docker compose -f docker-compose.postgres.yml exec -T printhub-db \
     pg_restore --file=/dev/null < "$backup/printhub.dump"
   sudo tar -C /mnt/nvme/docker/printhub -czf - media > "$backup/media.tar.gz"
   ```

3. Con il Compose che punta ancora a PostgreSQL, esegui la copia con la nuova
   immagine. Il container temporaneo non avvia l'hub. Attendi il messaggio
   `Copia SQLite verificata`.

   ```bash
   sudo docker compose -f docker-compose.postgres.yml run --rm --no-deps \
     -v /mnt/nvme/docker/printhub/sqlite:/app/db \
     --entrypoint python printhub manage.py copy_database_to_sqlite /app/db/printhub.sqlite3
   ```

4. Usa il nuovo `docker-compose.yml`, che punta al file SQLite copiato.
   Mantieni il mount di `/app/media`, le variabili dell'app ed eventuali
   personalizzazioni del deploy. Verifica il mount e il database prima di
   riavviare l'hub:

   ```bash
   sudo docker compose -f docker-compose.yml run --rm --no-deps --entrypoint sh printhub -ec \
     'test -s /app/db/printhub.sqlite3 && python manage.py migrate --check'
   sudo docker compose -f docker-compose.yml up -d --no-deps printhub
   ```

5. Verifica nell'admin che siano presenti agenti e lavori, controlla che un
   agente si riconnetta e prova una stampa. Poi riattiva i task programmati e
   l'invio dei lavori e ferma il vecchio PostgreSQL. Conserva il dump,
   il backup dei file e la directory dati PostgreSQL.

   ```bash
   sudo docker compose -f docker-compose.postgres.yml stop printhub-db
   ```

Prima di avviare l'hub su SQLite puoi tornare alla configurazione originale
con `sudo docker compose -f docker-compose.postgres.yml up -d printhub`.
Dopo l'avvio su SQLite, in caso di problemi, ferma l'hub e i task programmati
e salva una copia della directory SQLite e dei file di stampa. Prima di
riaprire il servizio su PostgreSQL, vanno riallineate le scritture arrivate
da quando è stata fatta la copia, comprese quelle degli agenti.

#### Esito delle prove locali

- Otto invii concorrenti da 1 MiB con chiavi distinte hanno impiegato 45 ms
  di mediana e 102 ms al massimo. Otto invii con la stessa chiave hanno
  restituito un solo lavoro e lasciato un solo file (26 ms di mediana,
  71 ms al massimo).
- In 20 corse tra annullamento e completamento è stato registrato un solo
  stato finale per lavoro. Con un salvataggio rallentato artificialmente
  di 120 ms, housekeeping e worker webhook hanno completato in circa 137 ms.
  La prova del worker usava una risposta HTTP simulata. Nessun errore di
  lock nelle prove.
- Su dati di prova, sono stati ripristinati il dump PostgreSQL 17 e l'archivio
  dei file, quindi è stata verificata la copia in SQLite. Lo stesso lavoro
  e il file con il suo checksum risultavano leggibili anche tornando al
  PostgreSQL originale prima di nuove scritture.

### Presenza degli agenti

Un agente è online se non revocato, ha una connessione registrata e ha dato
riscontro negli ultimi `PRINTHUB_AGENT_OFFLINE_AFTER` secondi (default: tre
intervalli di heartbeat). Al limite esatto è ancora online. Il margine tollera
ritardi temporanei; dopo un arresto improvviso la presenza scade anche se il
canale è rimasto registrato, e si ripristina al successivo contatto.

### Lavori potenzialmente bloccati

In admin i lavori consegnati o nello spooler senza riscontri da oltre
`PRINTHUB_JOB_STALLED_AFTER` secondi (default 300) sono segnalati come
potenzialmente bloccati. Il limite esatto non è ancora bloccato; in assenza
di riscontri si usa la data di creazione. È un avviso diagnostico: non modifica
lo stato e non ristampa. Controllare la stampante prima di ristampare.

### Storico dei lavori

Il dettaglio admin mostra eventi registrati dall'hub a partire dall'attivazione
della funzione. Gli orari sono quelli dell'hub; un tentativo di offerta non
prova la consegna né la stampa. Housekeeping elimina gli eventi oltre
`PRINTHUB_EVENT_RETENTION_DAYS` giorni (default 90), senza eliminare i lavori.

### Salute e manutenzione

`/healthz` indica che il processo HTTP risponde; `/readyz` controlla database,
storage e channel layer e restituisce 503 se una dipendenza non risponde. Il
probe è isolato in un processo terminato dopo `PRINTHUB_READINESS_TIMEOUT`
secondi (default 3): configurare intervalli dei probe adeguati al costo di
avvio. Il risultato è conservato in memoria per cinque secondi per processo;
una verifica già in corso limita le richieste contemporanee. Usare un supervisore per la liveness e monitorare separatamente la
readiness. Eseguire `manage.py housekeeping` via cron almeno ogni ora; lo stato
admin segnala manutenzione oltre `PRINTHUB_HOUSEKEEPING_STALE_AFTER` secondi
(default tre ore), senza compromettere la readiness.

### Dashboard operativa

`/admin/operations/` è riservata ai superuser, poiché gli utenti staff non
sono associati a tenant. Mostra lavori e presenza e permette di chiedere
l'annullamento; il conteggio dei falliti copre le ultime 24 ore e porta
all'elenco filtrato. La ristampa richiede conferma esplicita, controlla profilo,
opzioni e API key originale, e crea un file indipendente; reinviare la stessa
conferma non duplica il lavoro. Una richiesta di annullamento nello spooler
attende il riscontro dell'agente: verificare la stampante prima di ristampare.

### Webhook opzionali (estensione v2)

Le destinazioni si configurano nell'admin dai soli superuser per tenant e,
facoltativamente, API key. Impostare `PRINTHUB_WEBHOOK_ALLOWED_HOSTS` come
elenco di hostname HTTPS separati da virgole; sono consentite solo destinazioni
pubbliche sulla porta 443, senza credenziali o redirect. DNS con qualsiasi IP
privato, loopback, link-local o non globale viene rifiutato; la connessione è
fissata all'IP verificato, con TLS e SNI per l'hostname. Non è previsto accesso
LAN. Configurare un segreto dedicato come variabile d'ambiente, ad esempio
`PRINTHUB_WEBHOOK_SECRET_N8N`, e inserire solo il nome nel campo `secret_ref`.
Condividere il segreto con il ricevente tramite un canale sicuro. Per ruotarlo,
coordinare il cambio con il ricevente e riavviare tutti i worker.

Avviare `manage.py deliver_webhooks` come servizio supervisionato; `--once`
tenta al massimo una consegna. L'outbox viene scritta insieme alla transizione
finale; l'invio non blocca la stampa. Le consegne temporaneamente fallite sono
riprovate con backoff fino a `PRINTHUB_WEBHOOK_MAX_ATTEMPTS` (default 8); 429,
5xx, timeout e rete sono temporanei, altri errori HTTP permanenti. Le consegne
concluse sono conservate per `PRINTHUB_WEBHOOK_RETENTION_DAYS` (default 90)
giorni tramite housekeeping; quelle pendenti non vengono eliminate. Il lease
scade dopo 60 secondi e l'invio viene terminato dopo 20 secondi, consentendo il
recupero dopo un crash. È possibile una riconsegna dopo crash: deduplicare.

Il corpo JSON UTF-8 versione 1 contiene `version`, `event_id`, `event_type`
(`job.completed`, `job.failed`, `job.canceled`, `job.expired`), `timestamp`
dell'evento UTC, `job_id`, `client_ref`, `state` ed `error` (`null` oppure
`{"code": "..."}`).
`X-PrintHub-Event` è l'ID stabile per deduplicare. `X-PrintHub-Timestamp` è il
numero di secondi Unix del tentativo; `X-PrintHub-Signature` vale `sha256=`
seguito dall'HMAC-SHA256 esadecimale di `timestamp + "." + corpo esatto`.
Il ricevente deve confrontare la firma in tempo costante, rifiutare timestamp
fuori dalla finestra concordata (ad esempio cinque minuti) e deduplicare per
`event_id` in modo persistente; un retry usa lo stesso ID e un nuovo timestamp.
Per n8n o CopyaGo verificare la firma sui byte grezzi prima di elaborare il JSON.
Questa è un'estensione opzionale prevista per v2, non il protocollo agente v1.

La proposta esatta per aggiornare CLIPrint è in
[`docs/cliprint-webhook-v2.patch`](docs/cliprint-webhook-v2.patch); non è
ancora applicata nel repository CLIPrint.

## Licenza

Print Hub è software libero, copyleft: chiunque può usarlo, modificarlo e
ridistribuirlo, purché le versioni derivate restino sotto la stessa licenza.

Lo distribuiamo sotto GNU Affero General Public License, versione 3 **o successiva**
(AGPL-3.0-or-later). Il testo completo è nel file [LICENSE](LICENSE).

Se modifichi Print Hub e lo rendi utilizzabile via rete, la sezione 13
richiede di offrire agli utenti che interagiscono con quella versione
l'accesso gratuito al suo codice sorgente corrispondente.

Il programma è distribuito nella speranza che sia utile, ma **senza alcuna
garanzia**, nemmeno quella implicita di commerciabilità o di idoneità a uno
scopo particolare: vedi il testo della licenza per i dettagli.
