# Incident Copilot padhne ka plan (step by step)

`PROJECT_HINGLISH.md` batata hai ki project **kya** karta hai. Ye file batati hai ki code **kis order mein padhna hai**,
har file mein **kya dhyan se dekhna hai**, aur har step ke baad **khud ko check kaise karna hai**.

**Rule:** ek step khatam karo, uske sawaalon ka jawab bina code dekhe do, tabhi agla step shuru karo.
Pura code lagbhag 5,400 lines ka hai; is plan se 8-10 sittings (1-1.5 ghante each) mein ho jaata hai.

| Step | Topic | Files | Time |
|---|---|---|---|
| 0 | Bada picture | README, ARCHITECTURE, PROJECT_HINGLISH | 1 sitting |
| 1 | Shop (jo tootegi) | `services/` | 1 sitting |
| 2 | Observability + alerts | `observability/`, `docker-compose.yml` | 1 sitting |
| 3 | Chaos lab (todna) | `chaos/` | 1 sitting |
| 4 | Alert → incident | `agent/receiver.py` (sirf `/alerts`) | 0.5 sitting |
| 5 | AI agent ka dimaag (ReAct) | `agent/investigator.py`, `agent/tools.py` | 2 sittings |
| 6 | LLM fallback | `agent/llm.py` | 0.5 sitting |
| 7 | Temporal (durable workflow) | `agent/workflows.py`, `agent/activities.py`, `agent/worker.py` | 2 sittings |
| 8 | RAG (yaaddaasht) | `agent/knowledge.py`, `knowledge/` | 1 sitting |
| 9 | Postmortem | `agent/postmortem.py` | 1 sitting |
| 10 | Console UI | `agent/receiver.py` (baaki APIs), `agent/static/` | 0.5 sitting |
| 11 | Evaluation | `eval/run_eval.py` | 1 sitting |
| 12 | Revision: ek incident shuru se end tak | sab | 1 sitting |

---

## Step 0: Bada picture (code mat kholo abhi)

**Padho:** `README.md` → `docs/ARCHITECTURE.md` → `docs/PROJECT_HINGLISH.md` (sirf "Pehle ek kahani" aur table).

**Kaagaz par banao:** 3 dabbe: **Shop**, **Observability**, **AI agent**. Unke beech arrows: kaun kisko data bhejta hai?
README ka sequence diagram dekh kar ek incident ke 8-10 steps apne shabdon mein likho.

**Check:**
- Agent shop ko kaise "dekhta" hai? (Jawab: sirf read-only tools se: Prometheus, Loki, Jaeger, live DB check)
- Agent kab kuch **badalta** hai? (Sirf ek safe fix, aur sirf insaan ke approve ke baad)
- Temporal kyun hai? Ek line mein.

---

## Step 1: Shop (`services/`)

**Is order mein padho:**
1. `services/common/logging_setup.py` – `JsonFormatter` (line 14): har log JSON mein, `trace_id` ke saath.
2. `services/common/observability.py` – `setup_observability` (line 49): middleware jo har request ko count aur time karta hai (`http_requests_total`, `http_request_duration_seconds`), aur `/metrics` endpoint.
3. `services/gateway/main.py` – `checkout` (line 56): orders ko timeout ke saath call karta hai (`DOWNSTREAM_TIMEOUT_S`).
4. `services/orders/main.py` – `lifespan` (line 41, connection pool aur "service started" log) aur `create_order` (line 76). Teen kaam: DB insert → payments call → DB update.
5. `services/payments/main.py` – `pay` (line 49) aur `/admin/chaos` (line 41, nakli bank ko slow karne ke liye).
6. `services/loadgen/main.py` – nakli customers.

**Dhyan se dekho:**
- `DEPENDENCY_ERRORS.labels(...).inc()` kahan kahan hai. Yahi metric baad mein `DependencyErrors` alert banta hai.
- Pool ka size (5) aur timeout (2 s) kahan set hai. `PoolTimeout` isi se aata hai.
- Har service startup par apni config log karti hai. Bad-deploy pakadne ka sabse bada clue.

