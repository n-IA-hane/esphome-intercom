# Matrice delle responsabilità del PBX

Questa matrice riguarda il codice, non certifica un'esecuzione di test. Le prove
effettivamente eseguite, il loro albero Git, i blocchi di laboratorio e il collaudo
fisico devono essere identificati nel rapporto della consegna. Una prova presente
nel repository non diventa un risultato positivo senza la relativa esecuzione.

Il criterio di completamento è uno solo: ciascuna decisione appartiene a un
proprietario autorevole; ingressi e adattatori non ne mantengono un'altra versione.
Le righe seguenti includono sia la prima consegna sia il completamento successivo.
I nomi indicano moduli sotto `custom_components/voip_stack`, salvo i test.

## Le otto responsabilità

| Responsabilità | Proprietario autorevole | Ingressi e utilizzatori | Logica precedente eliminata | Differenze mantenute e motivo | Prove del comportamento e protezioni dei confini |
| --- | --- | --- | --- | --- | --- |
| **Sessione e partecipazioni** | `CallRegistry` / `SipEndpointRuntime`, `EndpointCallSession`, `CallLeg`; i claim appartengono alla sessione e all'indice degli account. | Ammissione SIP entrante, origine browser e automazioni, contatti condivisi e gruppi, forward, pickup, trasferimenti e Replaces, ingressi alle applicazioni e alla conferenza. I servizi e i WS risolvono partecipazioni esistenti. | `_LocalCall` e il registro separato browser↔browser; ricostruzione dell'autorità dai metadati storici o dalla cache della card; partecipazione implicita dedotta dalla sola etichetta `ha_softphone`. | Una stanza conserva più sessioni indipendenti. Un fork contiene più partecipanti candidati. Un Call-ID SIP identifica un dialogo e può differire dall'identità pubblica. Il trasporto browser non è un account aggiuntivo. | `test_browser_connection_session_ownership`, `test_call_identity`, `test_retired_participant_authority_ha`, `test_participant_context_ha`, test di account condivisi e conferenza. I gate del controllo e del modello di chiamata vietano il ritorno delle autorità eliminate. |
| **Controllo e handoff** | `CallControl` è l'autorità revocabile della sessione; `SessionHandoff` salva e ripristina il grafo e l'oggetto di controllo esatti. `ApplicationHandoff`, `RetainedTransfer`, `AnswerTransaction` preparano il loro specifico passaggio. | `parking.park_call` da servizio, REFER e routing; trasferimenti ciechi/assistiti browser e SIP; Replaces; ingresso/uscita dalle applicazioni; `call_pickup.run_pickup` e l'adattatore INVITE `incoming_pickup.prepare_incoming_pickup`, con lo stesso `PickupClaim`. | Le tre implementazioni `park_local_browser_call`, `park_browser_sip_call`, `park_established_sip_call`; il ciclo separato del pickup da slot; selezione operativa mediante confronti dell'etichetta `session.owner`; rami UAC/UAS nelle feature di parcheggio e trasferimento. | La prenotazione dello slot resta un lease. SIP INVITE e servizio HA forniscono offerte diverse alla stessa ammissione/settlement. `SipLegControl` possiede indirizzi, dialogo e segnalazione; i driver di partecipazione preparano il proprio ingresso e retirement. | `test_call_control_boundary` scandisce tutti i moduli di produzione; test di parcheggio/pickup/trasferimento verificano identità, rollback, direzioni e cleanup. `test_bridge_media_updates` respinge anche un controllo nuovo dello stesso tipo applicativo. |
| **Collegamenti media e applicazioni** | `MediaLeg` / `CallLeg.frame_transport` possiedono il trasporto permanente; `MediaConnection` e gli attachment esatti possiedono il collegamento. `PreparedMediaConnection` e le preparazioni dedicate portano quel collegamento al commit. | Browser↔browser, browser↔SIP, SIP↔SIP; forward e pickup; chiamate trattenute e Replaces; Assist, menu/IVR, parcheggio, code, paging, voicemail e conferenza. `LegMediaSignaling` / dispatcher UAS ricevono gli aggiornamenti del dialogo. | Coda `conference_queue`, `local_out`, worker WS dedicato alla conferenza e invio diretto `push_ha_audio`; percorso video pre-commit del bridge già risposto; renderer media paralleli nelle feature; reinstallazione della politica SIP in funzione del tipo di telefono. | RTP mantiene socket, RTCP, codec, ptime e direzioni; `FrameAudioPort` mantiene PCM e lease documento senza RTP finto. La stanza possiede membership, clock e mixer N−1. I codec delle leg e TX/RX restano indipendenti. | `test_conference_media_boundary`, `test_frame_audio_port`, `test_frame_audio_websocket`, `test_outbound_bridge_commit`, `test_local_offer_outcomes`, `test_source_video_updates_ha`, test di media accettati e video facoltativo. Chromium conferenza misura i tre mix con toni distinti; il caso browser→SIP parcheggiato resta una prova specifica, non sostituibile da questi test. |
| **Routing ed esecuzione** | Resolver/precedenza canonici; `ForwardOperation`, fork e applicazioni possiedono le rispettive politiche. `CallOrigin` e `CallPermissions` appartengono alla sessione; `DestinationSelection` appartiene alla scelta ed è conservata dalla partecipazione che ne deriva. | SIP registrato/trunk, servizio HA, automazioni, interno/menu con raccolta cifre, forward configurato, redirect remoto, REFER, trasferimento e pickup. Gruppi e account compongono offerte attraverso i driver. | `_collected_local_only`, il modulo della politica duplicata e i suoi dizionari privati; ricostruzione di una destinazione priva di contesto durante redirect o pickup; promozione implicita a origine interna; dispatch per tipo di telefono nelle politiche. | Una destinazione configurata è una scelta nuova del proprietario della configurazione. Un redirect remoto eredita la restrizione della scelta precedente. Il permesso della raccolta non elimina quello dell'account. Il trasporto DTMF verso un IVR esterno resta distinto dalla raccolta locale. | `test_routing_context_boundary`, `test_routing_selection`, `test_routing_selection_admission_ha`, test delle policy raccolte, dei contesti delle partecipazioni, di IVR esterni e della pausa DTMF. Test wire seguono scelta→gruppo/302→parcheggio→pickup e successivo REFER. |
| **Tentativo uscente** | `OutboundDial` in `outbound_dial`; `SipCallClient` mantiene la macchina di protocollo SIP. | Origine browser e completamento `outbound_lifecycle`; bridge entrante e `finish_bridge`; forward diretto, candidati del gruppo/fork, automazioni/paging, inviti alla conferenza e pickup nel fork. | INVITE in `softphone_originate` e `inbound_routing/bridge`; attese finali nei relativi lifecycle e nel commit media; i precedenti punti `.invite()` nelle feature. In produzione, chiamata INVITE e osservazione finale applicative sono ciascuna in un solo punto del driver. | `async_start_outbound_dial` restituisce il primo progresso e lascia il completamento asincrono allo stesso tentativo; `async_dial_outbound_leg` attende quel medesimo risultato per l'arbitro del fork. Non sono due tentativi o due lettori della risposta. | `test_outbound_dial_boundary` scandisce l'intero albero di produzione; `test_outbound_dial` copre timeout zero, progressi, cancellazione e gare risposta/scadenza; `test_outbound_dial_paths_ha` trattiene il finale sul filo e controlla che 180/183 siano già osservabili. |
| **Stato ed eventi** | Snapshot commessi del registro → `CallStatePublisher` → renderer `call_presentation` → scrittore HA. `TerminationIntent` fornisce la proiezione terminale. `CallActivity` e `MediaObservation` sono fatti, non payload UI. | Tutti i cambiamenti del registro, descrittori media, aggiornamenti SDP accettati, camera, applicazioni e fine chiamata. Gli eventi di stanza passano da `fire_call_occurrence`; ESPHome entra dall'adattatore delle osservazioni esterne. | `publish_*_projection` nelle feature; scritture manuali di stato/formati nella cache; pubblicazioni dirette sul bus dalle applicazioni; etichette come `conference_participant_joined` interpretate come stati terminali; coalescenza che poteva cancellare il 180 prima del 200. | Il renderer resta specifico della vista. Contatori, preferenze locali e telemetria non diventano stato della chiamata. Un evento applicativo ha il proprio tipo, insieme allo snapshot commesso. La richiesta di routing precede gli effetti della decisione. | Gate globale `test_call_projection_boundary`, `test_committed_projection_ha`, `test_group_call_matrix`, test reali di deadline e conferenza. Rilascio del claim e causa del partecipante sono atomici: una cancellazione non può apparire prima come forward. |
| **Cause e cleanup** | `TerminalReason`, `TerminationIntent`, `RouteAbortIntent`, servizio di terminazione e runtime dei task/risorse. Le conversioni esterne sono confini espliciti. | Risposte SIP, timeout del tentativo, BYE/CANCEL, servizi HA, esiti di applicazione, errori media, shutdown; retirement dei partecipanti e cleanup delle preparazioni. | Costruzione del motivo terminale da testo libero nel core; parsing diffuso delle frasi diagnostiche; chiusura senza controllo della generazione da callback obsolete; teardown concorrente nelle feature. | Stato UI, causa pubblica, SIP status, phrase e dettaglio diagnostico sono valori diversi. Il fallimento di un tentativo non termina necessariamente la conversazione. Le preparazioni chiudono solo risorse create e ancora possedute. | `test_terminal_cause_boundary`, `test_terminal_causes`, `test_terminal_causes_ha`, route-abort, endpoint-termination, cleanup e prove negative di generazione riusata. I costruttori del core rifiutano stringhe arbitrarie. |
| **Identità e autorizzazioni** | Sessione pubblica, CallLeg, claim account, controller HA e lease del documento, ciascuno nel proprio dominio. `control_session` risolve comandi; il lookup dei dialoghi risolve la segnalazione. | Card, Dashboard, popup, servizi HA, HTTP/WS audio/video, partecipanti SIP nativi, consultazione/trasferimento e reconnect. Il risultato di una chiamata deve derivare dall'operazione che l'ha creata. | Lookup di controllo da vecchia C2 verso C1; autorizzazione da cache o metadati di partecipanti già rimossi; riaccettazione del vecchio socket durante un handoff; ricreazione di una partecipazione dal solo nome del telefono. | C1 sopravvive e C2 è correlata come assorbita. Il dialogo SIP conserva i propri tag e Call-ID. La card usa l'identità HA autorizzata per controllare un account; non possiede password SIP né esegue REGISTER. Il documento e il WS hanno durate distinte. | Test di identità, privacy/account e controller handoff; `test_retired_participant_authority_ha` controlla revoche durante attesa e upgrade, comandi tardivi e C2; test Chromium di reload e concorrenza. I gate impediscono il ritorno delle cache come autorità operativa. |

