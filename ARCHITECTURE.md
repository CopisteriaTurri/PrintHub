# Architettura di Print Hub

Come si incastrano i pezzi. Il **cosa** (messaggi, campi, codici d'errore) sta in
`CLIPrint/docs/PROTOCOL.md`; qui c'è il **come** e il **perché**, cioè quello che
dal codice si capisce solo leggendo più file insieme. I `§` rimandano a PROTOCOL.md.

## 1. Il quadro

```
 client (CopyaGo, n8n…)                                   agente CLIPrint (PC con stampanti)
        │  HTTP + API key phk_                                    ▲  WebSocket + token pha_
        ▼                                                         │
  hub/views.py ──► hub/services.py ◄── database_sync_to_async ── hub/consumers.py
                        │      ▲                                  ▲
                        │      └──────── DB (stato vero) ─────────┤ (controllo periodico)
                        ▼                                         │
               transaction.on_commit ──► hub/notify.py ──► channel layer ──► gruppo agent-<id>
```

- **Un processo ASGI** (uvicorn) serve HTTP e WebSocket: `printhub/asgi.py`
  manda `agent/v1` al consumer e tutto il resto a Django.
- **`services` è l'unico posto con le regole.** View, consumer, admin e comandi
  di gestione sono adattatori: leggono l'input, chiamano `services`, traducono
  il risultato (`HubError` → JSON con codice §7, oppure messaggio `error` sulla
  WebSocket).
- **Il database è la fonte di verità; il channel layer serve solo a dare la
  sveglia.** Una notifica persa ritarda un lavoro di qualche secondo, non lo
  perde (§4 sotto).

## 2. Credenziali e tenant

```
Tenant ─┬─ ApiKey (phk_, client)    ── allowed_profiles: vuoto = tutti
        ├─ Agent  (pha_, CLIPrint)  ── Profile (dichiarati dall'agente)
        ├─ ProfileGroup (admin)     ── members: nomi di Profile
        └─ Job ── JobEvent
```

- Si salva solo lo SHA-256 del token (`tokens.py`): con 32 byte casuali basta e
  permette di cercare direttamente per hash. Il prefisso dice che credenziale è.
- Ogni query parte dal tenant della credenziale (`api_key.tenant`, `agent`).
  Un ID di lavoro di un altro tenant si comporta come inesistente; il download
  del file risponde 404 sia per "non esiste" sia per "non è tuo".
- Unica eccezione: la dashboard `operations.py`, riservata ai superuser, vede
  tutti i tenant, ma cerca comunque i lavori per `(tenant_id, pk)` e annulla o
  ristampa passando dalla API key originale del lavoro.
- Revoca: per le API key basta `revoked_at` (ogni richiesta HTTP si
  riautentica). Per gli agenti serve anche chiudere la WebSocket aperta, vedi §5.

## 3. Ciclo di vita di un lavoro

### Creazione (`services.create_job`, §3.2)

1. **Prima l'idempotenza.** Stessa `Idempotency-Key` sulla stessa API key:
   stesso hash di file + meta → si restituisce il lavoro esistente (HTTP 200
   invece di 201), anche se nel frattempo il profilo è sparito o l'agente è
   offline. Hash diverso → 409 `idempotency_conflict`. Due richieste identiche
   in parallelo: il vincolo unico fa perdere una delle due, che cancella il suo
   file e restituisce il lavoro dell'altra.
2. Validazione: profilo (o gruppo, sotto) ammesso per la key ed esistente nel
   tenant, tipo del file dai primi byte (non dall'estensione), opzioni contro
   quelle dichiarate dal profilo, con i default aggiunti (`resolve_options`).
3. Il lavoro **congela** al momento della creazione l'agente, la stampante e il
   nome del profilo: lo storico resta leggibile anche se il profilo sparisce.
   Il file si salva col nome `<job_id>.<ext>`, senza dati personali.
4. Salvataggio + evento `created` in una transazione; la notifica all'agente
   parte in `on_commit`.

### Gruppi di profili (`ProfileGroup`)

Più stampanti uguali (es. due dye-sub 10×15) restano profili distinti, uno
per stampante, e un gruppo configurato nell'admin li raccoglie sotto un nome
suo. Il protocollo dell'agente non cambia: l'agente vede solo i propri profili.

- **Nomi.** Il nome del gruppo non può essere quello di un profilo del tenant
  (`validate_group`), e un agente che dichiara il nome di un gruppo riceve
  `profile_conflict` con un `message` al posto di `owner`. Dichiarazione e
  salvataggio nell'admin condividono il lock sulla riga del tenant. I membri si
  salvano per nome, non come chiave esterna: un profilo cancellato e poi
  ridichiarato (es. agente revocato e riabilitato) torna membro da solo.
  Per lo stesso motivo salvare il gruppo nell'admin conserva i membri che oggi
  non hanno un profilo attivo (elencati nel form): si tolgono solo spuntando
  «togli i membri assenti». Se nel frattempo cambia la disponibilità dei
  membri, l’admin chiede di ricaricare la scheda prima di salvare.
- **Opzioni.** Al salvataggio nell'admin i membri devono avere opzioni
  compatibili (stessi nomi, valori e default; le etichette contano poco) e il
  gruppo ne salva una copia in `options`: è quella che vedono i client e il
  riferimento per i membri. Un agente che poi cambia le opzioni non viene
  rifiutato (il suo profilo singolo funziona), ma il membro esce dalla
  distribuzione e l'admin lo segnala (`group_members_status`). `accepts` del
  gruppo è l'intersezione di quelli dei membri compatibili. Il gruppo risulta
  online se l'intersezione contiene almeno un formato e un membro compatibile
  è online.
- **Creazione.** Il lavoro congela il gruppo (`group`, e `profile_name` = nome
  del gruppo); `agent` e `printer` restano vuoti finché non si sceglie un
  membro. Il client che vuole una stampante precisa usa il nome del membro:
  il lavoro è allora un lavoro normale, senza gruppo, e non si sposta mai.
  La cancellazione del gruppo è bloccata finché ha lavori in coda senza agente.
- **Assegnazione alla consegna** (`assign_group_job`). Tra i membri compatibili
  con un agente online e che accettano il tipo del file e le opzioni salvate
  sul lavoro vince quello con meno
  lavori `dispatched`/`spooled`; a parità quello con meno lavori in coda già
  assegnati, poi il nome. Il lavoro registra agente, stampante e
  `assigned_profile` (il nome che l'agente riceve nel `job.offer`) e un evento
  `assigned`; la notifica parte in `on_commit`. Un errore della notifica
  viene registrato nel log e il controllo periodico resta attivo. Si tenta alla creazione, a
  ogni `hello` di un agente del tenant e a ogni giro di `stale_offers` di
  qualunque agente collegato del tenant (`assign_group_jobs`): un lavoro
  senza membri online aspetta in coda e scade come gli altri.
- **Riassegnazione: solo ciò che non può essere stato ricevuto.** Un lavoro di
  gruppo cambia agente solo se è `queued`, il file **non è mai stato
  scaricato** (`downloaded_at`) e il suo agente è offline oppure non ha
  confermato entro `PRINTHUB_REOFFER_AFTER` dall'ultima offerta. L'agente che
  non conferma viene escluso dalla scelta se c'è un'alternativa (altrimenti,
  essendo il più scarico, si riprenderebbe il lavoro). Un lavoro scaricato,
  `dispatched` o oltre resta al suo agente anche se va offline: con una
  dye-sub spostarlo vorrebbe dire rischiare la stampa doppia.
- **Download contro riassegnazione.** `download_job_file` verifica
  l'assegnazione e legge il file con il lock sulla riga del lavoro. Registra
  il primo download (`downloaded_at`, evento `downloaded`) solo se la lettura
  riesce, nella stessa transazione;
  `assign_group_job` ricontrolla `downloaded_at` e l'agente sotto lo stesso
  lock. Su PostgreSQL è `select_for_update`, su SQLite le scritture sono già
  serializzate da `BEGIN IMMEDIATE`. Delle due operazioni vince la prima: dopo
  il download il lavoro non si sposta, dopo la riassegnazione il vecchio
  agente riceve 404 sul file e i suoi `job.ack`/`job.update` vengono ignorati
  (il lavoro non è più suo), quindi non può stamparlo.
  L'assegnazione gira anche dentro `hello`, che tiene il lock sulla riga del
  proprio agente, e non blocca esplicitamente la riga dell'agente scelto. Su
  PostgreSQL però scrivere `job.agent_id` prende il lock implicito della FK
  (`FOR KEY SHARE`) sulla riga dell'agente scelto: con un `FOR UPDATE`, un
  `hello` e un giro di assegnazione (o due `hello`) si aspetterebbero a
  vicenda. Per questo **tutti i lock sulle righe `Agent` sono
  `select_for_update(no_key=True)`** (`FOR NO KEY UPDATE`, compatibile con
  `FOR KEY SHARE`): servono solo a serializzare chi modifica l'agente
  (`hello`, `sync_profiles`, `agent_connected`, `revoke_agent`,
  `create_job`), non a impedire che un lavoro lo referenzi. Un lock nuovo su
  una riga `Agent` deve seguire la stessa regola. Su SQLite `select_for_update`
  non genera SQL e le scritture sono serializzate da `BEGIN IMMEDIATE`.
  Se la revoca arriva subito dopo l'assegnazione, il lavoro resta a un agente
  revocato, che non può scaricarlo e vale come offline: il giro successivo lo
  riassegna.

### Consegna

Un lavoro arriva all'agente per **tre strade**, tutte via `pending_offers`, che
segna `offered_at` e registra un evento `offer_attempt`:

| Strada | Quando | Cosa ripropone |
|---|---|---|
| `hub_job_new` | notifica di `create_job` (solo se l'`hello` è già fatto) | quel lavoro |
| risposta all'`hello` | a ogni connessione | tutti i `queued` e `dispatched` |
| `resync_loop` → `stale_offers` | ogni `PRINTHUB_RESYNC_INTERVAL` s | prima riassegna i lavori di gruppo fermi del tenant, poi i `queued` mai proposti o proposti da oltre `PRINTHUB_REOFFER_AFTER` s |

Riproporre un lavoro è sempre sicuro: l'agente scarta i doppioni col suo
registro (§6). Per questo l'hub può permettersi di essere ridondante invece che
preciso.

L'agente scarica il file da `GET /agent/v1/jobs/<id>/file` (`download_job_file`:
solo l'agente assegnato, solo in `queued`/`dispatched`, solo se il file non è
già stato cancellato; il primo download si registra in `downloaded_at`), poi
risponde `job.ack` → `dispatched`.

### Stati (§4)

```
 queued ──► dispatched ──► spooled ──► completed | failed | canceled   (finali)
   │
   └──► expired   (finale, solo dall'hub)
```

- `_AGENT_TRANSITIONS` dice cosa può riportare l'agente: sempre in avanti, mai
  fuori da uno stato finale, saltare passaggi è ammesso (un agente può mandare
  direttamente `completed`). Il resto viene **ignorato e scritto nel log**, non
  rifiutato: un messaggio duplicato o in ritardo non deve far danni.
- Lo stesso stato ripetuto aggiorna `agent_seen_at`: è il "sono ancora vivo"
  del lavoro, su cui si basa il rilevamento dei lavori bloccati
  (`Job.stalled_filter`, `dispatched`/`spooled` senza riscontri da
  `PRINTHUB_JOB_STALLED_AFTER` s).
- Ogni transizione avviene in una transazione e lascia un `JobEvent`. Su
  PostgreSQL `select_for_update` blocca la riga, su SQLite `BEGIN IMMEDIATE`
  serializza le scritture. Lo storico di un lavoro si ricostruisce dagli eventi.
- `job.reject` con `busy` lascia il lavoro in coda (solo un evento); con
  qualsiasi altro codice lo fa fallire.

### Annullamento (`cancel_job`, §3.4)

- `queued` o `dispatched`: l'hub lo segna subito `canceled`.
- `dispatched` o `spooled`: l'agente riceve `job.cancel`. Per `spooled` lo
  stato resta com'è finché l'agente non riporta l'esito: solo lui sa se è
  riuscito a toglierlo dalla coda del sistema operativo.
- Stato finale: 409 `not_cancelable`.

### Scadenza

Solo i lavori `queued` scadono (un lavoro già consegnato è in mano all'agente).
`expire_overdue` gira **in modo pigro** su ogni lettura (`get_job`,
`jobs_by_client_ref`, `pending_offers`) e in più col comando `housekeeping`:
così un client non vede mai `queued` un lavoro già scaduto, anche se il cron
non è passato.

## 4. Notifiche e channel layer

- `notify.py` manda al gruppo `agent-<id>` messaggi `hub.*`, che Channels
  consegna ai metodi `hub_*` del consumer: `hub.job_new`, `hub.job_cancel`,
  `hub.close`.
- Partono **sempre in `transaction.on_commit`**: altrimenti il consumer, che
  legge il DB da un'altra connessione, potrebbe cercare un lavoro non ancora
  salvato e non trovarlo.
- Con un solo processo basta il layer in memoria. Con `WEB_CONCURRENCY > 1` la
  richiesta HTTP e la WebSocket dell'agente possono stare in processi diversi:
  serve `CHANNEL_LAYER_URL` (Valkey o Redis), e `settings.py` si rifiuta di
  partire senza.
- Qualunque notifica può andare persa (riavvio, layer giù): il controllo
  periodico nel consumer è la rete di sicurezza sia per i lavori
  (`stale_offers`) sia per la revoca (`agent_revoked`).

## 5. La connessione dell'agente (`consumers.py`, §5)

1. **`connect`**: token nell'header `Authorization` (un browser non può
   impostarlo su una WebSocket, quindi niente controllo dell'Origin). Token
   non valido → chiusura prima di `accept`, cioè handshake fallito con 403.
   Poi `group_add` e `agent_connected`: **vale l'ultima connessione**, la
   precedente riceve `hub.close` con `replaced` (4409).
2. **`hello`**: prima dell'`hello` sono ammessi solo `hello` e `ping`, il resto
   chiude con 4400. `services.hello` controlla la versione del protocollo e che
   questa sia ancora la connessione registrata (`connection_replaced`), poi:
   - `sync_profiles`: allinea i profili. Il nome è unico nel tenant: **il primo
     agente che lo dichiara lo tiene**, gli altri ricevono `profile_conflict`
     (a meno che il proprietario attuale non sia revocato, in tal caso il profilo
     viene ceduto al nuovo agente). Anche il nome di un gruppo vale come
     occupato (§3, gruppi). Un profilo malformato viene rifiutato da solo,
     senza bloccare gli altri; i profili non più dichiarati vengono cancellati e
     il nome torna libero.
   - `reconcile_in_flight`: applica gli stati dei lavori che l'agente aveva in
     corso prima di disconnettersi.
   - `welcome` + tutte le offerte in sospeso, poi parte `resync_loop`.
3. **Messaggi**: ogni handler è una riga verso `services`. I tipi sconosciuti
   si ignorano (§9): un agente più nuovo può mandare messaggi che questo hub non
   conosce. Un errore nel `resync_loop` (es. DB irraggiungibile) viene scritto
   nel log e si riprova al giro dopo, senza chiudere la connessione.
4. **`disconnect`**: azzera `channel_name` **solo se è ancora quella
   registrata**. Una connessione vecchia che si chiude dopo la nuova non deve
   far risultare l'agente offline.

`Agent.online` = connessione registrata + non revocato + `last_seen_at` entro
`PRINTHUB_AGENT_OFFLINE_AFTER` (ping, pong, `agent.status` lo aggiornano).

### Revoca di un agente

Tutte le strade (azione admin «Revoca», campo `revoked_at` modificato nella
scheda, eventuale codice futuro) passano da `services.revoke_agent`: salva
`revoked_at` e in `on_commit` manda `hub.close` → chiusura 4401. In più:

- La revoca elimina i profili dell'agente nella stessa transazione che salva
  `revoked_at`. I lavori già assegnati conservano agente, profilo e scadenza,
  tranne i lavori di gruppo ancora `queued` e mai scaricati: per la
  riassegnazione un agente revocato vale come offline e passano a un altro
  membro, se ce n'è uno disponibile. Un lavoro `dispatched` resta all'agente
  revocato anche se il download non è registrato.
  Una richiesta idempotente continua a restituire il lavoro esistente.
- I profili rimasti da revoche precedenti sono esclusi da `GET /api/v1/profiles`
  e la creazione di un nuovo lavoro restituisce `unknown_profile`. Un agente
  attivo dello stesso tenant può acquisire uno di questi profili al suo `hello`.
- `resync_loop` rilegge la revoca dal DB a ogni giro, nel caso la notifica vada
  persa (l'oggetto `self.agent` è quello caricato alla connessione e non la vede).
- `update_job`, `pending_offers`, `reject_job` e `agent_seen` ignorano un
  agente revocato: tra la revoca e la chiusura effettiva non cambia niente.
- `close_once`: notifica e controllo periodico possono arrivare in qualunque
  ordine, la chiusura parte una volta sola.
- Un agente riabilitato ridichiara i profili al prossimo `hello`.
- Revoca, sincronizzazione dei profili e salvataggio di un nuovo lavoro
  acquisiscono lo stesso lock sulla riga dell'agente. Il salvataggio verifica
  di nuovo la revoca e la disponibilità del profilo prima di scrivere il file.

## 6. Operatività e manutenzione

- **`manage.py housekeeping`** (da cron): scade i lavori, cancella i file oltre
  `PRINTHUB_FILE_RETENTION_DAYS` (i metadati restano, `file_purged_at`) e gli
  eventi oltre `PRINTHUB_EVENT_RETENTION_DAYS`. Scrive l'esito in
  `MaintenanceStatus` (riga unica): la dashboard segnala un giro fallito o
  troppo vecchio. `purge_files` non tocca `updated_at`, che vale come "ultima
  transizione di stato".
- **`/healthz`** risponde sempre se il processo è vivo; **`/readyz`** lancia
  `check_readiness` in un **sottoprocesso con timeout** (DB, scrittura su
  storage, giro sul channel layer), così una dipendenza bloccata non blocca il
  server. Il risultato resta in cache 5 secondi.
- **Dashboard operativa** (`/admin/operations/`): lavori filtrabili, presenza
  degli agenti, annullamento, ristampa. La ristampa passa da `create_job` con la
  API key originale, `source="admin"` e come `Idempotency-Key` il nonce di un
  token firmato mostrato nella pagina di conferma: un doppio clic non crea due
  ristampe.
- **Home dell'admin** (`/admin/`): `hub.sites.HubAdminSite` (attivo via
  `hub.admin_app.HubAdminConfig` in `INSTALLED_APPS`) aggiunge le statistiche di
  `hub/stats.py`: lavori per stato e per giorno su 7 o 30 giorni (`?periodo=`),
  in coda e bloccati adesso, agenti online. Sono aggregazioni con un numero
  fisso di query (3), globali come le liste dell'admin. Ogni parte segue il
  permesso della sua lista: le statistiche dei lavori richiedono `hub.view_job`,
  la card e la tabella degli agenti `hub.view_agent`; ciò che l'utente non può
  vedere non viene nemmeno calcolato, e senza nessuno dei due permessi la
  sezione non compare.
- Credenziali e tenant si creano solo da riga di comando (`create_tenant`,
  `create_api_key`, `create_agent`): il valore in chiaro si vede una volta sola.
  L'admin non permette di aggiungerli.

## 7. Webhook in uscita (estensione v2)

Opzionali: senza `WebhookDestination` non parte niente. Il formato del corpo e
della firma è nel README; qui c'è il percorso.

```
 services.record_event ──► enqueue_final ──► WebhookDelivery (outbox, stessa transazione)
                                                    │
 deliver_webhooks (worker) ── claim: lease 60 s + token ┘
        │
        └─► processo figlio `send_webhook <id> <token>` (timeout 20 s) ──► POST HTTPS firmato
                 │ codice di uscita: 0 / EXIT_TEMPORARY / EXIT_PERMANENT
                 ▼
        esito scritto solo se il token è ancora quello del lease ──► WebhookAttempt
```

- **L'outbox nasce con la transizione.** `enqueue_final` sta in `services`, non
  in `webhooks`: chi produce l'evento non dipende dal trasporto. Si accoda solo
  per `state_changed` verso uno stato finale, leggendo lo stato da
  `details["to"]` (la transizione registrata, non lo stato corrente). Un
  rollback non lascia consegne; il vincolo unico evento/destinazione e
  `ignore_conflicts` rendono innocuo un evento ripetuto.
- **Destinazioni per tenant**: tutte quelle abilitate del tenant del lavoro,
  senza API key o con la key del lavoro. In admin (solo superuser) tenant,
  API key e URL non si cambiano dopo la creazione: le consegne in coda puntano
  alla destinazione, cambiarla le manderebbe a un altro ricevente. Per un
  ricevente nuovo si crea una destinazione nuova.
- **Il worker non si blocca mai su un ricevente.** Ogni invio gira in un
  processo figlio con timeout; il lease scade dopo 60 s, così un worker morto
  libera la consegna. L'esito si scrive filtrando per `lease_token`: un figlio
  in ritardo dopo che un altro worker ha ripreso la consegna non sovrascrive
  niente. Una riconsegna dopo un crash è possibile: il ricevente deduplica per
  `X-PrintHub-Event`.
- **Uscita verso Internet, mai in LAN.** `validate_destination` vuole HTTPS
  sulla 443, host in `PRINTHUB_WEBHOOK_ALLOWED_HOSTS`, niente credenziali
  nell'URL. Al momento dell'invio il DNS viene risolto e basta un indirizzo non
  globale per rifiutare tutto (difesa dal DNS rebinding);
  `PinnedHTTPSConnection` si collega solo agli indirizzi validati, con il
  certificato verificato sull'hostname. Li prova alternando IPv6 e IPv4
  (`attempt_order`, la partenza ruota a ogni retry) e i tentativi di
  connessione si fermano dopo `CONNECT_BUDGET` (10 s): un IPv6 rotto che va in
  timeout non esaurisce i 20 s del figlio prima di arrivare a un IPv4. Il tetto
  non riserva tempo al resto (avvio, DNS, TLS, risposta): se il figlio supera
  comunque `SEND_TIMEOUT` viene terminato e la consegna si ritenta. I redirect non si
  seguono (un 3xx è un errore permanente).
- **Permanente o temporaneo.** Permanenti: configurazione non valida,
  certificato non valido, risposta 3xx/4xx diversa da 429, destinazione
  disabilitata. Temporanei: segreto mancante nell'ambiente, rete, timeout,
  altri errori TLS, 429, 5xx, figlio che non parte o va in crash. I temporanei
  si ritentano con backoff esponenziale (massimo 1 h) fino a
  `PRINTHUB_WEBHOOK_MAX_ATTEMPTS`.
- `housekeeping` cancella le consegne concluse (riuscite o fallite) oltre
  `PRINTHUB_WEBHOOK_RETENTION_DAYS`; quelle ancora pendenti restano.

## 8. Dove mettere le mani

- **Nuovo messaggio dall'agente**: funzione in `services`, handler di una riga
  nel dizionario di `receive_json`, test in `test_agent_ws.py` (logica in
  `test_services.py`), sezione in PROTOCOL.md.
- **Nuovo messaggio verso l'agente**: funzione in `notify`, metodo `hub_*` nel
  consumer, chiamata in `on_commit` da `services`.
- **Nuovo stato o transizione**: `Job.State`, `_AGENT_TRANSITIONS`, eventuali
  `FINAL_STATES`/`PENDING_STATES`/`STALLED_STATES`, PROTOCOL.md §4.
- **Nuova regola di business**: in `services`, mai in view/consumer/admin.
- **Nuovo evento verso i webhook**: condizione e payload in
  `services.enqueue_final`; la classificazione degli errori di invio in
  `webhooks.send`. Aggiornare il README (formato) e i test in `test_webhooks.py`.
- Questo file va aggiornato quando cambia un flusso o un invariante descritto
  qui, non per ogni modifica.
