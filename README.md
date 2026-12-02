# Unibots

A multi-user service that answers coursework left in a Nextcloud/DMS share, grounded in each user's own
knowledge folder (retrieval-augmented generation).

---

# ▶ Quick start: run it on your own computer

No domain, no server, no account needed. About 10 minutes.

**You need two things installed:**

* [Docker Desktop](https://www.docker.com/products/docker-desktop/), **open and running**
* [Python 3](https://www.python.org/downloads/) (only used to show the web page)

Open a terminal (PowerShell on Windows, Terminal on Mac/Linux) **in the folder you downloaded this repo to**.

### Step 1: Create your settings file

```
cd server
cp .env.example .env
```

### Step 2: Make your secret key

```
docker compose run --rm app python manage.py gen-secret
```

It prints one long line of letters and numbers. **Copy it.**

### Step 3: Fill in two lines in `.env`

Open `server/.env` in Notepad (or any editor) and set these two lines, leaving everything else alone:

```
APP_SECRET=paste-the-long-line-here
FRONTEND_ORIGIN=http://localhost:3000
```

Save the file. Keep a private copy of `APP_SECRET`: if you lose it, saved API keys can't be read again.

### Step 4: Start the server and create your login

```
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build app
docker compose exec app python manage.py create-admin yourname
```

The first command takes a few minutes the first time. The second asks you to choose a password.

### Step 5: Start the web page

Open `web/config.js` and make sure the line reads:

```js
window.UNIBOTS_API = "http://localhost:8000";
```

Then open a **second terminal** in the repo folder and run (leave it open):

```
cd web
python -m http.server 3000
```

On Windows, if `python` isn't found, use `py -m http.server 3000` instead.

### Step 6: Open it

Go to **http://localhost:3000** and sign in with the name and password from step 4. Then, under
**Settings**, choose OpenAI or DeepSeek, paste your API key, your DMS share link and the knowledge folder
name, press **Save settings**, then **Start bot**. (The admin page for adding more users is at
http://localhost:3000/admin.html.)

### Next time

Make sure Docker Desktop is running, then:

```
cd server
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d app
```

and in a second terminal `cd web` then `python -m http.server 3000`. Your accounts and knowledge indexes are
kept. To stop: press `Ctrl+C` in the web terminal, and run
`docker compose -f docker-compose.yml -f docker-compose.local.yml stop` in `server`.

### If something goes wrong

| You see | Do this |
| --- | --- |
| "Cannot reach the server" | Check the server is up: `docker compose ps` in `server`. Use exactly **http://localhost:3000** (not `127.0.0.1`, not another port) so it matches `FRONTEND_ORIGIN`. After editing `.env`, run the first command of step 4 again. |
| The page is blank or nothing works after double-clicking `index.html` | Don't open the file directly. Use the web server from step 5. |
| `docker` command not found / errors about the engine | Open Docker Desktop and wait until it says it is running. |
| Want to see what the bot is doing | The log box in the panel, or `docker compose logs -f app` in `server`. |
| Forgot your password | `docker compose exec app python manage.py reset-password yourname` in `server`. |

The bots only work while your computer is on and Docker is running.

---

*Everything below is for hosting on a VPS and for understanding how Unibots works. You don't need it for the
quick start above.*

## What it is

```
 web panel (web/) ──http(s)──►  your server (server/): FastAPI + one bot thread per user
 user panel + admin panel                          SQLite users · encrypted API keys · per-user index
```

* **Admin** creates accounts (web admin panel or SSH CLI) and hands out the username and password.
* **Each user** signs in, picks **OpenAI or DeepSeek**, and sets their own API key, DMS share URL and knowledge folder name,
  then starts their bot. Keys are encrypted at rest (Fernet) and are never sent back to the browser.

## Layout

| Path | What |
| --- | --- |
| `server/main.py` | HTTP API (login, settings, bot control, admin) |
| `server/manager.py` | Runs/stops one bot per user |
| `server/botcore.py` | The bot itself (WebDAV, OCR/vision, answers) |
| `server/rag.py` | Chunking, embeddings, vector index |
| `server/manage.py` | Admin CLI for use over SSH |
| `web/` | The web panel: plain HTML/JS/CSS, no build step, host it anywhere (`index.html` user panel, `admin.html`) |
| `file-bot.py` | Legacy single-file bot; reads `OPENAI_API_KEY` and `SHARE_LINK` from the environment |

## Where each part can run

| Part | Your own computer | A VPS | Elsewhere |
| --- | --- | --- | --- |
| **Server** (`server/`: API and the bots) | yes, with Docker | yes, with Docker | |
| **Web panel** (`web/`: static files) | yes, `python -m http.server` | yes, any web server | Vercel, Netlify, GitHub Pages |

The two parts are independent. The only link between them is the API address in `web/config.js` and the
panel's address in the server's `FRONTEND_ORIGIN`. So you can run everything on one laptop (see the
quick start), run the server on a VPS and the panel on your laptop, or any other mix. Vercel is optional.

## Run the server on a VPS

You need a Linux server with Docker and a domain (e.g. `api.example.com`) with an A record pointing at it.
Vercel pages are HTTPS, so the API must be HTTPS too; Caddy gets the certificate automatically.
(To run on your own computer instead, see the quick start above.)

From Windows `cmd`:

```bat
ssh user@your-server-ip
```

Then on the server:

```bash
git clone <your-repo-url> unibots && cd unibots/server
cp .env.example .env

# generate the encryption secret and paste it into .env as APP_SECRET
docker compose run --rm app python manage.py gen-secret
nano .env        # set APP_SECRET, API_DOMAIN, FRONTEND_ORIGIN

docker compose up -d --build

# create your admin account (prompts for a password)
docker compose exec app python manage.py create-admin yourname
```

Open ports 80 and 443 in the server firewall. If something else already uses 443 (a VPN, say), set
`HTTPS_PORT=8443` in `.env`, open that port instead, and put the port in the frontend address
(`https://api.example.com:8443`). **Back up `APP_SECRET`**: if it is lost, every stored API key
becomes unreadable and users must re-enter theirs.

Useful commands:

```bash
docker compose logs -f app                                  # server log
docker compose exec app python manage.py list               # accounts
docker compose exec app python manage.py reset-password bob # lockout recovery
docker compose exec app python manage.py create-user bob
git pull && docker compose up -d --build                    # update
```

Data (SQLite DB and every user's index) lives in the `unibots-data` Docker volume, so it survives
rebuilds. Run it as a single process; bots are threads inside it.

## Host the web panel on a VPS or Vercel

The panel is static, so any static host works: Vercel (below), Netlify, GitHub Pages, or the same
VPS behind nginx or Caddy (copy the contents of `web/` to its web root). Whichever you pick, the panel's
address goes into the server's `FRONTEND_ORIGIN`, and an HTTPS panel needs the API to be HTTPS too.

On Vercel:

1. Edit `web/config.js` and set `window.UNIBOTS_API` to `https://api.example.com`.
2. Commit, then in Vercel import the repo and set **Root Directory** to `web`. No build command is needed.
3. Put the resulting URL (e.g. `https://your-app.vercel.app`) in the server's `.env` as `FRONTEND_ORIGIN`
   and run `docker compose up -d` again. A mismatch shows up as "Cannot reach the server".

Sign in at your panel URL with the admin account, open **Admin panel**, and create accounts. The password
is displayed once; copy it and send it to the user.

## How a user sets up

1. Sign in, choose the **AI provider** (OpenAI or DeepSeek) and enter that provider's **API key**, the
   **DMS share URL** (folder link with edit permission) and **Knowledge folder name** (the folder in the
   share that holds reference material). The key is checked with the provider before it is saved.
2. Press **Start bot**. The log panel shows indexing and answers as they happen.

Changing the DMS URL clears that user's index; changing other settings restarts their bot. Switching
provider needs the new provider's key and rebuilds the index (the two providers use different embeddings).

## What the bot does

Reference files (`.pdf .docx .txt .md`) in the knowledge folder are chunked and embedded; only files
whose etag changed are re-embedded.

| | OpenAI | DeepSeek |
| --- | --- | --- |
| Answers and images | `gpt-5` | `deepseek-flash` (the DeepSeek model that accepts images) |
| Knowledge-folder embeddings | `text-embedding-3-small` via the user's key | `bge-small-en-v1.5`, run on the server (DeepSeek has no embeddings API) |
| Structured replies (image type, MCQ letter) | JSON schema enforced by OpenAI | JSON mode; validated and retried by the server |

Models can be changed in `.env` (see `.env.example`). Question documents become
`<name>_answers.md` with citations and a "Sources used" list. Every question in a screenshot is read
and classified (single-answer MCQ, select-all MCQ, fill in the blanks, short answer, open-ended):

| Screenshot contains | Result |
| --- | --- |
| One single-answer MCQ | renamed `c-<name>` |
| One select-all MCQ | renamed `a+c-<name>` |
| Several MCQs only | renamed `1c_2a+d-<name>` |
| Any written answer, or a mix | every answer in `<name>_answer.md` |

A `~` after the letters (`c~-<name>`) means the answer is **uncertain**: two independent attempts
disagreed, or the model's confidence was low. Details and the alternative answer are in `<name>_answer.md`.

Safeguards: every MCQ is answered twice independently (a third time if they disagree); calculations
are set up by the model but computed exactly on the server; a screenshot that looks misread is read
again; half-uploaded files wait; temporary errors (network, rate limits) are retried up to 3 times
before an image is renamed `error-<name>`; a rejected key or empty balance stops the bot with the
reason shown in the panel; a crashed bot restarts itself.

## Security notes

* Passwords: scrypt. Sessions: random tokens stored hashed, 7-day expiry, revoked on password change/disable.
* Login is rate-limited per username and per IP.
* Share URLs must be `https://host/s/<token>` and resolve to a public address (blocks server-side
  requests to internal networks). Set `ALLOWED_DMS_HOSTS=dms.uom.lk` to restrict users to your DMS only.
* The admin panel never shows users' API keys, only the last four characters.
* Users' keys are spent by the bots on your server; disable an account to stop its bot immediately.