## Le preparazioni rimaste hanno invarianti differenti

Non si elimina una preparazione per ridurre il numero delle classi. Devono restare
visibili la risorsa preparata e il proprietario che può pubblicarla:

- **Preparazione di codec/SDP:** ammette l'intero contratto accettato, prepara le
  risorse senza cambiare la connessione corrente, e compensa un'accettazione SIP
  quando il fallimento successivo lo richiede. Non avvia un altro tentativo di
  chiamata. Un 488/491, un'offerta non inviata, un'offerta superata e la perdita del
  dialogo conservano esiti distinti.
- **Preparazione dell'attachment:** cambia sincronicamente i consumer del
  trasporto esistente. Il rollback richiede l'identità dell'attachment installato;
  non può staccare un successore. I socket e le allocazioni trattenute restano
  posseduti dalla leg.
- **Handoff della sessione:** comprende partecipanti, claim, controllo, documenti,
  risorse e correlazione C1/C2. Il fallimento della pubblicazione ripristina il
  grafo e il controllo precedenti prima di esporre uno stato parziale.
- **Retirement della leg:** dopo il commit ritira soltanto il partecipante uscito.
  REFER/NOTIFY, BYE e CANCEL restano obblighi del suo proprietario di segnalazione.
  Un errore dopo il commit non fa risorgere il vecchio collegamento.
