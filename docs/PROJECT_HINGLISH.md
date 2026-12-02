# Incident Copilot: poora project Hinglish mein, step by step

Ye file isliye hai taaki tum project ko shuru se end tak apne shabdon mein samjha sako: interview mein, demo mein,
ya kisi dost ko. Har step mein 5 cheezein hain: **kya banaya**, **kyun banaya**, **kaise kaam karta hai**,
**kaun si files**, aur **interview mein ek line**.

---

## Pehle ek kahani: project kya karta hai?

Socho ek online shop hai. Raat ke 3 baje database atak jaata hai aur customers ke order fail hone lagte hain.
Normally ek engineer (on-call) ka phone bajta hai. Wo neend mein uthta hai, Grafana kholta hai, logs padhta hai,
runbook dhoondhta hai, problem dhoondhta hai, fix karta hai, aur agle din postmortem likhta hai.

**Incident Copilot ye sab kaam AI se karwata hai:**

1. Alert aaya → incident ban gaya
2. AI khud investigate karta hai: metrics, logs, traces, database (sirf padh sakta hai, kuch badal nahi sakta)
3. Team ke runbooks aur purane postmortems padhta hai (RAG)
4. Root cause batata hai, saboot (evidence) ke saath
5. Safe fix propose karta hai, aur **insaan ke approve karne ke baad hi** lagata hai
6. Check karta hai ki shop theek ho gayi
7. Postmortem likhta hai (facts code likhta hai, sirf language AI likhta hai)

Aur ye sab **durable** hai (Temporal): beech mein AI ka worker crash ho jaaye toh wahi se continue karta hai jahan
ruka tha. Aur hum **measure** karte hain ki AI kitni baar sahi tha (chaos lab + answer key).

### Pura project ek nazar mein

| Step | Naam | Ek line mein |
|---|---|---|
| 1 | Shop | Ek chhoti online dukaan jo hum todenge |
| 2 | Observability | Dukaan ki "aankhein": metrics, logs, traces |
| 3 | Chaos lab | Dukaan ko jaan-boojh kar todna, answer key ke saath |
| 4 | Alerting | Dukaan khud alarm bajaati hai → incident banta hai |
| 5 | AI agent | LLM jo tools use karke root cause dhoondhta hai |
| 6 | Temporal | Agent ko crash-proof aur long-running banana + human approval |
| 7 | RAG | Agent ki yaaddaasht: runbooks aur purane postmortems |
| 8 | Postmortem | Incident ke baad report, jisme AI jhooth na bol sake |
| 9 | Console UI | Ek page jahan se pura demo ho jaaye |
| 10 | Evaluation | Number mein proof: AI kitni baar sahi tha |
| 11 | Packaging | README, architecture, demo script, resume |

---

## Step 1: Shop (the system under test)

**Kya banaya:** Ek chhoti online shop, 6 containers mein:

| Service | Kaam |
|---|---|
| `gateway` (port 8000) | Bahar ka darwaaza. Customer yahan request bhejta hai, ye `orders` ko call karta hai |
| `orders` | Order ko Postgres mein save karta hai, phir `payments` ko call karta hai |
| `payments` | Ek nakli "bank" ko call karta hai, Redis mein idempotency key rakhta hai (same payment do baar na ho) |
| `postgres` | Database |
| `redis` | Fast cache |
| `loadgen` | Nakli customers: har second 5 checkout |

**Kyun:** AI ko test karne ke liye ek asli jaisa system chahiye tha jo toota ja sake. Khud banaya taaki har failure
humein pata ho kyun hua. `loadgen` isliye hai ki traffic hamesha chalta rahe. Bina traffic ke koi error dikhega hi nahi.

**Important details:**
- Har service **JSON logs** likhti hai, aur har log mein `trace_id` hota hai. Isse ek request ko teeno services mein follow kar sakte hain.
- `orders` mein **connection pool** hai: sirf 5 database connections, 2 second tak wait. Database atka toh pool khaali ho jaata hai → `PoolTimeout` error.
- Har service start hote hi "service started" log mein apni config likhti hai. Bad deploy pakadne ke liye ye sabse bada clue hai.

**Files:** `services/` (gateway, orders, payments, loadgen, `common/logging_setup.py`), `docker-compose.yml`, `services/Dockerfile`

**Interview line:** "Maine ek 3-service microservice shop banaya jisme structured logs aur trace IDs hain, taaki
agent ke paas realistic data ho."

