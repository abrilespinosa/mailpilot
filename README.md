<p align="center">
  <picture>
    <source srcset="src/mailpilot/static/logo-dark.svg" media="(prefers-color-scheme: dark)">
    <img src="src/mailpilot/static/logo.svg" alt="MailPilot" width="380">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/abrilespinosa/mailpilot/actions/workflows/tests.yml">
    <img src="https://github.com/abrilespinosa/mailpilot/actions/workflows/tests.yml/badge.svg" alt="tests">
  </a>
  <img src="https://img.shields.io/badge/python-3.14-blue" alt="Python 3.14">
  <img src="https://img.shields.io/badge/tests-198-brightgreen" alt="198 tests">
  <img src="https://img.shields.io/badge/AI-100%25%20local-8A2BE2" alt="AI 100% local">
</p>

---

# MailPilot

> **🚧 In development.** The app works. I'm now building my own scikit-learn classifier,
> trained on emails I label by hand. Results will be published here.

An intelligent management layer over Gmail. You classify your mail,
and those labels train a model that will propose the category for you. It never acts on its
own.

A personal learning project about backend architecture, data systems, applied AI and
security.

> **Note on language.** The README is in English; the dashboard is in Spanish. This is a
> personal tool built in its author's language, and the ten categories are Spanish all the
> way down — the database ENUM, the Gmail labels, the prompt, and every hand-labelled mail.
> Translating the interface alone would leave English buttons reading `promociones`;
> translating it properly would mean relabelling every mail.

---

## The principle, and it is not negotiable

> **The AI proposes. The person decides. MailPilot executes only what was authorised.**

- A model **never** acts on Gmail. Every action goes through: proposal → validation →
  **explicit human approval** → execution → audit log.