- **Prenotazione pickup/parcheggio:** protegge la risorsa contesa e l'offerta
  selezionata; non contiene un secondo algoritmo di forward o un secondo stato
  della chiamata. La scelta ereditata appartiene alla partecipazione sostituita.

## Confronto operativo con i PBX di riferimento

Le somiglianze sono criteri di progettazione, non equivalenze di API né risultati
di interoperabilità. Le differenze richieste dal prodotto hanno prove proprie.

| Logica di riferimento | Applicazione nel progetto | Precisazione |
| --- | --- | --- |
| Canale distinto dal bridge in Asterisk; channel leg e operazioni `uuid_bridge`/`uuid_park` in FreeSWITCH. | Partecipazione permanente, collegamento sostituibile; parcheggio conserva la leg trattenuta e il suo dialogo. | L'identità pubblica C1 stabile e l'assorbimento C2 sono il contratto di questo progetto. Non si presume che gli identificativi dei due PBX abbiano la stessa semantica. |
| Parking lot/space e recupero in Asterisk; `park`/`intercept` in FreeSWITCH. | Slot come prenotazione e applicazione di attesa; pickup ammette un nuovo partecipante alla conversazione esistente. | I diversi ingressi SIP/HA non giustificano politiche di parcheggio duplicate. Timeout zero e ritorno al parcheggiatore restano espliciti nel piano del prodotto. |
| Progress ed early media distinti dalla risposta; `pre_answer` distinto da `answer`. | Il driver pubblica provvisori e media utilizzabili senza attendere il finale. | La disponibilità audio non implica READY del documento browser né risposta SIP finale. Non si copia un timeout che cambia significato all'arrivo di 183. |
| ConfBridge e conferenza FreeSWITCH separano stanza, membri e parametri del mixer. | Un solo mixer N−1 con contratto PCM comune; rate/clock interni della stanza indipendenti dai trasporti dei membri. | La frequenza del mixer non uniforma codec, ptime o TX/RX delle leg. Nessun RTP artificiale viene introdotto per il browser. |
| Eredità esplicita delle variabili Asterisk; `set`/`export` e contesti FreeSWITCH. | Origine e permessi non diventano la destinazione; una selezione immutabile segue l'operazione e la partecipazione derivata. | Si eredita un oggetto con significato definito, non un dizionario di flag. Redirect, pickup e REFER non possono ampliare implicitamente l'autorità. |
| Cause tradotte e cause specifiche della tecnologia; eventi di channel distinti da quelli di bridge/applicazione. | Causa chiusa più SIP status/phrase originali; occorrenze applicative separate dallo stato commesso. | Non esiste una conversione biunivoca causa↔SIP. Un evento di stanza non può sembrare un fallimento della chiamata. |