---

## Step 2: Observability (agent ki aankhein)

**Kya banaya:** Teen tarah ka data, aur use dekhne ke tools:

| Cheez | Tool | Kya batata hai | Example |
|---|---|---|---|
| **Metrics** (numbers) | Prometheus | Kitna, kitni baar, kitna slow | "gateway par 40% requests fail ho rahi hain" |
| **Logs** (text) | Loki + Alloy | Exactly kya hua | "database insert failed (PoolTimeout)" |
| **Traces** (request ki yatra) | Jaeger (OpenTelemetry) | Request kahan kahan gayi, kahan atki | gateway → orders (2 s) → payments (timeout) |
| **Dashboard** | Grafana | Sab ek jagah | Graphs |

**Kyun:** Insaan bhi bina data ke debug nahi kar sakta, AI bhi nahi. Ye teeno milke batate hain *kya* hua (metrics),
*kyun* hua (logs), aur *kahan* hua (traces).

**Kaise kaam karta hai:**
- Har service `/metrics` par numbers deti hai: `http_requests_total`, `http_request_duration_seconds` (latency), `dependency_errors_total` (kis dependency se kaunsa error), `db_pool_*` (pool kitna bhara hai). Prometheus har 5 second mein inhe padhta hai (scrape).
- **Alloy** Docker se containers dhoondhta hai aur unke logs Loki ko bhejta hai. Humne discovery har 5 s kar di (default 1 min tha), kyunki jaldi restart hone wale container ke startup logs miss ho rahe the.
- OpenTelemetry har request ka trace Jaeger ko bhejta hai.

**Bug jo mila:** gateway mein error count karne wali line `raise` ke **baad** thi, toh wo kabhi chalti hi nahi thi.
Testing se pakda gaya.

**Files:** `services/common/observability.py`, `observability/prometheus.yml`, `observability/alloy.config`, `observability/grafana/`

**Interview line:** "Metrics, logs aur traces teeno ek trace_id se jude hain, aur yahi agent ke tools ka data source hai."

---

## Step 3: Chaos lab (jaan-boojh kar todna)

**Kya banaya:** 8 faults jo shop ko asli tareeke se todte hain, aur har baar sahi jawab ek **answer key** file mein
likhte hain.

| Fault | Asli cause | Kiske jaisa dikhta hai (look-alike) |
|---|---|---|
| `postgres_down` | postgres band | `db_table_lock` (dono mein PoolTimeout) |
| `db_table_lock` | ek batch job ne table lock kar di | `postgres_down` |
| `redis_down` | redis band | `redis_hang` |
| `redis_hang` | redis freeze (pause) | `redis_down` |
| `payments_down` | payments service band | `bad_config_deploy` |
| `bad_config_deploy` | orders ki config mein typo (`payment:8002`, "s" missing) | `payments_down` |
| `gateway_timeout_misconfig` | gateway ka timeout galat set | orders slow hai jaisa dikhta hai |
| `slow_bank_api` | bahar ka bank slow | timeout galat set jaisa |

**Kyun:** "Mera AI kaam karta hai" bolna aasaan hai, **prove** karna mushkil. Answer key se hum AI ke jawab ko
check kar sakte hain. **Look-alike pairs** sabse important hain: ek pattern ratne wala AI unme confuse hoga, sirf
saboot follow karne wala AI sahi jawab dega.

**Kaise kaam karta hai:** `chaos.py` Docker commands chalata hai (container stop/pause, galat env ke saath redeploy,
`LOCK TABLE` wala psql), fault ko kuch der chalne deta hai, phir sab theek kar deta hai (`docker compose up -d`).
Answer key `chaos/ground_truth/incidents.jsonl` mein jaati hai. **AI isse kabhi nahi dekhta.**

**Bug jo mila:** Windows par Python `docker` nahi dhoondh pa raha tha (WinError 2). Fix: `shutil.which()` aur Docker
Desktop ke install folders ka fallback.

**Files:** `chaos/chaos.py`, `chaos/chaos_server.py` (console ke buttons ke liye), `chaos/ground_truth/incidents.jsonl`

**Interview line:** "8 faults ka chaos lab with answer key, jisme look-alike pairs hain taaki AI pattern-matching se nahi,
evidence se jawab de."

---

## Step 4: Alerting (shop khud alarm bajaati hai)

