# PointCare Add Member — Full Application Handoff

**Audience:** ChatGPT / engineers taking over this repo  
**Project path:** `E:\Murali\pointcare`  
**App name:** `pointcare-add-member`  
**Version:** see `app/__init__.py` (currently ~0.5.8)  
**Stack:** FastAPI + Playwright (CDP Chrome) + Retell AI voice agent  

---

## 1. What this app does

This service places an **outbound phone call** (Retell AI agent named **"pointcare member" / Kyle**) and, **while the caller answers questions**, types each answer **live** into the PointCare staff form:

**New Health System Member**  
URL: `https://platform.pointcare.com/Hsc/s/createrecord/NewHealthSystemMember`

It is **not** patient onboarding (`my.pointcare.com/onboarding`). It is the **staff Add Member** create-record flow.

### End-to-end flow (happy path)

```
Postman/curl → POST /calls/outbound
        │
        ├─► Retell: place phone call with agent "pointcare member"
        │
        └─► Local: open dedicated Chrome (CDP :9223)
              → login if needed (autofill + click Log In)
              → land on ADD MEMBER / New Health System Member
              → expand ONLY "Personal" accordion
        │
Caller answers on phone
        │
Retell agent calls custom tool submit_field(field_id, value)
        │
        └─► HTTPS tunnel → POST /webhooks/retell/tool
              → Playwright fills the matching form control
              → returns { ok, spoken, ... } so agent continues
```

**Default Save behavior:** `save=false` — form is filled for human review; agent only clicks Save if caller asks / `submit_field(field_id="save")`.

---

## 2. What this app is NOT

| Related system | Difference |
|---|---|
| `pc_liveagent` / Retell form-filler | Different project; uses port **9222** and `PointcareAgentChrome`. This app uses port **9223** and `PointcareAddMemberChrome`. |
| Patient onboarding | Wrong URL. Never use `https://my.pointcare.com/onboarding`. |
| Env passwords for PointCare | Login uses a **signed-in Chrome profile** (cookies/session), not `USERNAME`/`PASSWORD` in `.env`. |

---

## 3. Repository layout

```
pointcare/
├── run.py                 # Entrypoint (Windows ProactorEventLoop + uvicorn)
├── requirements.txt
├── .env                   # Local secrets / config (do not commit keys)
├── .env.example
├── app/
│   ├── __init__.py        # __version__
│   ├── main.py            # FastAPI routes
│   ├── config.py          # Settings, Chrome paths, POINTCARE_URL
│   ├── models.py          # Pydantic FillMemberIn/Out
│   ├── fields.py          # field_id → UI label / section / kind / catalog
│   ├── form_options.py    # Dropdown catalogs (exact strings)
│   ├── prompt.py          # Retell agent name, greeting, system prompt
│   ├── retell_agent.py    # Create/reuse agent, tools, outbound call
│   ├── browser.py         # Launch/seed Chrome, CDP attach Playwright
│   ├── live_session.py    # Per-call Chrome session (open form, expand Personal)
│   ├── fill.py            # run_submit_field (live) + run_fill_member (batch)
│   └── ui.py              # Playwright: login, accordion, fill, dropdowns
├── docs/
│   ├── HANDOFF.md         # This file
│   ├── screenshots/       # UI reference images
│   └── PointCare_Add_Member_Form_Analysis.pdf
└── screenshots/           # Runtime error screenshots (generated)
```

---

## 4. Runtime / how to start

### Prerequisites

- Windows (primary target)
- Python 3.10+ venv at `.venv`
- Google Chrome installed
- A Chrome profile that is already signed into PointCare staff
- Public HTTPS tunnel to local **8010** (VS Code/Cursor Dev Tunnels, ngrok, etc.)
- Retell account: API key + phone number

### Install

```powershell
cd E:\Murali\pointcare
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

### Start API

```powershell
.\.venv\Scripts\python.exe run.py
```

- Listens on `http://0.0.0.0:8010`
- Docs: `http://localhost:8010/docs`

### Critical Windows note (`run.py`)

With `DEBUG=true`, uvicorn reload normally forces **SelectorEventLoop**, which breaks Playwright (`NotImplementedError` on subprocess).  
`run.py` forces **WindowsProactorEventLoopPolicy** and `loop="none"` so Playwright can attach over CDP.