Fonti primarie consultate:

- [Asterisk: Bridges](https://docs.asterisk.org/Fundamentals/Key-Concepts/Bridges/)
- [Asterisk: Call Parking](https://docs.asterisk.org/Configuration/Features/Call-Parking/)
- [Asterisk: Early Media and Progress](https://docs.asterisk.org/Configuration/Applications/Early-Media-and-the-Progress-Application/)
- [Asterisk: ConfBridge Configuration](https://docs.asterisk.org/Configuration/Applications/Conferencing-Applications/ConfBridge/ConfBridge-Configuration/)
- [Asterisk: Variable Inheritance](https://docs.asterisk.org/Configuration/Dialplan/Variables/Channel-Variables/Variable-Inheritance/)
- [Asterisk: Hangup Cause](https://docs.asterisk.org/Configuration/Miscellaneous/Hangup-Cause/)
- [FreeSWITCH: Dialplan applications](https://developer.signalwire.com/freeswitch/dialplan/dptools/)
- [FreeSWITCH: CLI/API operations](https://developer.signalwire.com/freeswitch/reference/cli-and-api/)
- [FreeSWITCH: Channel variables](https://developer.signalwire.com/freeswitch/reference/channel-variables/)
- [FreeSWITCH: Conferencing](https://developer.signalwire.com/freeswitch/applications/conferencing/)
- [FreeSWITCH: Events](https://developer.signalwire.com/freeswitch/programming/events-catalog/)

## Come verificare questa matrice

I gate attraversano ricorsivamente il codice di produzione: un nuovo modulo non
deve essere aggiunto manualmente per essere controllato. Le eccezioni hanno una
responsabilità dichiarata: parsing/configurazione, driver, protocollo, serializzazione
o osservazione esterna. Non autorizzano una seconda regia in quei moduli.

Il controllo del sorgente va accompagnato dai percorsi comportamentali: un gate
AST da solo non dimostra l'assenza di tutte le possibili implementazioni equivalenti.
La revisione indipendente deve controllare anche i rami asincroni, gli ingressi
meno frequenti, i fallback e i cleanup. I difetti trovati in tali rami durante il
completamento vanno conservati come prove rosse e regressioni corrette, non nascosti
nel totale dei test verdi.

Il confine media attraversa tutti i moduli, compresi quelli nuovi e annidati.
Le eccezioni dichiarano il trasporto, il contratto o l'ingresso che possiedono;
le viste possono leggere i formati ma non costruire trasporti o modificarli.
Anche i callback permanenti hanno proprietari espliciti. Non resta un elenco
delle sole feature migrate. Il confine del core controlla ricorsivamente anche
i sottopacchetti e una prova negativa introduce un nuovo modulo annidato.

## Ingressi e gare verificati durante la chiusura

`test_browser_source_parking_ha` copre anche la chiamata diretta browser→SIP
parcheggiata dal telefono ricevente. Il driver del browser prepara la stessa
operazione comune; la vera leg SIP resta SIP/callee. La prova attraversa il
worker audio WS e un peer UDP prima del parcheggio, durante l'applicazione e
dopo il recupero da un secondo SIP. Un errore prima del commit conserva controllo,
dialogo e PCM originali. Il ripristino di un pickup fallito non può reinstallare
un controllo revocato, anche quando il successore conserva slot e applicazione.

`test_browser_attachment_rollback_ha` verifica che un vecchio rollback non
sovrascriva l'attachment preparato da un successore. Il confronto riguarda
l'oggetto posseduto, non soltanto il nome della risorsa o l'identità della chiamata.
Il worker mantiene separati il binding già commesso e lo slot preparato: il
rollback ripristina il primo senza riscrivere il secondo. La prova fa attraversare
PCM reale anche mentre il successore è ancora soltanto preparato.

`test_retained_browser_video_ha` trattiene il vero worker video dopo il 200 SIP:
l'audio duplex e il risultato del forward devono essere già disponibili. Successo,
errore del worker, errore di pubblicazione, subentro e retirement del connettore
conservano l'intero SDP accettato e l'attachment audio ancora posseduto. La risposta
UAS continua a preparare integralmente il proprio contratto; la cancellazione
del lavoro locale facoltativo non interrompe una negoziazione SIP da risolvere.

`ApplicationHandoff` cattura l'autorità del collegamento commesso prima che la
pubblicazione possa eseguire un osservatore. Un errore o una cancellazione del
retirement non può liberare lo slot o terminare la sessione già adottata da un
pickup, anche quando il successore conserva temporaneamente la stessa
applicazione e gli stessi media. Il controllo riguarda gli oggetti effettivi,
non soltanto la generazione della chiamata.

La partenza del browser è pubblicata nello stesso commit del parcheggio. Il
retirement conserva soltanto gli owner dei documenti precedenti, catturati prima
del cambio e inclusi nei quattro snapshot di rollback della sorgente SIP. Non
rilegge il dizionario endpoint/chiamata, che può già indicare una nuova connessione.
Le sette varianti di `test_late_park_finish_cannot_terminate_or_release_successor_pickup`
coprono slot adottato, risposta, errori, cancellazione e riammissione della stessa
card; verificano PCM, RTP/RTCP e cleanup. I contratti UI provano inoltre che la
stessa card può completare il pickup e scambiare media mentre il vecchio
retirement è ancora sospeso. I comandi camera della partecipazione uscita
rimangono innocui.

Le prove di laboratorio prive di Baresip operativo non qualificano le tre varianti
del browser che recupera il SIP parcheggiato. Un risultato storico senza tree non
qualifica questo sorgente. Nessun risultato software sostituisce P4, WS3, citofono
e trunk dell'impianto reale.