**Kya banaya:** Prometheus alert rules → Alertmanager → hamara webhook receiver, jo alerts ko **incident** mein badalta hai.

**Do tarah ke alerts:**
- **Symptom alerts** (user ko kya mehsoos hua): `GatewayHighErrorRate`, `GatewayHighLatency`
- **Cause alerts** (andar kya toota): `DependencyErrors`, `ServiceDown`, `DBPoolExhausted`

Har rule mein `for:` hai, jaise "1 minute tak lagatar ho tabhi alert". `ServiceDown` ke liye 1 min, taaki normal
restart par koi pareshaan na ho.

**Alertmanager** saare alerts ko ek group mein daalta hai (`group_by: []`). Matlab ek problem = ek incident, 5 alerts
= 5 incidents nahi.

**Receiver (`agent/receiver.py`) ke smart kaam:**
- **Deduplication:** same alert (same fingerprint) dobara aaye toh naya incident nahi banta
- Purane resolved alerts naye incident mein nahi ghuste
- Har alert ki **pehli description** yaad rakhta hai. Alertmanager description har update par badal deta hai, aur hum peak value chahte hain, end wali nahi.
- Agar pichle incident ka workflow khatam ho chuka hai aur naye alerts aaye, toh **naya incident** banta hai

**Kyun:** Asli company mein bhi AI ko trigger alert se hi milta hai. Aur bina grouping/dedup ke AI ek hi problem ko 5
baar investigate karega aur free quota khatam kar dega.

**Bug jo mila:** `DBPoolExhausted` galat value dikha raha tha. PromQL mein `and` ke operands ka order ulta tha.

**Files:** `observability/alert_rules.yml`, `observability/alertmanager.yml`, `agent/receiver.py`

**Interview line:** "Symptom aur cause alerts alag hain, Alertmanager unhe ek incident mein group karta hai, aur
receiver dedup karke har incident ke liye ek hi investigation start karta hai."

---

## Step 5: AI agent (asli dimaag)

**Kya banaya:** Ek **ReAct agent**: LLM sochta hai → tool chalata hai → result dekhta hai → phir sochta hai.
Max 12 LLM calls.

**Agent ke 6 tools (sab read-only):**

| Tool | Kya karta hai |
|---|---|
| `service_overview` | Har service ka error rate, latency, pool status ek saath |
| `query_metrics` | Koi bhi PromQL query |
| `search_logs` | Loki se logs, **grouped** ("x150 database insert failed (PoolTimeout)") taaki context na bhare |
| `get_traces` | Jaeger se trace tree |
| `check_dependency` | Postgres/Redis ko **live** check karo, jaise kaunsi query lock pakad ke baithi hai (`pg_stat_activity`) |
| `search_knowledge` | Runbooks aur postmortems mein search (Step 7) |

**Final jawab** ek fixed format (`submit_diagnosis` tool) mein aata hai: service, category (8 fixed values mein se),
summary, evidence, **ruled out** hypotheses (kya nahi hai aur kyun), confidence, suggested fix. Fixed format isliye
ki use answer key se automatically compare kar sakein.

**LLM layer (`llm.py`), free tier ke liye:**
- **Fallback chain:** Gemini → Groq → OpenRouter → Ollama. Sab OpenAI format bolte hain, toh ek hi client sabse baat karta hai.
- **Circuit breaker:** ek provider fail hua (jaise 429 rate limit) toh 60 second ke liye use skip karo, agla try karo.
- Gemini ke "thought signatures" jaise provider-specific quirks handle kiye.

**Prompt mein kya hai:** architecture aur general SRE heuristics ("PoolTimeout matlab DB down, locked, ya pool chhota",
"restart ke baad startup config check karo"). **Faults ki list nahi.** Agent ko sochna sikhaya, jawab ratwaye nahi.

**Context compaction:** purane tool results chhote kar diye jaate hain taaki tokens bachein.

**Pehla asli result:** `bad_config_deploy` mein agent ne startup log mein typo `payment:8002` khud dhoondh liya ✅

**Files:** `agent/investigator.py`, `agent/tools.py`, `agent/llm.py`, `agent/investigate.py`

**Interview line:** "Logs seedha LLM ko nahi diye. Tools diye, taaki model wahi maange jo chahiye. Output structured
hai, isliye score kar sakte hain."

---

## Step 6: Temporal (durable, long-running agent)