**Khud karo:** `docker compose up -d --build`, phir `docker compose logs orders | head` – JSON log aur "service started" line dhundo.

**Check:**
- Ek checkout request kin-kin services se guzarti hai, kaunse timeouts ke saath?
- Agar Postgres atak jaaye toh customer ko kaunsa HTTP code dikhega, aur kis service mein error log hoga?

---

## Step 2: Observability + alerts (`observability/`, `docker-compose.yml`)

**Is order mein padho:**
1. `docker-compose.yml` – 15 containers. Har ek ke liye ek line likho: kya hai, kis port par.
2. `observability/prometheus.yml` – kin services ko scrape karta hai (dhyan do: postgres/redis scrape **nahi** hote).
3. `observability/alert_rules.yml` – **sabse important file is step mein.** 2 symptom alerts + 3 cause alerts. `for:` ka matlab samjho.
4. `observability/alertmanager.yml` – alerts ko group karke webhook `incident-agent:8080/alerts` par bhejta hai.
5. `observability/alloy.config` – container logs → Loki.
6. `observability/grafana/datasources.yml` – Grafana mein kya-kya juda hai.

**Khud karo:** http://localhost:9090 par ye query chalao:
`sum(rate(http_requests_total{job="gateway", status=~"5.."}[1m])) / sum(rate(http_requests_total{job="gateway"}[1m]))`

**Check:**
- Symptom alert aur cause alert mein fark? Kaunsa insaan ko jagata hai?
- `ServiceDown` ka `for: 1m` kyun hai, 30 s kyun nahi?
- Metrics, logs, traces – teeno kis tool mein jaate hain, aur har ek kis sawaal ka jawab deta hai?

---

## Step 3: Chaos lab (`chaos/`)

**Padho:** `chaos/chaos.py` – `Fault` class (line 151) aur `FAULTS` list. 8 faults, har ek ka sahi jawab (service + category).
Phir `execute` (line 250) aur `chaos/chaos_server.py` (console ke Break buttons isi ko call karte hain).
Phir `chaos/ground_truth/incidents.jsonl` dekho.

**Dhyan se dekho – "look-alike pairs":**
| Fault A | Fault B | Same symptom | Fark kaise pata chalega |
|---|---|---|---|
| `postgres_down` | `db_table_lock` | `PoolTimeout` | DB reachable hai ya nahi (`check_dependency`) |
| `payments_down` | `bad_config_deploy` | orders → payments ConnectError | orders ka startup log (`payment:8002` typo) |
| `redis_down` | `redis_hang` | payments ke Redis errors | container stopped vs paused (timeout vs connection refused) |

**Khud karo:** `python chaos/chaos.py list`, phir `python chaos/chaos.py run db_table_lock --duration 300`, aur Grafana/Prometheus mein dekho kya badla.

**Check:** ye table bina dekhe dobara bana sako.

---

## Step 4: Alert → incident (`agent/receiver.py`, sirf `receive_alerts`, line 188)

**Dhyan se dekho:**
- **Deduplication:** same `groupKey` ka open incident hai toh naya nahi banta. Alerts `fingerprint` se merge hote hain.
- Incident ID = workflow ID, aur `REJECT_DUPLICATE` – duplicate webhook se do investigations kabhi shuru nahi hoti.
- Resolved webhook aaye toh workflow ko `alerts_resolved` **signal** jaata hai.
- `first_description` kyun save hota hai (jab alert pehli baar fire hua tab ka number).

**Check:** Alertmanager ek hi incident ke liye 5 webhooks bheje toh kitne incidents aur kitne workflows banenge? Kyun?

---

## Step 5: AI agent ka dimaag (`agent/investigator.py`, `agent/tools.py`) – sabse zaroori