**Always start via `run.py` on Windows**, not bare `uvicorn`.

### Tunnel

`.env` must have something like:

```env
RETELL_WEBHOOK_URL=https://YOUR-TUNNEL.inc1.devtunnels.ms/
```

Tunnel **must forward to local port 8010**.  
Tool URL becomes: `{RETELL_WEBHOOK_URL}/webhooks/retell/tool`

---

## 5. Environment variables

Copy from `.env.example`. Important keys:

| Variable | Purpose |
|---|---|
| `PORT` | Default `8010` |
| `DEBUG` | `true` enables reload |
| `POINTCARE_URL` | Staff Add Member create URL |
| `CHROME_PROFILE_PATH` | Source signed-in profile to seed agent Chrome |
| `CHROME_DEBUG_PORT` | CDP port, default **9223** |
| `CHROME_RESTART` | Kill/restart agent Chrome if needed |
| `RETELL_API_KEY` | Retell API key for **this** project only |
| `RETELL_AGENT_ID` | Cached agent id (`agent_…`) |
| `RETELL_LLM_ID` | Cached LLM id (`llm_…`) |
| `RETELL_WEBHOOK_URL` | Public HTTPS base for webhooks/tools |
| `RETELL_FROM_NUMBER` | Optional E.164; auto-picks owned number if blank |
| `POINTCARE_API_TOKEN` | Required for protected API routes (`X-Pointcare-Token`) |
| `RETELL_TOOL_CALLBACK_TOKEN` | Optional extra tool-callback auth |
| `CAPTURE_ERROR_SCREENSHOTS` | Default `false` (PHI risk) |
| `RETELL_DATA_STORAGE_SETTING` | Default `basic_attributes_only` |
| `RETELL_DATA_STORAGE_RETENTION_DAYS` | Optional 1–3650 |
| `ANTHROPIC_*` | Optional; not required for core live fill |

**Live session:** single in-memory call ownership — run **one** process (not multi-worker).  
**Auth:** Retell webhooks/tools require `X-Retell-Signature`. Admin APIs require `X-Pointcare-Token`.

**Do not paste live API keys into ChatGPT chats.** Use placeholders.

---

## 6. Chrome / Playwright architecture

### Dedicated agent Chrome folder

- Source profile: `CHROME_PROFILE_PATH` (signed-in staff)
- Runtime clone: `%LOCALAPPDATA%\PointcareAddMemberChrome\<profileKey>\`
- CDP: `http://127.0.0.1:9223`
- Playwright connects with `chromium.connect_over_cdp`
- Everyday Chrome User Data is **not** used for debugging (Chrome 136+ blocks that)

### Browser helpers (`app/browser.py`)

- Seed cookies/session from source profile into agent folder
- Launch Chrome with remote debugging
- `open_page(url)` / `open_pointcare(page)` navigate to Add Member URL
- Leaves Chrome open after Playwright disconnect (session reuse)

### Live session (`app/live_session.py`)

On outbound call:

1. Open CDP page to `POINTCARE_URL`
2. If login page → `complete_login` (click orange **Log In** with autofill)
3. `ensure_add_member_form` — avoid sticking on Coverage Events; force ADD MEMBER / create-record
4. **`ensure_personal_open`** — expand **only Personal** (not all sections)
5. Keep `Page` in memory for mid-call `submit_field`

---

## 7. Retell agent

### Identity (`app/prompt.py`)

- Agent name: `pointcare member`
- LLM name: `pointcare member LLM`
- Voice persona: Kyle (AI Medicaid Assist / PointCare)
- Greeting asks for first name first

### Tools (`app/retell_agent.py`)

1. `end_call`
2. **`submit_field`** (preferred) — live per-answer fill  
   URL: `{RETELL_WEBHOOK_URL}/webhooks/retell/tool`  
   Args: `field_id` (enum), `value` (string)
3. `fill_member` — optional batch fill (discouraged)

### Ensure / publish workflow

`POST /retell/agent/ensure` or outbound call path:

- Reuse agent by `RETELL_AGENT_ID` or name
- PATCH LLM with prompt + tools
- If Retell returns **"Cannot update published LLM"**:
  - `POST /create-agent-version/{agent_id}` (draft)
  - PATCH LLM again
  - `POST /publish-agent-version/{agent_id}`