**Problem:** Ek investigation 5-12 LLM calls leti hai, phir 1 ghanta insaan ke approval ka wait kar sakti hai. Agar
beech mein process crash ho gaya toh? Normal Python script mein sab kaam gaya, aur paid/limited LLM calls dobara
karni padengi.

**Solution: Temporal.** Ye har step ka record (event history) database mein save karta hai. Worker crash ho, naya
worker aaye, wo history **replay** karta hai (purane results dobara use, LLM ko dobara call nahi) aur agle step se
continue karta hai.

**Do concepts samajhne zaroori hain:**
- **Workflow** = plan / flow. Isme koi side effect nahi hona chahiye (no network, no clock, no random). Isko **deterministic** kehte hain, kyunki replay mein same result aana chahiye.
- **Activity** = asli kaam: har LLM call (`llm_step`), har tool call (`tool_step`), health check, fix, file likhna. Ye fail ho toh Temporal retry karta hai.

**Incident workflow ka flow:**

```
Incident khula
  → 20 s wait (durable timer)
  → TRIAGE: abhi bhi toota hai? Nahi → band (quota bachao, chhota blip tha)
  → INVESTIGATE (ReAct loop, har step ek activity)
  → Safe fix hai? (jaise blocking DB session khatam karna)
       Haan → insaan ka APPROVE signal ka wait (max 1 ghanta)
              approve → fix lagao | reject/timeout → sirf suggestion
  → RECOVERY: health check har 30 s, 2 baar lagatar healthy = theek
  → POSTMORTEM likho
```

**Temporal ke features jo use kiye:**
- **Signals:** `approve`, `reject` (bahar se workflow ko message bhejna)
- **Queries:** `status`, `progress` (workflow se poochna "kahan tak pahuncha?", console yahi dikhata hai)
- **Durable timers:** 1 ghanta wait bhi crash-safe hai
- **Workflow ID = incident ID:** same incident ke liye galti se bhi do investigation start nahi ho sakti
- **RetryPolicy + `next_retry_delay`:** agar saare LLM providers rate-limited hain, toh activity Temporal ko exactly batati hai kab retry karna hai

**Demo:** investigation ke beech worker ko kill karo (`docker compose kill incident-worker`), phir start karo. Wo
wahi se continue karta hai ✅

**Seekha (mushkil tareeke se):** workflow ka code badla toh purane chal rahe workflows replay mein fail ho gaye
(**non-determinism error**). Production mein iske liye Temporal ka patching / worker versioning hota hai. Humne status
API mein fallback daala aur purane workflows terminate kiye.

**Files:** `agent/workflows.py`, `agent/activities.py`, `agent/worker.py`

**Interview line:** "Har LLM aur tool call ek Temporal activity hai. Worker crash hone par history replay hoti hai, LLM
calls repeat nahi hoti, aur human approval durable signal se aata hai."

---

## Step 7: RAG (agent ki yaaddaasht)

**Kya banaya:** Agent team ke **runbooks** (8) aur **purane postmortems** padh sakta hai, aur unhe cite karta hai.

**Kaise kaam karta hai:**
1. **Chunking:** har Markdown file ko `##` section ke hisaab se tukdon mein todo. Timeline tables skip kiye, kyunki unme alert text same-to-same repeat hota tha aur wo galat cheezon ko upar le aate the.
2. **Hybrid search:**
   - **BM25** (keyword search): exact words jaise `PoolTimeout` ke liye best
   - **Embeddings** (meaning search, `gemini-embedding-001`): "database atak gaya" aur "lock contention" ko similar samajhta hai
   - **Reciprocal Rank Fusion (RRF):** dono ki ranking ko jod do (score calibration ki zaroorat nahi)
3. **Citations:** har chunk ka ID hota hai, agent diagnosis mein reference deta hai.
4. Embeddings content-hash se cache hote hain, aur embedding API na ho toh sirf BM25 chalta hai.

**Pipeline RAG + Agentic RAG:**
- Pehle sirf tool tha (`search_knowledge`), par Groq ka model prompt ke bolne ke baad bhi search karta hi nahi tha.
- Fix: **pehli LLM call se pehle code khud search karta hai** (cause alerts ko query bana ke) = pipeline RAG. Tool bhi rakha follow-up ke liye = agentic RAG.

