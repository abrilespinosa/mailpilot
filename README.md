<h1 align="center">
  <picture>
    <source srcset="src/mailpilot/static/logo-dark.svg" media="(prefers-color-scheme: dark)">
    <img src="src/mailpilot/static/logo.svg" alt="" width="64">
  </picture>
  <br>
  MailPilot
</h1>

<p align="center">
  <a href="https://github.com/abrilespinosa/mailpilot/actions/workflows/tests.yml"><img src="https://github.com/abrilespinosa/mailpilot/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3.14-blue" alt="Python 3.14">
  <img src="https://img.shields.io/badge/AI-100%25%20local-0067B8" alt="AI 100% local">
</p>

MailPilot turns a real Gmail inbox into a labelled dataset, to train a model that sorts new
mail into ten categories. Nothing changes in Gmail until I approve it.

> **🚧 In development.** The app works. I'm now building my own scikit-learn classifier,
> trained on emails I label by hand. Results will be published here.

![Dashboard with a list of emails. The open one shows its ten categories.](docs/dashboard.png)

*The interface is in Spanish, the language of my inbox. The emails shown are invented.*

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

    style H fill:#0067B8,color:#fff,stroke:#021237,stroke-width:3px
    style C fill:#021237,color:#fff
```

1. **Load.** It reads the subject, sender, preview, date and labels of each email. The body
   is never stored in the database.
2. **Decide.** I choose a category or move the email to trash.
3. **Apply.** Changes wait in a queue and reach Gmail only when I press «Aplicar en Gmail».
4. **Learn.** My decisions become the training data.

## The experiment

**Can a small model trained on my own labels beat `qwen3:8b`, a much larger language model,
on my own mail?** Both will take the same test, on emails neither has seen.

What I have learned about the data so far:

- **Label blind.** Seeing a model's guess pushes you to agree with it. On the most ambiguous
  category, qwen3's measured accuracy went from 65.4 % to 87.5 % just by showing its answer
  first.
- **Never tune on the test set.** One prompt scored 92.5 % on emails I had used to improve
  it, and 73.8 % on new ones.
- **Define categories with questions, not topics.** Each one has a question you can check:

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

The method is in [`experiment/README.md`](experiment/README.md) (in Spanish).

## Safety and privacy

- **Mail never goes to an external AI.** Every model runs on my computer.
- **It cannot delete permanently.** It can only move mail to trash, where Gmail keeps it for
  30 days.
- **It never sends mail.** Only one module writes to Gmail, and a test checks both rules.
- **It runs on localhost only,** because it has no login.

## Stack

Python · FastAPI · Jinja2 · PostgreSQL · SQLAlchemy · Alembic · scikit-learn · pandas ·
Ollama · Docker · pytest · GitHub Actions

## Try it without a Gmail account

You need Docker and Python 3.14.

```bash
python -m venv venv && source venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # then fill it in
docker compose up -d

python scripts/seed_demo.py   # ten invented emails, in a separate database
DATABASE_URL="$(grep -m1 '^DATABASE_URL' .env | cut -d= -f2-)_demo" uvicorn mailpilot.api:app
```

Open `http://localhost:8000`.

<details>
<summary>Use it with your own Gmail</summary>

Create OAuth credentials for the Gmail API in Google Cloud Console and save them as
`credentials/client_secret.json`. Then:

```bash
alembic upgrade head              # create the tables
python scripts/connect_gmail.py   # give permission
uvicorn mailpilot.api:app
```

</details>

Run the tests with `pytest`. They need PostgreSQL running.

## Project layout

| Folder | What it holds |
|---|---|
| [`experiment/`](experiment/) | Data and model |
| [`src/mailpilot/`](src/mailpilot/) | The application |
| [`scripts/`](scripts/) | Connect Gmail, load emails, create the demo |
| [`tests/`](tests/) | Tests against a real PostgreSQL |
| [`docs/decisions/`](docs/decisions/) | Why it is built this way (in Spanish) |

## License

[MIT](LICENSE)