**Is order mein padho:**
1. `investigator.py` upar se: `CATEGORIES`, `SUBMIT_SCHEMA`, `SYSTEM_PROMPT`. Prompt ko dhyan se padho – "failures propagate upstream" wala hissa.
2. `run_investigation_loop` (line 116) – line by line:
   - Pehle **automatic knowledge search** (cause alerts ke text se).
   - Phir loop (max 12 steps): `_compact` → `call_llm` → tool calls chalao → result wapas messages mein.
   - Last step par sirf `submit_diagnosis` tool diya jaata hai.
3. `agent/tools.py` – `Toolbox` (line 50) ke 6 tools: `service_overview`, `query_metrics`, `search_logs`, `get_traces`, `check_dependency`, `search_knowledge`. Har tool ka output chhota (`_clip`) kyun rakha?
4. `investigate` (line 220) – wahi loop, bina Temporal ke (seedha call).

**Sabse important design idea:** `run_investigation_loop` ko `call_llm` aur `call_tool` **functions** milte hain.
Manual run mein ye seedha LLM/tool call karte hain, Temporal mein ye activities chalate hain. Loop ek hi baar likha gaya.

**Khud karo:** koi fault chalao, phir `docker compose exec incident-agent python investigate.py` (`agent/investigate.py` dekho) aur har step ka output padho.

**Check:**
- Diagnosis free text kyun nahi, schema (enum) kyun? (Answer key se automatically score karne ke liye)
- `_compact` kya bachata hai?
- Model sirf baat kare aur tool na bulaye toh loop kya karta hai?
- `db_table_lock` aur `postgres_down` mein agent kaunsa tool use karke fark karega?

---

## Step 6: LLM fallback (`agent/llm.py`)

**Padho:** `_load_providers` (line 64), `LLM.chat` (line 111), `_retry_after` (line 150).

**Dhyan se dekho:**
- Gemini → Groq → Ollama ka order; sab OpenAI-compatible client se.
- **Circuit breaker:** provider fail hua toh `cooldown_until` – agle steps mein skip.
- Error ke type ke hisaab se alag faisla: 429 (thoda ruko, retry), connection error (ek retry), 400/401 (retry bekaar).

**Check:** Gemini 429 de aur retry-after 40 s ho toh kya hoga? Saare providers fail ho jaayein toh kya? (Hint: Step 7 mein Temporal ka `next_retry_delay`)

---

## Step 7: Temporal (`agent/workflows.py`, `agent/activities.py`, `agent/worker.py`)

**Is order mein padho:**
1. `workflows.py` ka upar wala comment – **determinism rule** (no `datetime.now()`, no `time.sleep`, no I/O).
2. `activities.py` ka upar wala comment, phir har activity: `load_incident`, `llm_step`, `tool_step`, `save_result`, `check_health`, `terminate_blocking_sessions`, `write_postmortem`.
3. `IncidentWorkflow.run` (`workflows.py` line 88) – 5 hisse:
   1. 20 s durable sleep (saare related alerts aa jaayein)
   2. **Triage:** shop already healthy? → LLM skip (quota bachao)
   3. **Investigate:** wahi Step 5 wala loop, activities ke saath
   4. **Approval:** sirf `lock_contention` par fix propose; `wait_condition` 1 ghanta tak signal ka intezaar
   5. **Recovery watch** (2 healthy checks) → **postmortem**
4. Signals (`approve`, `alerts_resolved`) aur queries (`status`, `progress`).
5. `RetryPolicy` – `LLM_RETRY` vs `TOOL_RETRY`.
6. `worker.py` – worker kaunse workflows/activities register karta hai, `task_queue="incidents"`.

**Khud karo (sabse mazedaar experiment):** investigation chal rahi ho tab `docker compose restart incident-worker`.
Phir http://localhost:8233 par event history dekho: purane LLM calls dobara **nahi** hue.

**Check:**
- Workflow ke andar `datetime.now()` likh dein toh kya tootega?
- Signal aur query mein fark?
- Approval ke intezaar mein 1 ghanta tak CPU kyun use nahi hota?
- Sirf `lock_contention` ka hi fix automatic kyun hai?

---

## Step 8: RAG (`agent/knowledge.py`, `knowledge/`)