**Learning loop:** incident ke baad postmortem **insaan review karke publish** kare, tabhi wo knowledge base mein jaata
hai. Galat diagnosis wala postmortem memory ko "poison" kar dega (isiliye humne "unknown" wala postmortem hataya).

**Files:** `agent/knowledge.py`, `knowledge/runbooks/`, `knowledge/postmortems/`

**Interview line:** "BM25 exact identifiers ke liye, embeddings meaning ke liye, RRF se merge. Retrieval automatic
hai kyunki prompt instructions guarantee nahi hoti."

---

## Step 8: Postmortem (jisme AI jhooth na bol sake)

**Kya banaya:** Incident khatam hone par blameless postmortem automatically banta hai.

**Main idea: facts code likhta hai, sirf language LLM likhta hai.**

| Hissa | Kaun likhta hai |
|---|---|
| Timeline (alerts, restart, pehla error, workflow stages) | Code |
| Kitni der chala, detection lag, **peak impact** (error %, p95, failed requests) | Code + Prometheus |
| Recovery kaise hui (agent ne fix kiya ya bahar se hua) | Code |
| Summary, impact text, what went well/wrong, action items | LLM (sirf diye gaye facts se) |
| Fact-check | Code: "naya alert add karo" jaisa claim, jab wo alert pehle se hai, toh **⚠️ Review** flag |

Flag wala draft publish karne par **409 error**. Pehle insaan theek kare.

**Bugs jo mile (aur yahi interview ki best stories hain):**
- LLM ne likha "team ne redeploy kiya", jo hua hi nahi tha → `how_recovered` fact + prompt rule
- Error rate 12% likha jabki peak 100% tha (Alertmanager description har update par overwrite karta hai) → pehli description + Prometheus se peak impact
- LLM ne ek "missing alert" invent kiya jo actually fire hua tha → code fact-check + publish block

**Files:** `agent/postmortem.py`, receiver ke `/incidents/{id}/postmortem` aur `/publish` endpoints

**Interview line:** "Prompt rules request hain, guarantee nahi. Isliye numbers code se aate hain aur code hi claims
check karta hai."

---

## Step 9: Console UI (demo ke liye ek page)

**Kya banaya:** `http://localhost:8080` par ek page (plain HTML/CSS/JS, koi framework nahi), 3 tabs:

- **Incident:** shop ki health (green/red), live chart, "Break" buttons (faults), incident ka stepper (Triage → Investigating → Approval → Recovery → Postmortem), agent ke live steps, diagnosis card + answer key se match, Approve/Reject, postmortem
- **Knowledge base:** search karke dekho RAG kya laata hai
- **Evaluation:** latest eval run ke results

**Chaos controller** (`chaos_server.py`, `127.0.0.1:8090`) tumhare laptop par chalta hai, kyunki Docker commands
container ke andar se nahi, laptop se chalne chahiye. Isme "Kill AI worker" aur "Start worker" buttons bhi hain
(durability demo).

**Kyun:** Terminal ke 4 windows aur curl commands se demo samjhana mushkil tha. Recruiter ko 2 minute mein sab dikhna chahiye.

**Files:** `agent/static/` (index.html, styles.css, app.js), `chaos/chaos_server.py`

---

## Step 10: Evaluation (number mein proof)

**Kya banaya:** `eval/run_eval.py`, jo automatically:
1. Ek fault inject karta hai
2. Incident ka wait karta hai (laptop aur containers ki **clock skew** correct karke)
3. **Same incident** ko do baar investigate karta hai: **knowledge base ke saath** aur **bina** = **paired ablation**
4. Shop theek karta hai
5. Answer key se score karta hai: service sahi? category sahi? Plus detection time, LLM calls, tokens

**Paired ablation kyun:** agar RAG wala run ek incident par aur bina RAG wala doosre par chale, toh farak incident ka
bhi ho sakta hai. Same incident par dono chalane se sirf RAG ka asar dikhta hai.

**Free tier ke liye:**
- Eval ke time normal auto-investigation **pause** hoti hai (`settings.json`), taaki ek incident do baar investigate na ho
- `--run-id` se **resume** kar sakte ho: aaj 3 faults, kal baaki, same run mein jud jaate hain

**Output:** `eval/results/<run>.md` (report) aur `agent/data/eval/<run>-summary.json`. Console ka Evaluation tab bhi dikhata hai.

**Files:** `eval/run_eval.py`, `eval/results/`