- Outbound call uses `override_agent_version` when a refreshed version exists

### Prompt ask order (Personal) — current product rules

1. `first_name` (required)  
2. `middle_name` (optional — say skip)  
3. `last_name` (required)  
4. `household_role` (dropdown — speak options, then select)  
5. `mrn` (optional)  
6. `dob` (required, `mm-dd-yyyy`)  
7. `sex` (dropdown)  
8. `deceased` / `deceased_date`  

**Do not ask:** Medicaid Subscriber ID, SSN  

Then Contact → Home Address → Additional.

---

## 8. Field map (`app/fields.py`)

Each `field_id` maps to:

- UI label (exact PointCare label)
- Section: `Personal` | `Contact` | `Home Address` | `Additional` | `action`
- Kind: `text` | `masked` | `date` | `dropdown` | `searchable` | `checkbox` | `ethnicity` | `save`
- Optional catalog of exact allowed strings

Examples:

| field_id | label | section | kind |
|---|---|---|---|
| first_name | First Name | Personal | text |
| middle_name | Middle Name | Personal | text |
| last_name | Last Name | Personal | text |
| household_role | Household Role | Personal | dropdown |
| mrn | MRN | Personal | text |
| dob | DOB | Personal | date |
| sex | Sex | Personal | dropdown |
| save | Save | action | save |

Catalogs live in `app/form_options.py` (Household Role, Sex, Contact Method, States, Facilities, etc.).

---

## 9. UI automation rules (`app/ui.py`) — critical

### Login

- Detect "Sign in to PointCare"
- Wait for autofill; click **Log In** (normal → force → JS → Enter)
- Search iframes too

### Accordions

- **Only expand Personal at call start**
- Expanding all sections previously broke First Name entry (accordion/DOM issues)
- Other sections expand **on demand** when a field in that section is submitted

### Field targeting (must stay exact)

Past bugs:

1. First name typed into top **Search for Health System Members** bar  
2. Last name overwrote First Name box  

Fixes in place:

- Scope to form root (not global search)
- Prefer `lightning-input[label="First Name"]` exact hosts
- Refuse fills when associated label ≠ requested label
- Never treat Search bar as a form field

### Dropdowns

- Find labeled `lightning-combobox`
- Click trigger ("Select an Option")
- Click exact option text (e.g. `Spouse`, `Female`)

### Speed

Recent tuning: short timeouts, skip re-expand when Personal already ready, prefer `fill()` over slow sequential typing. Login waits remain longer by necessity.

---

## 10. API surface (`app/main.py`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness |
| GET | `/` | Route index |
| GET | `/form/options` | Dropdown catalogs |
| GET | `/form/spec.pdf` | Form analysis PDF |
| GET | `/browser/status` | CDP / profile status |
| GET | `/retell/agent` | Agent/webhook config status |
| POST | `/retell/agent/ensure` | Create/reuse agent; refresh tools |
| POST | `/calls/outbound` | Place call + open Chrome |
| GET | `/calls/live` | Live session status |
| POST | `/fill/field` | Manual live fill (same as tool) |
| POST | `/fill/member` | Batch validate/fill |
| POST | `/webhooks/retell` | Call lifecycle events |
| POST | `/webhooks/retell/tool` | **Retell custom tools** (`submit_field`) |

### Curl — ensure agent

```bash
curl --location "http://localhost:8010/retell/agent/ensure" \
  --header "Content-Type: application/json" \
  --data "{\"create_if_missing\": true, \"persist\": true}"
```

Expect `"tools_updated": true`.

### Curl — outbound call (main path)

```bash
curl --location "http://localhost:8010/calls/outbound" \
  --header "Content-Type: application/json" \
  --data "{\"phone_number\": \"+1XXXXXXXXXX\", \"name\": \"Jane\"}"
```

Outbound already calls ensure-agent internally, then opens Chrome.

### Curl — manual field test

```bash
curl --location "http://localhost:8010/fill/field" \
  --header "Content-Type: application/json" \
  --data "{\"field_id\": \"first_name\", \"value\": \"David\"}"
```

### Tool webhook response shape

```json
{
  "ok": true,
  "spoken": "Thanks. First name David is on the form. Do they have a middle name? ...",
  "field_id": "first_name",
  "value": "David",
  "label": "First Name",
  "url": "https://platform.pointcare.com/..."
}
```