**Pehle** `knowledge/runbooks/` ki 2 files aur `knowledge/postmortems/` ki 1 file padho – agent ko kya milta hai.

**Phir code:**
1. `load_chunks` (line 43) – markdown ko `##` section ke hisaab se chunks mein todna.
2. `BM25` class (line 69) – keyword ranking. Formula ko ek baar kaagaz par samjho (`k1`, `b`).
3. `embed` + `cosine` – meaning se ranking.
4. `KnowledgeBase.search` (line 145) – **Reciprocal Rank Fusion:** har list `1/(60 + rank)` vote deti hai.

**Check:**
- Sirf BM25 ya sirf embeddings kyun nahi?
- Embedding API fail ho jaaye toh kya hota hai?
- Pipeline RAG vs agentic RAG – is project mein dono kahan hain? (Step 5 ka automatic search + `search_knowledge` tool)
- Naya postmortem publish ho toh agent use kaise "seekhta" hai? (`receiver.py` ka `publish_postmortem`)

---

## Step 9: Postmortem (`agent/postmortem.py`)

**Padho:** `generate` (line 304) se shuru karo, phir andar jaao: `build_facts` (142) → `peak_impact` (217) → `write_narrative` (200) → `render` (255). Phir `existing_alerts_covering` (76) aur `_flag` (85).

**Main idea:** **facts code banata hai** (timeline, durations, Prometheus se peak impact), **LLM sirf prose likhta hai**,
aur code fact-check karta hai (jaise LLM bole "alert nahi tha" jabki tha → flag). Flagged draft publish nahi hota.

**Check:** LLM bilkul available na ho toh postmortem ka kya hota hai?

---

## Step 10: Console UI (`agent/receiver.py` baaki APIs, `agent/static/`)

**Padho:** `receiver.py` line 289 ke baad ki `/api/...` routes, phir `static/index.html` → `static/app.js`.
`app.js` mein dekho kaun sa function kaunsi API ko kitni der mein poll karta hai.

**Check:** agent ke live steps UI tak kaise pahunchte hain? (workflow ki `progress` query → `/api/incidents/{id}`)

---

## Step 11: Evaluation (`eval/run_eval.py`)

**Padho:** `main` (line 218) → `run_fault` (114) → `score` (107) → `summarize` / `markdown`.

**Dhyan se dekho:**
- Fault inject → incident ka intezaar → agent se investigate karwao → answer key se compare.
- **Ablation:** same fault, knowledge ke saath aur bina (`use_knowledge=False`) – memory ka asar number mein.
- `clock_skew` kyun chahiye (laptop vs container ki ghadi).

**Khud karo:** `python eval/run_eval.py --faults db_table_lock,redis_hang` aur `eval/results/` mein report padho.

**Check:** detection time aur root-cause time mein fark? Token cost kaise nikalta hai?

---

## Step 12: Revision – ek incident ki poori yatra

Bina code dekhe, `db_table_lock` ke liye har hop ki **file + function** likho:

1. `chaos.py` `start_table_lock` → lock pakda
2. `orders/main.py` `create_order` → `PoolTimeout`, `DEPENDENCY_ERRORS` badha
3. `alert_rules.yml` → `DBPoolExhausted`, `GatewayHighErrorRate` fire
4. Alertmanager → `receiver.py` `receive_alerts` → incident + `start_workflow`
5. `workflows.py` `run` → sleep → triage (`check_health`)
6. `investigator.py` `run_investigation_loop` → knowledge search → tools → `submit_diagnosis` (`lock_contention`)
7. `workflows.py` → approval ka intezaar → `approve` signal → `terminate_blocking_sessions`
8. recovery watch → `postmortem.py` `generate` → console se publish → `knowledge/postmortems/`

Ye list bina atke likh sako, aur `docs/PROJECT_HINGLISH.md` ki "Chhoti dictionary" ke saare shabd samjha sako –
toh project tumhara ho gaya. Interview ki taiyari ke liye phir `docs/RESUME.md` padho.