- Mail content **never leaves the machine**. All AI runs locally with
  [Ollama](https://ollama.com). No external AI API, no paid one, ever.
- The only destructive action is **move to trash**, reversible for 30 days. Permanent
  deletion needs an OAuth scope this project never requests, so that guarantee does not
  rest on our discipline: it is not forbidden, it is unavailable.
- **MailPilot cannot send mail.** *That* guarantee does rest on the code, because
  `gmail.modify` would allow it. It is held up by a closed three-value enum, a single
  module authorised to write, and a test that greps the source for `.send(`.

---

## Stack

| | |
|---|---|
| **Language** | Python 3.14 |
| **API + dashboard** | FastAPI · Jinja2 — server-rendered, no JS framework |
| **Database** | PostgreSQL 17 · SQLAlchemy 2 · Alembic |
| **AI** | Ollama · qwen3:8b · scikit-learn (own classifier, in progress) |
| **Infra** | Docker Compose · GitHub Actions |
| **Tests** | pytest · 198 tests against real PostgreSQL |

---

## How it works

```mermaid
flowchart LR
    G[("Gmail API")] -->|metadata only| I["Ingestion<br/>idempotent upsert"]
    I --> DB[("PostgreSQL")]
    DB --> P["Pending<br/>proposal"]
    C["My model<br/>in progress"] -.->|"10 categories"| P
    P --> H{{"THE PERSON<br/>decides"}}
    H -->|"label · trash"| Q["Action queue"]
    H -->|"blind labels"| D["Dataset"]
    D -.-> C
    Q -->|"only on «Apply»"| G

    style H fill:#1D4ED8,color:#fff,stroke:#021237,stroke-width:3px
    style C fill:#021237,color:#fff
```

**Only metadata is read** (`format=metadata`): subject, sender, preview, date and labels.
The body is never stored in the database: it is fetched only when asked for.

**No model runs in the app today.** Every mail arrives with a blank proposal and I choose
the category. My own classifier will fill that gap once it is trained and beats qwen3.

**Persistence is idempotent**: `INSERT ... ON CONFLICT` on the Gmail id. Re-ingesting a
thousand times leaves the same rows.

**Deciding and executing are separate steps.** Approved actions are queued and only change
Gmail when you press «Apply». That intermediate step is what makes a destructive action
reviewable: you see what is about to happen before it happens.

---

## Where the safety actually lives

```mermaid
flowchart TB
    MAIL["Mail content<br/>subject · sender · preview"] --> SCHEMA
    LLM["LLM output"] --> SCHEMA["Constrained decoding<br/>10 categories, a float, a string"]
    SCHEMA --> PYD["Pydantic validation"]
    PYD --> ENUM["Native PostgreSQL ENUM"]
    MAIL --> ESC["Jinja2 autoescaping<br/>never |safe"]

    ENUM --> HUMAN{{"Human approval"}}
    HUMAN --> ONE["gmail_actions.py<br/>the ONLY module that writes"]
    ONE --> WL["QUITABLES<br/>closed label allow-list"]
    WL --> GMAIL[("Gmail")]

    NEVER["NEVER: send · permanent delete<br/>UNREAD · STARRED · your own labels"]

    style HUMAN fill:#1D4ED8,color:#fff,stroke:#021237,stroke-width:3px
    style NEVER fill:#7f1d1d,color:#fff
    style ONE fill:#021237,color:#fff
```

This was built while an LLM classified the mail in the app. qwen3 now runs only in
`experiment/`, behind the same barriers.

**There is no field through which the model could request an action.** It returns one of
ten categories, a number between 0 and 1, and an explanation — and that explanation is
shown to the person but never interpreted as an instruction.

The defence against prompt injection is architectural, not phrase detection: generation is
restricted to a JSON schema **during token sampling** (not a polite request in the prompt),
anything that fails validation is discarded, the PostgreSQL ENUM is a last barrier that
holds even for writes that bypass the application, and the template autoescapes, so a mail
containing `<script>` is read but never run.

And a set of tests verify that something **does not exist**: that no module can send mail,
that only one writes to Gmail, that the removable-label list is closed, that the server
never opens a browser. They run on every push.

---

## Try it in one minute, with no Gmail account

![The MailPilot dashboard: a list of mails, with the open one showing its ten
categories](docs/dashboard.png)

```bash
python scripts/seed_demo.py
DATABASE_URL="$(grep -m1 '^DATABASE_URL' .env | cut -d= -f2-)_demo" uvicorn mailpilot.api:app
```

Ten invented mails, no credentials and no model download. It writes to
`<your_database>_demo`, so it cannot touch real mail.

Open `/?ciego=0` to see what the model proposed, and watch the first card. The model's reasoning is sound — *a confirmation with a date, a time
and a link to manage it* — and its answer is wrong anyway, at **0.95 confidence**. **Two
proposals are deliberately wrong**, because a demo where the AI is always right never shows
why the human step exists. One mail carries a `<script>` tag in its subject, so you can
watch the escaping work.

---

## What it cost to get an honest number

Eight prompt versions and several hand-labelled sets. The interesting part is not the final
percentage — it is how many ways there are to measure yourself wrong:

| Prompt | Set | Accuracy | |
|---|---|---|---|
| v2 | dev | 87.5 % | ⚠️ inflated: tuned on those same mails |
| v4 | test | 92.5 % | ⚠️ inflated: the prompt was written looking at its errors |
| **v4** | **test2** | **73.8 %** | **first honest measurement** |
| **v7** | **test6** | **82.5 %** | **honest, blind-labelled** |

**That 92.5 % was an 18.7-point mirage.** Tuning against the errors of the same set you
measure with inflates the result, and only a set nobody has touched reveals it.

### Three things measuring properly taught

**One ambiguous word cost 16 points.** The definition of `promociones` said "unsolicited
offers", and in Spanish *oferta* means both a discount **and** a job opening, so job-board
alerts landed in advertising. Fixing the wording took `trabajo` from 3/16 to 16/16. It was
not a model failure: it was an ambiguous specification.

**Showing the model's answer before asking changes the answer.** The same 160 mails, split
in half, same prompt, same day:

| | blind | seeing the proposal |
|---|---|---|
| overall accuracy | 82.1 % | 85.0 % |
| accuracy on the ambiguous category | 65.4 % | 87.5 % |

The effect concentrates exactly where the decision is doubtful: approving is one click and
disagreeing costs effort. That is why the dashboard has a blind mode — and why blind mode
is now **the default**. Of the two possible defaults, only one fails safely: forgetting
blind mode costs you a hint; forgetting to turn it on corrupts your data silently.

**The LLM's confidence is useless as a threshold.** Measured across two models and seven
prompts, the gap between hits and misses never exceeded +0.07. Asking the model to
calibrate itself made it worse. Design consequence: nothing is auto-approved on confidence.

### The plateau was in the categories, not the prompt

`otros` was the worst category in all four honest measurements. It meant two things at once
— "a newsletter I subscribed to" and "the model doesn't know" — and **no prompt version
fixes an ambiguous definition**: it only moves errors around.

So the fix was not another prompt. **The categories were defined by topic, and topics have
no edges.** Seven became ten, each now defined by a question with a checkable answer:

| | The question that decides |
|---|---|
| `personal` | did a person write this, to me? |
| `seguridad` | is this about accessing an account of mine? |
| `tramites` | are there consequences if I ignore it? |
| `compras` | is this about something I already bought? |
| `empleo` | is this about getting a job? |
| `boletines` | did I subscribe to this? |
| `social` | is this social-network activity? |
| `avisos` | is a service I use notifying me of something operational? |
| `promociones` | does it want to sell me something **now**? |
| `otros` | only "fits none of the above" |

A topic can be read ten ways; a fact cannot. And `otros` stopped being a junk drawer and
became a **health metric**: since it only means "fits nothing", it rising above 5 % is the
signal that a category is missing. Across 758 labelled mails it has come up **zero times**.

---

## Now: training my own classifier

**In progress.** The question: can a small model trained on my own labels beat `qwen3:8b`,
a far larger language model, on my own mail?

The dataset is still growing, and it is the part that takes the work:

- **Every mail is labelled by hand, and blind.** Seeing a model's guess first pushes you
  to agree with it, so an anchored label teaches the new model to copy the old one's biases.
- **371 earlier labels were thrown away**, because nothing recorded which were anchored.
  The database now has a `decidido_a_ciegas` column so that can never be lost again.
- **The split is frozen to a file** and the script refuses to regenerate it: redoing it
  would move mails between halves and silently invalidate every earlier number.

qwen3 will take the same exam. It learns nothing, so if its score moves between two test
sets, what changed is the mail and not the model.

*More in* [`experiment/README.md`](experiment/README.md).

---

## Status

- [x] **Phases 1-4** — Gmail API + OAuth · idempotent ingestion · data model · API
- [x] **Phases 5-6** — Local classification with Ollama · evaluation on blind sets
- [x] **Phases 7-8** — Proposals and decisions · dashboard, blind mode by default
- [x] **Phase 9** — Real Gmail actions: label, archive, trash, restore
- [x] **Phases 10-11** — Ten categories with checkable questions
- [ ] **Next** — my own classifier, measured against qwen3 on new mail

---

## Getting started

**Requirements:** Docker, Python 3.14 and Gmail API OAuth credentials.

```bash
python -m venv venv && source venv/bin/activate
pip install -e ".[dev]"       # editable: no reinstall after edits

cp .env.example .env          # then fill it in

docker compose up -d          # PostgreSQL
alembic upgrade head          # create the schema
```

Google credentials (`credentials/client_secret.json`) come from Google Cloud Console. The
folder is excluded from the repository.

### Use

```bash
python scripts/connect_gmail.py       # verify OAuth
python scripts/ingest.py --limit 80    # Gmail -> PostgreSQL

uvicorn mailpilot.api:app --reload
```

- `http://localhost:8000/` — **the dashboard**, in blind mode. Ten category chips per mail,
  plus a separate trash gesture, because "what is this" and "I don't want it" are two
  different questions. When a model has proposed something, `?ciego=0` shows it — at the
  cost of that batch no longer counting as a measurement.
- `http://localhost:8000/docs` — interactive API docs, generated from the type hints.

The dashboard **has no write endpoints of its own**: it serves HTML, and its buttons call
the same JSON API any other client would. Rules live in one place and the screen is not a
privileged path. A test walks its routes and requires every one to be `GET`.

### Tests

```bash
pytest                    # everything (needs PostgreSQL running)
pytest -m "not db"        # only the ones that skip the database
```

Real PostgreSQL, not SQLite, on purpose: the schema needs native ENUMs and JSONB. With
SQLite the tests would pass while production broke — the worst thing a test can do.

---

## Layout

```
experiment/         the data and the model: labelling, dataset, and qwen3 as the rival
  README.md         the experiment log
  data/             real mail, never versioned
src/mailpilot/      the application
  auth.py           OAuth credentials (the only module touching credentials/)
  gmail.py          reading the Gmail API
  gmail_actions.py  the ONLY module that writes to Gmail
  db.py             engine and sessions
  models.py         five tables + the closed enums
  schemas.py        API schemas, deliberately separate from the DB models
  emails.py         storing mail and its classifications
  proposals.py      proposals and what the user decides
  gmail_queue.py    changes requested but not yet applied to Gmail
  api.py            FastAPI: the JSON API, the only write path
  web.py            dashboard: GET routes only, HTML only
scripts/            connect Gmail, ingest from the terminal, seed the demo
docs/               architecture decisions
```

**API schemas are kept separate from database models on purpose.** Adding a column to a
table does not publish it over HTTP: exposing a field is an explicit decision.

---

## Security and privacy

- Mail content **never leaves the machine**, and **the body is never stored in the database**: only
  subject, sender and preview.
- Credentials, `.env` and evaluation data are excluded from the repository, and the history
  was audited before making it public.
- PostgreSQL listens on **`127.0.0.1` only**, and the API is always started on localhost.
- Write endpoints are an **allow-list verified by a test**: any new write route fails the
  suite until it is added deliberately. **There is no `DELETE` endpoint at all.**
- An expired token returns a 503 with instructions instead of hanging the request: the
  server can never enter the interactive browser flow.

---

## Architecture decisions

In [`docs/decisions/`](docs/decisions/), each with context, rejected alternatives and
consequences.

- [**ADR 002** — Trashing is not correcting](docs/decisions/002-tirar-no-es-corregir.md)
  — why "this is promociones" and "I'm throwing this away" are separate decisions. Merging
  them would have raised measured accuracy 3.3 points by deleting 42 % of the sample.
- [**ADR 003** — Raising the scope to `gmail.modify`](docs/decisions/003-scope-gmail-modify.md)
  — why the minimal scope **is** the security barrier, and which guarantee Google enforces
  versus which one only our code holds up.
- [**ADR 004** — Classifying archives](docs/decisions/004-clasificar-archiva.md)
  — removing INBOX is what archiving means in Gmail, and how the removable-label rule was
  narrowed rather than widened to allow it.
- [**ADR 006** — Ten categories](docs/decisions/006-diez-categorias.md)
  — defining each category by a question with a checkable answer instead of a topic.
- [**ADR 007** — Training my own classifier](docs/decisions/007-entrenar-un-clasificador-propio.md)
  — why another prompt was the wrong move, and why 371 existing labels were thrown away
  rather than reused.

---

## License

MIT