**Interview line:** "Main accuracy claim nahi karta, measure karta hoon: 8 faults, answer key, aur RAG ke saath vs bina
paired ablation."

---

## Step 11: Packaging

**Kya banaya:**
- `README.md`: pitch, diagrams, results, quick start
- `docs/ARCHITECTURE.md`: har decision ka "kyun"
- `docs/DEMO.md`: 3 minute video script
- `docs/RESUME.md`: resume bullets + 10 interview Q&A
- ye file 🙂

**Kyun:** Recruiter code nahi padhta, README padhta hai. Achha project bina achhe README ke adha dikhta hai.

---

## Ek incident ki poori yatra (demo mein ye bolna)

`db_table_lock` ka example:

1. Chaos lab ek "nightly_report_job" chalata hai jo `orders` table ko lock kar deta hai.
2. `orders` database mein likh nahi paata → pool ke 5 connections atak jaate hain → `PoolTimeout` → gateway par 5xx errors.
3. Prometheus: `GatewayHighErrorRate`, `DBPoolExhausted`, `DependencyErrors` alerts fire. Alertmanager ne group karke webhook bheja.
4. Receiver ne incident banaya → Temporal workflow start (ID = incident ID).
5. 20 s baad triage: abhi bhi toota hai → investigate.
6. Code ne runbooks search kiye ("orders-db-pool-timeout", "postgres-down"...).
7. Agent: `service_overview` → `search_logs` (PoolTimeout) → `check_dependency postgres` → **postgres chal raha hai, par `nightly_report_job` ne ACCESS EXCLUSIVE lock pakda hua hai.**
8. Diagnosis: `postgres / lock_contention`, confidence 0.97. Ruled out: "postgres down", kyunki postgres reachable tha.
9. Safe fix: blocking session terminate karo → insaan ne **Approve** dabaya.
10. Fix laga → 2 healthy checks → recovered.
11. Postmortem bana (facts code se, prose LLM se), review karke publish → agla aisa incident aur jaldi solve hoga.

Asli run mein: alert fault ke 50 s baad aaya, root cause 2 min 11 s mein mila, 5 LLM calls, ~10k tokens.

---

## Chhoti dictionary (shabd jo interview mein aayenge)

| Shabd | Matlab |
|---|---|
| On-call | Jo engineer us waqt production ki problem ke liye zimmedaar hai |
| Incident | Production mein problem jisse users affected hain |
| Root cause | Asli wajah (symptom nahi) |
| Runbook | "Ye problem ho toh ye karo" wali guide |
| Postmortem (blameless) | Incident ke baad report, insaan ko blame kiye bina, system sudharne ke liye |
| SRE | Site Reliability Engineering |
| p95 latency | 95% requests isse kam time mein poori hoti hain |
| Idempotent | Do baar karo toh bhi result ek hi (jaise session kill karna) |
| ReAct | Reason + Act: socho, tool chalao, dekho, repeat |
| RAG | Retrieval-Augmented Generation: LLM ko jawab se pehle relevant documents dena |
| BM25 | Keyword-based search ranking |
| Embedding | Text ko numbers (vector) mein badalna taaki meaning compare ho sake |
| RRF | Do rankings ko jodne ka simple formula: 1/(60 + rank) |
| Durable execution | Crash ke baad bhi wahi se continue |
| Determinism | Same input → same output, replay ke liye zaroori |
| Signal / Query (Temporal) | Workflow ko message bhejna / workflow se state poochna |
| Circuit breaker | Fail ho rahi service ko kuch der ke liye skip karna |
| Ablation | Ek hissa hata ke dekhna ki uska kitna asar tha |
| Ground truth | Sahi jawab (answer key) |
| Chaos engineering | System ko jaan-boojh kar todna taaki kamzoriyan pata chalein |

---

## Agar koi pooche "isme sabse unique kya hai?"

1. **Measured, not claimed:** answer key + look-alike faults + paired ablation. Zyaadatar AI projects bas demo dikhate hain.
2. **Durable agent:** Temporal par, crash-safe, human approval ke saath. Production-grade soch.
3. **Hallucination ke against engineering:** structured output, facts by code, code fact-check. Sirf prompt par bharosa nahi.
4. **Free tier par chalta hai:** fallback chain, circuit breaker, triage, quota-aware retries.
5. **Asli bugs ki kahaniyan:** har step mein testing se bug mile aur fix hue. Interviewer ko yahi sunna hota hai.
