# PourHold

PourHold is a voice-first dispatch prototype for ready-mix concrete. A site supervisor can ask in Hinglish or English about a delivery or request a hold on a particular load. PourHold reads back the exact target and requires confirmation. The server can hold only a scoped, queued, unbatched load. Dispatchers can use the same receipt to review and release the hold or reschedule the load.

[Open the hosted prototype](https://pourhold-630645178731.us-central1.run.app)

The public Cloud Run demo opens without an account. Each browser gets its own fictional queue. Use **Connect voice** for Gemini Live and switch between **Caller Session** and **Dispatcher Queue** to inspect the same receipt. Typed demo mode remains available if the public voice allowance is busy. Public demo data is temporary. The separate operator deployment uses Firestore and authenticated access. The read-only ADK assistant runs on Google Cloud Agent Runtime. Gemini Enterprise app registration and real dispatch integration are pending.

## Run locally

Use Python 3.12 and Node.js 22. Run these commands from the repository root in PowerShell.

```powershell
python -m venv .venv
$python = Join-Path $PWD '.venv\Scripts\python.exe'
& $python -m pip install -r backend/requirements-runtime.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

Set local runtime modes and generate three distinct role tokens in the same shell.

```powershell
$env:VOICE_MODE = 'simulated'
$env:STORE_MODE = 'sqlite'
$env:DEMO_SIMULATOR_ENABLED = 'true'
$env:HOSTED_DEMO_ENABLED = 'false'
$env:SQLITE_DB_PATH = 'backend/data/pourhold.db'
$env:CALLER_TOKEN = & $python -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:DISPATCHER_TOKEN = & $python -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:ENTERPRISE_SERVICE_TOKEN = & $python -c 'import secrets; print(secrets.token_urlsafe(32))'
& $python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The server seeds the fictional local fixture on first startup. Use **Caller · Tower B** to try a request like “RMC-417, load 2 hold karo.” Check the read-back and select **Confirm Hold**. Switch to **Dispatcher · PLANT-01** to review the receipt and release the load. For a separate delivery walkthrough, load the expanded queue with the dispatcher’s local-only simulator controls, then select `RMC-420-L2` in **Delivery simulator** and assign a truck.

## Architecture

React and Vite provide the caller and dispatcher views. FastAPI handles authorization, dispatch rules, REST endpoints, and the voice WebSocket. The storage transaction checks eligibility and version before saving a receipt. Delivery events are simulated and tracked separately from hold receipts. A rejected hold or a retry never presents itself as a second successful hold.

The container is built with `Dockerfile`. The Cloud Build image job is defined in `cloudbuild.yaml`. Use `PUBLIC_DEMO_ENABLED=true`, `DEMO_SIMULATOR_ENABLED=true`, and `STORE_MODE=sqlite` for an anonymous demo built exclusively from fictional fixtures. The operator deployment uses `HOSTED_DEMO_ENABLED=true`, Firestore, and role tokens supplied via Secret Manager. With `VOICE_MODE=gemini` and `GEMINI_VERTEX_ENABLED=true`, the backend uses the runtime service account for the authorized project, region, and configured Live model.

The optional ADK package defines an assistant that reads orders, cases, and traces and returns authenticated review links. It has no write tools. Its tool client uses `POURHOLD_API_BASE_URL` and `ENTERPRISE_SERVICE_TOKEN`.

## Data attribution

The bundled CSV is an extract of selected planning fields from *Real operational data for the Concrete Delivery Problem* (Alexandros Tzanetos and Maude Blondin, 2023, version 1). PourHold derives a fictional queue from those inputs and adds fictional order IDs, locations, load states, and times. [Source dataset](https://doi.org/10.17632/b78bc94d95.1) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