Retell speaks from tool result / next prompt turn.

---

## 11. Live fill path (`app/fill.py` → `run_submit_field`)

1. Resolve `field_id` via `get_field`
2. Validate dropdown values against catalog (case-insensitive exact match fallback)
3. `get_live_page()` — reuse open Chrome tab
4. Ensure section open (Personal fast-path via `personal_ready`)
5. Dispatch by kind: `fill_text` / `fill_masked_digits` / `fill_date` / `select_option` / checkbox / ethnicity / Save
6. Return `spoken` string that guides the next question

Batch path `run_fill_member` / `POST /fill/member` still exists for dry-run validation or full payload fill; voice flow should use **`submit_field` only**.

---

## 12. Known pitfalls / troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Chrome opens login, never clicks Log In | Playwright failed under SelectorEventLoop | Start with `python run.py` |
| Stuck on Coverage Events | SSO redirect | `ensure_add_member_form` deep-link + ADD MEMBER nav |
| First name in Search bar | Bad locator | Form-scoped exact label (already fixed; don’t regress) |
| Last name overwrites First Name | Broad parent `.first` input | Exact `lightning-input[label=…]` only |
| No live typing during call | Tunnel wrong port / tools not updated | Tunnel → 8010; ensure `"tools_updated": true`; watch logs for `Retell tool webhook` |
| `Cannot update published LLM` | Published immutable version | Draft+publish path in `retell_agent.py` |
| Personal empty / fill fails | Expand-all collapsed Personal | Only expand Personal at start |
| Slow fill after each answer | Long waits | Already shortened; avoid re-adding multi-second sleeps on hot path |

### Log signals of health

During a good call you should see:

```
Live Add Member Chrome ready ... personal_open=True
Retell tool webhook name=submit_field ...
submit_field field_id=first_name ok=True
```

---

## 13. Security / PHI notes

- Live fill during a call means PHI appears on screen in real time.
- Prefer **post-call fill** for higher safety if product allows; current product requirement is **live**.
- Do not commit `.env` secrets.
- Default `save=false` so a human can review before Save.
- Chrome profile holds staff session — treat agent Chrome folder as sensitive.

---

## 14. How to change behavior (for the next agent)

| Goal | Where to edit |
|---|---|
| Ask order / optional fields / agent wording | `app/prompt.py` then `POST /retell/agent/ensure` |
| Spoken follow-up after a field | `app/fill.py` (`spoken` branches) |
| New field mapping | `app/fields.py` + catalogs in `form_options.py` |
| Selector / click / expand bugs | `app/ui.py` |
| Call open / login / Personal-only expand | `app/live_session.py` |
| Chrome/CDP | `app/browser.py`, `app/config.py` |
| Retell create/tools/outbound | `app/retell_agent.py` |
| HTTP API | `app/main.py` |

After prompt/tool changes: **ensure agent** so Retell gets the new draft/publish.

---

## 15. Manual QA checklist

1. Tunnel → `8010` up  
2. `python run.py` running  
3. `POST /retell/agent/ensure` → `tools_updated: true`  
4. `POST /calls/outbound` with real E.164 number  
5. Chrome shows Add Member, **Personal** open only  
6. Answer first name → appears in **First Name** (not Search)  
7. Middle name optional skip works  
8. Last name goes into **Last Name** only  
9. Household role: dropdown opens and option selected  
10. MRN optional; no Medicaid ID / SSN questions  
11. DOB + Sex work  
12. `GET /calls/live` shows `status: ready`  

---

## 16. One-paragraph summary for ChatGPT

This is a FastAPI service on port 8010 that places a Retell outbound call with the “pointcare member” voice agent and fills PointCare’s staff “New Health System Member” form live via Playwright attached to a dedicated CDP Chrome profile on port 9223. After login, it opens only the Personal accordion and types each Retell `submit_field` tool call into the exact labeled control (never the header Search bar). Accordion sections other than Personal open on demand. Retell tools require a public HTTPS tunnel to `/webhooks/retell/tool`. On Windows always start with `run.py` so Playwright’s Proactor event loop works. Default is not to Save unless explicitly requested.

---

*Generated as an internal handoff for continuing development and debugging. Keep secrets out of prompts; use `.env` locally.*
