# Demo script (3 minutes)

A short screen recording is the fastest way for a recruiter to understand the project. Record it once everything works.

## Before recording

1. `docker compose up -d --build` and wait 2 minutes (the shop needs traffic for a baseline).
2. In a second terminal: `python chaos/chaos_server.py`.
3. Open http://localhost:8080. All three services green, "Shop healthy".
4. Close other tabs and notifications. Zoom the browser to 110-125% so text is readable in the video.
5. Recorder: OBS Studio, or Windows Game Bar (`Win + Alt + R`), or macOS `Cmd + Shift + 5`.

## The script

| Time | On screen | What to say |
|---|---|---|
| 0:00 | Console, shop healthy | "This is Incident Copilot, an AI on-call engineer. On the left is a live online shop: three microservices, Postgres and Redis, with real metrics, logs and traces." |
| 0:15 | Click **🔒 Database lock** | "I'll inject a real fault: a batch job takes an exclusive lock on the orders table. I keep an answer key, so we can check the AI's answer." |
| 0:25 | Health turns red, chart spikes | "Checkouts start failing. Prometheus alert rules fire and Alertmanager groups them into one incident." |
| 0:45 | Incident appears, stepper moves | "A durable Temporal workflow starts. First it triages: is it still broken? Then it reads our runbooks and past postmortems." |
| 1:00 | Agent steps appear live; open one step | "Now the agent investigates with read-only tools: a service overview, log search, and a live check of Postgres, where it finds the job holding the lock." |
| 1:20 | Diagnosis card + green answer key | "Its diagnosis: postgres, lock contention, with evidence and the hypotheses it ruled out, such as 'postgres is down'. The answer key confirms it." |
| 1:35 | Click **✅ Approve** | "It never changes production on its own. It proposes a safe fix and waits for a human, for up to an hour, durably." |
| 1:50 | Health turns green, "Recovered" | "It ends the blocking session, then watches health until the shop has recovered." |
| 2:05 | Click **📄 Show postmortem** | "Then it writes the postmortem. Code writes the facts (timeline, measured impact) and the LLM only writes the prose, so it cannot invent numbers. Publishing adds it to the knowledge base." |
| 2:25 | Start another fault, click **💥 Kill AI worker** during "AI is investigating", then **▶ Start worker** | "Durability: I kill the agent mid-investigation. When it comes back it continues from the last step without repeating LLM calls." |
| 2:45 | **Evaluation** tab | "Finally, I measure it: every fault injected, the same incident investigated with and without the knowledge base, scored against the answer key." |
| 3:00 | End | "Code and results are on GitHub." |

## Tips

- If the LLM free tier is rate-limited, the agent waits and retries; edit long pauses out of the video.
- Upload as an unlisted YouTube video or a GIF/MP4 in the README; link it at the top of the README and in your resume.
- Take real screenshots for `docs/screenshots/` during the recording (incident with diagnosis, postmortem, evaluation).
