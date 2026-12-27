# OBP-Sentinel

A long-running companion to OBP-API. It watches a running instance for hours, works out what is
actually going wrong or getting slower, and recommends **the few improvements that matter most**,
without overwhelming developers with suggestions. It also reviews the source code of the endpoints
that can be reached, looking for security problems such as SQL injection or missing authorisation
checks, even where the logs show nothing wrong.

More about Senti, and how to get it for your own system: [senti.tesobe.com](https://senti.tesobe.com/).

## How it works

```
┌──────────────┐   every 2 min      ┌──────────────┐   every few hours  ┌──────────────┐
│  Collector   │ ─────────────────▶ │   SQLite     │ ─────────────────▶ │   Analyst    │
│  (plain code,│  log cache,        │  (memory)    │  aggregates,       │  (Claude)    │
│   no LLM)    │  Telemetry         │              │  trends, history   │              │
└──────────────┘                    └──────────────┘                    └──────┬───────┘
                                          ▲                                    │
                                          │  feedback (relevant … dismissed)   ▼
                                          └──────────────────────────── digest: top 1–3
```

- **Collector** (`senti run` or `senti collect`): polls `GET /obp/v5.1.0/system/log-cache/{level}`,
  `GET /obp/v7.0.0/management/telemetry` and `GET /obp/v6.0.0/management/aggregate-metrics`. Log lines are normalised into **signatures**: ids, numbers,
  quoted values, UUIDs, emails and IPs are stripped, so one problem is one signature. Each signature is
  counted per 15-minute bucket. The latest 5 lines of each signature are kept for the analyst (a new one replaces the oldest when 10 minutes have passed since the newest, and lines older than `SENTINEL_RETENTION_DAYS` go; deleted lines are overwritten in the file), masked before they are stored (`masking.py`): email addresses, UUIDs, IP addresses, JWTs, Bearer tokens, the values of user names and secrets written as name=value (username, password, client_secret, token and the like), IBANs, card numbers and numbers of 8 digits or more become `<kind#hash>`. The hash is keyed with a secret of Senti's own (`sentinel-mask.key` in Senti's folder, readable only by its user), so the same value has the same hash in every line and instance and a pattern still shows, but the value cannot be read back or guessed by hashing every possible one. The key is replaced every 30 days and the old one is thrown away: a leaked key exposes only its own month, and a pattern that spans the day of the change is not seen. No Claude run may read or change the key or `.env` (`analyst.secret_rules`, deny rules on every run). Because a log line can carry text written to steer the run that reads it, each run is also held to reading: it may read only its own folders (`analyst.read_rules`: the source or worktree it works on, and Senti's folder), its `git` is `safegit.py` (`shims/git`, first on the run's PATH), which refuses the options that would run another program, write a file or read outside the repository (`git grep -O`, `--output`, `--ext-diff`, `--textconv`, `--no-index`), and the analyst and source scanner may not use `senti ignore`, `senti feedback` or `senti config`. Names and other free text a service writes into a line are not caught, and quoted values are kept. Samples stored unmasked (before masking, or by a Senti still running older code) are masked the next time Senti opens the database; copies of databases made before (`*.db.*.bak`) still hold them unmasked. Telemetry counters are stored as snapshots so rates and latencies can be
  compared between windows. Aggregate metrics (call count, response times, distinct users, consumers
  and consents) are fetched once per bucket after it ends.
- **Analyst** (the Claude Code subagent in `.claude/agents/senti-analyst.md`): reads
  `senti summary` (aggregates over the last hours compared with the hours before), investigates the
  OBP-API source, and records findings scored by impact, confidence, effort and trend.
- **Source review**: besides what the logs point at, Senti reads the code of the endpoints that can be
  reached, looking for SQL injection, missing authorisation checks and similar problems. It is on from the
  start, and turned off and on again with Stop and Go on the page; while it is off, the page says so at the top. While on, the source scanner reviews `SENTINEL_SCAN_ENDPOINTS` (2)
  endpoints every `SENTINEL_SCAN_MINUTES` (10), each scan capped at `SENTINEL_SCAN_BUDGET_USD` (3),
  with the agent in `.claude/agents/senti-source-reviewer.md`. Whether it is on survives restarts. Once a day (and when the commit changes) the collector lists the endpoints each
  instance serves (`GET /obp/v6.0.0/api/versions` and the resource docs of each active version) and the Roles
  anyone holds there (`GET /obp/v7.0.0/reachable-roles`: Role names only). `senti source next` puts first
  the endpoints that need no login, then those that need a login but no Role, then those whose Role someone holds, across all instances (how often an
  endpoint is called does not matter for security); endpoints whose Role nobody holds come last. The code read is the OBP-API
  checkout's HEAD, assumed to be the latest develop (read with `git show`: Senti never touches the
  working tree or fetches). What was read is kept in `sentinel-source.db` (`SENTINEL_SOURCE_DB`), shared by
  all instances, by content: whole files, and for files of more than 500 lines each function read
  (`path#name`). An endpoint comes back only when its own code, or a file or function it was read with,
  changes. The same record is written as text to `SENTINEL_REVIEW_DIR` (`source-review/`, kept out of
  this repo's git): `endpoints.jsonl` and `units.jsonl`, one sorted line per endpoint and per file or
  function, so it can be kept in a private git repo. Senti never commits it, and reads it back when its
  database lacks reviews (a new machine).
- **SonarCloud** (`SONARCLOUD_PROJECT`, e.g. `OpenBankProject_OBP-API`): every hour Senti reads SonarCloud's
  analysis of OBP-API, which needs no login for a public project. SonarCloud lists thousands of issues, nearly all
  about style, so Senti keeps only security issues of medium severity or above, security hotspots still to
  review, reliability issues of high severity or above, every bug and vulnerability (because those set SonarCloud's
  Reliability and Security ratings, whatever their impact), and every issue of medium severity or above that is new on
  the pull request for the branch your checkout is on. It leaves out test code, except a blocker or critical bug or
  vulnerability, which alone pulls a rating down to E or D: Fix this most often finds a made-up value there and marks it
  NOSONAR, or replaces it with a placeholder. The issues of one rule in one file
  make one finding, with a link to each issue on SonarCloud. A finding SonarCloud no longer reports is marked fixed,
  unless you acted on it or dismissed it. A committed fix that SonarCloud still reports, in an analysis of a commit that includes the fix, did not clear it: the finding opens again, its fix marked failed with why, for Try fixing again. Fix this fixes all the open findings of one rule in one change, so the others leave the queue and SonarCloud's next analysis closes them. Each SonarCloud issue is held as one finding, even when an older Senti kept it under the older key that named the project. When Fix this finds that a SonarCloud issue is not a problem (a made-up password in a test, say), it changes no code: it adds a `NOSONAR` comment with the reason at the end of the line, so SonarCloud stops reporting it, and runs no tests for a change that only adds such comments. It never does this for a security hotspot, which a person marks Safe on SonarCloud, nor for a secret or token found by one of SonarCloud's `secrets:` rules, which ignore NOSONAR: there it replaces a made-up or example value with a placeholder that is not shaped like a real one. Nor in the markup of a Vue, Svelte or HTML file, where SonarCloud reads no NOSONAR comment: there it changes the markup. `senti sonar` reads it now. Senti never changes anything on SonarCloud.
- **Container image** (`image` on a service in senti.toml, e.g. `docker.io/openbankproject/obp-api:latest`): Senti asks the registry every hour whether the image has changed, and scans it with [Trivy](https://trivy.dev) when it has, or once a day. Trivy reads the image straight from the registry, so Senti needs no Docker. It tells the base image (the operating system packages the image is built on) apart from the app (the libraries the service ships). Senti keeps the high and critical vulnerabilities that have a fix: those of the base image make one finding, those of the app one finding per library. A finding the scan no longer reports is marked fixed. Fix this may change the Dockerfiles git tracks in the checkout (only those files, not the rest of `.github`), so it can fix a base image finding itself, for example by adding `RUN apk upgrade --no-cache` after an Alpine `FROM`. A change to Dockerfiles alone is not compiled or tested, because CI builds the image once it is pushed. `senti image` scans now and prints the counts of both parts, at every severity; `senti image --last` prints the last scan. Install Trivy where Senti runs (or set `SENTINEL_TRIVY_COMMAND`); its first scan downloads its vulnerability database, a few GB in its cache.
- **Build** (GitHub Actions): for each service with a checkout, Senti reads the GitHub Actions of the repository
  the checkout pushes to, on the branch it pushes to (git's `@{push}`, else `origin` and the current branch). The
  latest run of each workflow counts; with `workflows = [...]` in the service's entry in `senti.toml`, only those
  workflows count. The result is shown at the top of the page. While `senti run` runs, Senti also checks every
  quarter of an hour: a workflow whose latest run failed becomes a "Fix the build" finding, which follows the
  workflow's latest failed run while it keeps failing and is marked fixed when it passes again, unless you acted on
  it or dismissed it. `senti build` checks now. Set `GITHUB_TOKEN` for a private repository, a higher rate limit
  (GitHub allows 60 requests an hour without one) and the failed steps' failure lines from each failed job's log. GitHub serves job logs only to a logged-in caller, even for a public repository: a token with read access to public repositories is enough for those.
- **Digest** (`senti digest`): the only thing people see. It is written only after enough hours of
  watching, holds at most 3 suggestions (and 10 a week), skips anything below the priority threshold or
  seen in only one bucket, and never repeats what was suggested, acted on, dismissed or fixed. When nothing
  qualifies it says so. To review, the page's tab of suggested findings, holds between 2 and 5 (`SENTINEL_MIN_TO_REVIEW`, `SENTINEL_MAX_TO_REVIEW`): a digest never takes it above 5, and whenever it holds fewer than 2, Senti suggests the best findings that qualify at once, without waiting for hours of watching or counting against the week. It holds fewer than 2 only when nothing else qualifies, and never a finding you have already responded to.
- **Put first**: above the list of every tab, a button for each kind of finding in that tab (Security, Bug, Reliability, Performance, API contract, Readability), with how many. Pressing one puts that kind at the top of the list, each part still in its usual order, and opens the first of them; it stays chosen as you move between tabs, and pressing it again goes back to the usual order.
- **Feedback** (`senti feedback`): relevant / important / urgent / acted / dismissed / later / fixed.
  Relevant, Important and Urgent say how much a finding matters to you and leave it where it is; on the page,
  Urgent also puts it at the head of the Fix this queue. The Your ratings tabs (Urgent, Important, Relevant,
  Skipped, Dismissed) list every finding you gave that rating, whatever stage it is at; on the Urgent, Important and
  Relevant tabs, Fix all queues Fix this, with tests, for each of them it has not been tried on, and Fix all without tests does the same without running tests. Later is Snooze
  on the page. `acted` means someone tried
  to act on the suggestion; the analyst then checks whether the problem went away. Dismissing a finding also
  hides its signatures from future summaries.
- **Answering comments** (`replies.py`): when you save a comment on the page, Claude answers it in the background,
  reading the finding, what was done about it and the code. If the comment asks for something Senti can do (rate,
  skip, dismiss, mark fixed, Rescan, fix again), Senti does that one thing; Claude itself only reads. Only the
  latest comment and its answer are kept on the finding.
- **Learning from your responses**: across all instances, Senti counts per category how many findings you acted
  on (relevant, acted, fixed, or committed a fix; important counts twice, urgent three times) and how many you
  dismissed. Once a category has 3 responses, its
  findings are shown and put in the digest earlier or later (priority × a weight from 0.5 to 1.5); a finding of
  impact 4 or more is never put later. The analyst also reads your reasons for dismissing findings, so it does not
  raise that kind of problem again. Only what you choose to do counts, not what you open or read; Rescan marking
  a finding fixed does not count either. The page says what it has learned above the tabs, with Forget to start again.
- **Focus** (`focus.py`): each service has a Focus box under its row at the top of the page, where you say in your own words what Senti should look at first. It is saved for every instance of the service. Every AI run on the service is told it (`context.py`), and on OBP-API the source review is too: the analyst looks into what it names first and marks each finding within it `in_focus`. A finding in focus has its priority multiplied by 1.5 (`FOCUS_WEIGHT`) and shows In your focus; its impact and confidence are still scored on their merits. Saving a new focus clears the marks, and the next analysis judges the findings again. `GET /api/focus` lists the focus of each service and `POST /api/focus` (`{"service": ..., "focus": ...}`) saves one.

Towards a running OBP-API instance Senti is read-only: it does not change log levels or any other setting.
It changes OBP-API's source only when you ask it to. When you press Fix this (or Fix all), Claude edits your
OBP-API checkout and stages the change for you to check. Senti commits only when you press Commit, and it
never branches, pushes or opens pull requests.

Fix this works through one queue per instance. The queues take turns, so only one fix runs at a time across Senti, and Pause queue pauses them all. While another instance's queue is running, the Being fixed lane of the others says so in an amber note, Another queue is running, with the instance and what it is working on, linked to it. The grid and each instance's pages show the same at the top, in an Active queue panel left of Linked Sentis (`GET /api/fix-queue/active`), or Queue paused when it is. **Focus on this instance**, beside Pause queue, adds the instance to those Senti focuses on, as many as you like: the other instances' queues start nothing new, not even a probe, while any focused instance's queue has a finding or feature request waiting or being worked on, and the focused ones take turns as usual (`POST /api/fix-queue/focus?instance=...` with `{"on": true}` or `false`). A prepared fix may still move to To commit. Once their queues are empty the others go on, and each focus stays until you press Stop focusing here on its page, so what you queue there later goes first again. The Active queue panel names the instances Senti is focused on. On the grid, **Focus** at the start of a service's Focus row focuses on all its instances, and **Focused · stop** takes them all out; a service shows as focused when any of its instances is (`POST /api/fix-queue/focus-service` with `{"service": ..., "on": true}`). Each queue goes in this order: a fix for a failing build first, then anything moved to the front (the most recently moved first), then the other findings by your rating and priority, then feature requests, then careless-edit probes and test coverage measures. A probe runs only when no instance's queue has a finding or feature request waiting: fixes come first everywhere. Move to front, on a queued finding or feature request, puts it next; rating a finding Urgent does the same. While a fix waits for your working tree, Senti carries on in the background: it prepares the next fixes (up to `SENTINEL_FIX_AHEAD`, 10 by default), and runs coverage measures, and probes when nothing else is queued anywhere, so the queue is never held up by you. A prepared fix moves to To commit as soon as you have committed or discarded the one before, when none of your commits since it was prepared changed its files (what the other changes do to it, CI checks once you push). Otherwise Senti first compiles it again on your new commit, once it has finished what it is doing. The page always says what Senti is doing and since when, so a long wait is explained. **Apply efficient queue order**, beside Pause queue, changes two things until **Undo queue order**: the queued findings are fixed in clusters by the files they name (linked through any shared file), so fixes to the same file reach To commit one after another, after a failing build and what was moved to the front; and up to 5 prepared fixes are staged at once when none of them changes the same file. Each is still its own commit: Commit commits only that fix's files (`git commit -- <files>`, so your edits to them go in too) and leaves the others staged. `POST /api/fix-queue/order` with `{"efficient": true}` or `false` does the same.

## Configuration: senti.toml and .env

Senti reads two files in its folder, and each setting belongs in exactly one of them.

- **`senti.toml` says what Senti watches.** It lists the services (kind, repository, checkout, sources, SonarCloud project, container image, workflows and notes), the environments, and the instances (service, environment, URL, Prometheus and Loki selectors, and the prefix of their credentials). It also holds the Prometheus and Loki servers and the optional `[signal]` section. It holds no secrets. `senti.example.toml` shows the shape.
- **`.env` holds secrets and tuning.** The secrets are each instance's credentials, this Senti's Signal client, `GITHUB_TOKEN`, `SONARCLOUD_TOKEN`, `PROMETHEUS_TOKEN`, `LOKI_TOKEN`, `ANTHROPIC_API_KEY` if you use one, and the git author settings. The tuning is the `SENTINEL_*` settings, such as budgets, intervals and the page's address. `.env.example` lists them.

The two files meet by name. An instance with `credentials = "LOCAL_OIDC"` in `senti.toml` makes Senti read `LOCAL_OIDC_CLIENT_ID`, `LOCAL_OIDC_CLIENT_SECRET` and `LOCAL_OIDC_ISSUER` from `.env`. You choose the prefix for each instance: none is built in. Today every instance signs in with an OIDC client. When a service needs another kind of credential, such as a consumer key, a token or a password, `senti.toml` will say which kind, and its values will go in `.env` under the instance's prefix.

Secrets stay out of `senti.toml` for two reasons. The file can then be shared, compared or kept in a private repository. And a hosted Senti can take its secrets from the platform's secret store as environment variables, which is what `.env` stands for on a laptop, while the list of what it watches stays ordinary configuration. Neither file is committed to Senti's repository.

A tuning setting can be given for one instance by putting the instance's id in capitals in front of it, such as `APISANDBOX_SENTINEL_POLL_SECONDS`. Without that prefix, it applies to every instance.

Which OBP-API version each call uses is not a setting. Each call uses a version that serves it, written in the code and checked by the OBP-API contract in `obp-api-contract/`.

The older way, listing the instances in `.env` (`SENTINEL_INSTANCES`, and settings such as `LOCAL_OBP_BASE_URL` and `OBP_API_SOURCE`), still works for now but is deprecated. Senti says so in its log, on the findings pages and on the Setup page. `senti config import-env --write` saves that setup as `senti.toml`. Then remove those lines from `.env`, and restart Senti.

## Setup

Once Senti runs, its Setup page (`/setup`, linked at the top of the page) shows what it watches and what is still missing: the setup file, Claude Code, each service's checkout and whether Fix this works for it, and each instance with whether Senti is connected and what to do about each problem.

1. In OBP-API's props, enable the log cache (it needs Redis):

   ```properties
   redis_logging_enabled = true
   redis_logging_min_level = INFO
   ```

2. Senti calls OBP-API as a **Platform App**, with its own application token (OAuth2 client
   credentials from OBP-OIDC), so it needs no OBP user or password.
   - OBP-OIDC creates the client `obp-sentinel` at startup. Copy its client id and secret into `.env`, under the prefix the instance names in `senti.toml` (see Configuration above).
   - The first call with that token creates its Consumer in OBP-API. An administrator marks that
     Consumer as a Platform App (`POST /obp/v7.0.0/management/platform-apps`).
   - While the collector runs, Senti declares the Scopes it needs
     (`PUT /obp/v7.0.0/consumers/current/platform-app`), the way the Portal and API Manager do from
     their `/status` check. OBP refuses this until the Consumer is marked, so Senti retries on every
     poll until accepted (no restart needed), then re-declares hourly. It declares
     `CanGetSystemLogCache<Level>` for each level in `SENTINEL_LOG_LEVELS`, `CanGetTelemetry` and `CanReadAggregateMetrics`,
     and, optional, `CanGetReachableRoles` for the source review (an OBP-API too old to know it gets the
     others only). It logs any required ones that are missing. The administrator
     sees them in `GET /obp/v7.0.0/management/platform-apps` and grants them
     (`POST /obp/v7.0.0/consumers/CONSUMER_ID/scopes`).

3. Configure and install:

   ```bash
   cp senti.example.toml senti.toml   # what to watch: then edit
   cp .env.example .env               # secrets and tuning: then edit
   uv sync
   uv run senti collect --once   # check that it can reach OBP-API
   uv run senti status
   ```

4. Give Senti Claude Code, for the analyst, the source review and Fix this. Senti never calls the
   Anthropic API itself: it starts `claude -p ...` (`SENTINEL_CLAUDE_COMMAND`), which signs in the way
   Claude Code does for the user running Senti, and spends from that account.
   - Install Claude Code for that user and log in once (`claude`, then exit). Or, instead of a login, set
     `ANTHROPIC_API_KEY` in `.env` or in the environment of the shell that starts Senti: the runs
     inherit it.
   - If `claude` is not on the PATH of the shell that starts Senti (a terminal opened with `bash -c`
     may not read your login shell's PATH), set `SENTINEL_CLAUDE_COMMAND` to its full path, e.g.
     `/home/you/.local/bin/claude`.
   - Set the service's `source` in `senti.toml` to its checkout: the runs read its source.
   - Each run is capped: `SENTINEL_ANALYSE_BUDGET_USD` (10) per analysis, `SENTINEL_SCAN_BUDGET_USD` (3)
     per source scan, `SENTINEL_FIX_BUDGET_USD` (15) per fix, 5 per Resilience probe. The caps are in dollars at API prices, as Claude Code
     counts them. On a Claude subscription such as Max nothing is charged: they only stop a run that goes on and on.

   While any of this is missing, the page lists "Senti cannot run Claude Code" under the things to fix,
   with what to do. Senti still collects; it just analyses nothing.

   **Running Senti as another user.** The Claude Code runs have the file access of the user running
   Senti. To keep them out of your home directory, run Senti as a separate user with its own Claude
   Code and login. That user needs:
   - its own environment, as `.venv` may point at a Python in your home:
     `UV_PROJECT_ENVIRONMENT=.venv-agent uv sync`, then `UV_PROJECT_ENVIRONMENT=.venv-agent uv run senti run`;
   - write access to Senti's databases (`sentinel*.db`, `-shm`, `-wal`), e.g. through a shared group and
     `chmod g+rw`;
   - git's trust in the OBP-API checkout, which another user owns:
     `git config --global --add safe.directory <the checkout>`.

### Several OBP-API instances

Senti can watch several instances at once, each probably running different code. List each as an `[[instance]]` in `senti.toml`, with its own URL and credentials prefix. Each instance has its own database (`sentinel-<name>.db`),
digests (`digests/<name>/`), collector and analyst. The commit an instance runs is read from its public
root endpoint on every poll, and the analyst reads the source at that commit.

`run`, `collect` and `ui` cover all instances (or one with `--instance`). The other commands work on one
instance: `senti --instance staging status`, or set `SENTINEL_INSTANCE`; with a single instance there
is nothing to choose.

### Senti's folder

Senti keeps everything in its own folder: `.env`, `senti.toml`, the databases, digests, the source review record and `work/`. Relative paths are resolved against that folder, wherever `senti` is run from. It is `SENTI_HOME` if set, else the nearest folder upwards that holds `senti.toml` or Senti's agent files. `senti` sets `SENTI_HOME` when it starts, so the analyst, the source review and Fix this, and the `senti` commands they run, all use the same folder. Run outside it without `SENTI_HOME`, `senti` refuses to start rather than make new, empty databases there.

### Services, environments and instances: senti.toml

Senti reads what it watches from `senti.toml` in its working directory (or the file named by `SENTI_SETUP`): the services, each with its kind, repository and checkout; the environments (local, test, staging, production, or your own names); and the OBP-API instances, each with its URL and the prefix of its OIDC client settings in `.env` (`credentials = "LOCAL_OIDC"` reads `LOCAL_OIDC_CLIENT_ID`, `LOCAL_OIDC_CLIENT_SECRET` and `LOCAL_OIDC_ISSUER`). Secrets never go in the file. The tuning settings (`SENTINEL_*`) still come from `.env`. `docs/generic-services-plan.md` explains where this is going.

`senti.example.toml` shows the shape, and `senti.toml` is not committed, like `.env`. `senti config import-env` prints today's setup from `.env` as `senti.toml`; `--write` saves it. Each instance keeps its name as its id, so its database and digests stay where they are. Rename an environment in the file if you like: the id stays. Senti reads the file from its next start.

A service can also be read through Prometheus and Loki. Name the servers in `[prometheus] url` and `[loki] url`, the service's `sources` (for example `["prometheus", "loki"]`, or `["obp", "prometheus"]` for OBP-API, where each kind of data comes from the first source that offers it), and on each instance which of the data is its own: `prometheus = 'job="shop",instance="shop-1:9464"'` (label matchers) and `loki = '{app="shop",env="production"}'` (a stream selector). `PROMETHEUS_TOKEN` and `LOKI_TOKEN` in `.env`, if set, are sent as bearer tokens. A Loki with `auth_enabled` needs its tenant: `tenant = "1"` in `[loki]` is sent as `X-Scope-OrgID`. By default a level's lines are those whose text names the level; with `level_from = "detected_level"` in `[loki]` (Loki 3) they are the lines Loki itself gives that level, so a line that only mentions the word does not count. Colour codes in the lines are removed. A service read only this way needs no OIDC client.

Senti can watch itself: a service with `kind = "python"` and `sources = ["senti"]`, and an instance of it with no `url` and no credentials (`senti.example.toml` shows one): its address is Senti's own page (`SENTINEL_UI_HOST`, `SENTINEL_UI_PORT`). The `senti` source reads Senti's own warning and error lines from memory, as `senti run` writes them, and the commit Senti runs from its checkout. It signs in nowhere and is in no OBP-API's app directory. Its findings are about Senti's own code, and the Changes page lists Senti's checkout too.

One SonarCloud project can cover several services of a monorepo, such as OBP-Frontend's apps: give each service the same `sonarcloud`. Each then keeps the issues in its own folder (`apps/portal` for the Portal), and the first of them, in the order Senti lists them, also keeps those in no service's folder, such as the shared code, the root and the workflows. Each project is read into the first instance of each service.

Under each service's name, the grid shows SonarCloud's Security, Reliability and Maintainability ratings (A to E, as SonarCloud shows them); the other figures are in their tooltip. They link to the service's SonarCloud page, which shows all the figures at the top, coverage and duplicated lines included, with a link to the project on SonarCloud (`GET /api/sonar-figures`, by service; a monorepo's service gets its folder's figures, and the gate is the whole project's). Senti asks SonarCloud for them at most every 15 minutes. Above them it shows the service's checkout's git remotes, the one branches are pushed to first, each linked to its page; a token kept in a remote's address is never shown.

An app that OBP-API lists in its app directory but that Senti does not know, such as a project's own app, can be watched like the OBP apps: give its service `app_directory = "public_<name>_url"`, the app directory entry with its URL, and, when it serves its log cache and Telemetry somewhere other than `/monitoring`, `monitoring_path`. Senti then finds it in each OBP-API instance's app directory, reads it with that instance's token, and needs no instance of it in `senti.toml`. The app must serve `GET <monitoring_path>/log-cache/{level}` and `GET <monitoring_path>/telemetry` as the OBP apps do, guarded by the same OBP Roles.

Senti can also review the code of a service it cannot watch, such as a program that runs on a device out of its reach: give the service `sources = ["code"]` and an instance of it with no `url` and no credentials. The `code` source reads nothing over the network, only the commit checked out in the service's `source`. With no logs to follow, the analyst of that instance reviews the code itself instead: a few files each run, the most important and most recently changed first, and it raises only what it can point to in the code, each finding starting "Whilst reading the source code at <commit> I noticed". When only part of a repository is the service's code, set `source` to the checkout and `folder` to where the code is in it (`folder = "server"`): Fix this then works in a worktree of the whole checkout and builds in that folder, and Claude is told where the code is. A Rust service (kind `rust-tracing`) is fixed with cargo, run in its folder: `cargo check --all-targets` to compile the code and its tests, and `cargo test -- <names>` for the tests that cover a change. A fix may change `src/`, `tests/` and, for a Cargo workspace, `crates/`, where its member crates are by convention. Only its default features are built, so the system libraries they need must be installed where Senti runs.

A service that cannot check a token can serve its log cache and Telemetry with no sign-in, on a loopback address only, as OBP-Bank-Node does (`monitoring.bind` in its config): it runs on a bank's own network, far from any OBP-API or identity provider. Give its service `sources = ["monitoring"]` and each instance a `url` on localhost (`senti.example.toml` shows one). The `monitoring` source reads `<url>/monitoring/log-cache/{level}` and `<url>/monitoring/telemetry` in OBP-API's shape, with no credentials; Senti refuses a url that is not on this machine. The Telemetry says which commit runs.

A service's kind says what its code is: `obp-api`, `sveltekit` (API Manager, Portal, Cohort, Sandbox Populator, Conformator), `vue-express` (API Explorer II), `scala-http4s` (OBP-OIDC) `spring-boot` (Java or Kotlin on Spring Boot, built with Maven: Fix this works for it too) `rust-tracing` (a Rust service that logs the tracing crate's JSON lines; its message is the template and its fields the values; Fix this checks it with cargo and runs the tests named) `python` (a Python service managed with uv that logs with the logging module, such as Senti; Fix this compiles it and runs its pytest tests) or `go` (a Go service that logs with the standard log package, `2026/12/03 11:22:33 WARNING: ...`, such as OBP-Stripe; Fix this compiles it with its tests and runs the tests named). What Senti learns from your responses is kept per kind: dismissing a kind of finding on the Portal does not push it down on OBP-API.

### Apps: API Explorer II, the API Manager, the Portal, Cohort, OBP-OIDC, the Sandbox Populator, Conformator, Opey II, OBP-MCP, OBP-Stripe

These apps serve their own log cache and Telemetry, in OBP-API's shape, at `/api/monitoring/...` (API Explorer
II) and `/monitoring/...` (API Manager, Portal, Cohort, OBP-OIDC, Sandbox Populator, Conformator, Opey II, OBP-MCP, OBP-Stripe). Each is listed on the app's `/status` page. They check
Senti's token with OBP-API (`GET /obp/v7.0.0/banks/SYS/my/roles/ROLE`), so they need the same Roles as
OBP-API's own endpoints: `CanGetSystemLogCache<Level>` (or `CanGetSystemLogCacheAll`) and `CanGetTelemetry`.

Senti finds each OBP-API instance's apps in its public app directory (`GET /obp/v6.0.0/app-directory`:
`public_obp_api_explorer_url`, `public_obp_api_manager_url`, `public_obp_portal_url`, `public_obp_cohort_url`,
`public_obp_oidc_url`, `public_obp_sandbox_populator_url`, `public_obp_conformator_url`, `public_obp_opey_url`, `public_obp_mcp_url`, `public_obp_mcp_internal_url`, `public_obp_stripe_url`), read at startup and kept in
the instance's database for when OBP-API cannot be reached. Each app becomes an instance of its own, named
`<instance>-<app>` (`local-explorer`; OBP-MCP's two instances, OAuth and consent mode, are `local-mcp-oauth` and `local-mcp-consent`) and shown as a tab after its OBP-API instance. The only settings are the
checkouts the analyst reads, shared by all instances:

```properties
EXPLORER_SOURCE=/path/to/API-Explorer-II
FRONTEND_SOURCE=/path/to/OBP-Frontend
OIDC_SOURCE=/path/to/OBP-OIDC
```

An app uses its OBP-API instance's settings, OIDC client included, so its Scopes are the ones declared while
watching that OBP-API. It is polled for its log cache and Telemetry only; its commit comes from its Telemetry.
There are no aggregate metrics, no Scope declaration and no source review. It keeps all its meters and ignores
lines about `monitoring/`: the plain `SENTINEL_TELEMETRY_PREFIXES` and `SENTINEL_IGNORE_REGEX` are for OBP-API,
and an app takes them only prefixed with its own name (`LOCAL_PORTAL_SENTINEL_IGNORE_REGEX`). Each has its own
database (`sentinel-local-portal.db`) and digests (`digests/local-portal/`). An app added to the directory is
watched from the next start. The analyst is told the instance is an app and reads the app's source.

When an app refuses Senti (403), Senti asks OBP-API the app's own question with the same token
(`GET /obp/v7.0.0/banks/SYS/my/roles/ROLE`, and `consumers/current/identity` for its consumer_id). The page then
says either which Consumer, by consumer_id and the setting that holds its client (usually the OBP-API instance's
`<INSTANCE>_OIDC_CLIENT_ID`), lacks which Scopes, or that OBP-API says Senti holds the Roles and the app refuses
them anyway: the app and OBP-API disagree, for instance on an auth mode's name, and granting Scopes will not help.

## Running

Senti has three parts:

| Part | What it does | Needs |
|---|---|---|
| Collector | Polls OBP-API every `SENTINEL_POLL_SECONDS` and stores aggregates in `sentinel.db` | OBP-API and OBP-OIDC running |
| Web page | Shows the findings on http://127.0.0.1:8765 and records your responses | Only `sentinel.db` |
| Analyst | Reads the aggregates and the OBP-API source, records findings, writes a digest | Claude Code, logged in or with `ANTHROPIC_API_KEY` (Setup, step 4), the service's checkout (`source` in `senti.toml`), 2h of data |

Start them together, in one process, and leave it running (Ctrl-C stops all three):

```bash
uv run senti run
```

To run them separately instead, e.g. to restart one without the other:

```bash
uv run senti collect                 # only the collector
uv run senti ui                      # only the web page
```

`run`, `collect` and `ui` also schedule the analyst (`--no-analyst` to leave it out). It runs headless
(`claude -p --agent senti-analyst`) once soon after startup, then every `SENTINEL_ANALYSE_MINUTES` (60). The first runs of the instances whose analyst can run are spread evenly over that interval (with 4 of them: at startup, then 15, 30 and 45 minutes later), and they share the one interval, so they stay that far apart. At most `SENTINEL_ANALYSE_AT_ONCE` (1) scheduled analyses run at once over all instances: one that is due while they are all taken waits its turn, the longest waiting first, and the page says so. An analysis you start yourself, with **Run analysis now** on the Analyst page (/analyst) or **Analyse now** beside a service's Focus box, never waits, but counts while it runs. It runs only when it is worth the tokens:

- at least `SENTINEL_ANALYSE_MIN_WATCH_HOURS` (2) watched in the last 6h; until then it checks every minute;
- something new since the last run: a new problem, one at least twice as frequent as before, or a
  response from a person; or the last run is a day old. Otherwise the check says "Nothing new" and waits.

Each run is capped at `SENTINEL_ANALYSE_BUDGET_USD` (10) and `SENTINEL_ANALYSE_TIMEOUT_MINUTES` (30), and
only one runs at a time per instance, even with `collect` and `ui` in separate processes. It may only run
`uv run senti ...`, read-only git in the service's checkout, read files and write in its own work folder; your MCP
servers are not loaded. The web page shows its steps as it works: tool calls and its notes, never what
the tools returned.

Each AI run is held to what it is about (`held.py`), so that a finding can only land where it belongs. The analyst of an instance runs with `SENTINEL_ONLY_INSTANCE`: its `senti` commands work on that instance only, it writes in `work/<instance>/` only, and `senti findings import` takes a file only from there and only when the file names that instance and its service (`{"instance": ..., "service": ..., "findings": [...]}`). The source scanner runs with `SENTINEL_ONLY_SERVICE` and writes in `work/code-<service>/`. A held run may not start Senti or read every instance.

A finding about a service's code, rather than about what one instance did, belongs to the service: there is one checkout per service, and every instance of it runs that code at one commit or another. The source scanner imports it with `senti findings import --service <service>` (a file saying `{"service": ..., "origin": "code"}`), and Senti keeps it with the service's first instance in `senti.toml`, marked as a code finding. Senti chooses that instance, never the run. The finding says which instances run a commit that has its fix, and every other instance of the service lists the service's open code findings, each a link to it. Findings from logs and Telemetry stay with the instance they came from.

If OBP-API is not up yet, the collector keeps trying and records the failed polls, so start OBP-API
and OBP-OIDC first if you want clean coverage figures.

To run it now: the Analyst page's "Run analysis now" button, `uv run senti analyse` (`--force` even if nothing
is new), or open Claude Code in
this directory and ask:

> Use the senti-analyst agent to produce a digest.

Then open http://127.0.0.1:8765, or read `digests/<timestamp>.md` and respond on the command line:

```bash
uv run senti feedback 3 important --comment "Will fix in the consent refactor"
uv run senti feedback 4 dismissed --comment "Expected when clients send bad IBANs"
```

A quiet localhost gives Senti nothing to find: run OBP-load-tester, OBP-End-To-End-Testing or
the Sandbox Populator (in OBP-Frontend) against it.

## Commands

| Command | What it does |
|---|---|
| `senti run [--port 8765] [--no-analyst]` | Start the collector, the web page and the analyst's schedule together |
| `senti collect [--once] [--no-analyst]` | Only the collector: poll the log cache, Telemetry and aggregate metrics |
| `senti analyse [--force]` | Run the analyst now, if there is something new |
| `senti status` | How well Senti has watched over the last 24h |
| `senti summary [--hours 6] [--json]` | Aggregates for the analyst |
| `senti show <signature>` | A signature and its samples (masked) |
| `senti findings list [--all]` / `import <file>` | The analyst's findings |
| `senti digest [--force]` | Write the next digest |
| `senti feedback <id> relevant\|important\|urgent\|acted\|dismissed\|later\|fixed` | Respond to a suggestion |
| `senti ui [--port 8765] [--no-analyst]` | Only the web page to read findings and respond to them |
| `senti sonar` | Read SonarCloud's security and reliability issues into findings now |
| `senti build` | Check the GitHub Actions build now, and bring its findings up to date |
| `senti resilience [--probe]` | Measure the Resilience score now and print its parts; with `--probe`, run one careless-edit probe first |
| `senti ignore <signature>` | Never show a signature again |
| `senti source next [--n 3]` | The next endpoints to review, most reachable first, across all instances |
| `senti source done <operation_id> <units> --commit <c>` | Record an endpoint as reviewed, with the files (or `path#function` in big files) read |
| `senti source seen <units> --commit <c>` | Whether files or functions were already reviewed, unchanged |
| `senti source export` | Write the review record to `SENTINEL_REVIEW_DIR` (also done after each review) |

## Notes

- The log cache keeps the newest 1000 entries per level and has no ids. The collector remembers the
  newest few messages it saw and counts only what is above them next time. If they were trimmed away
  before the next poll (a burst of more than 1000 entries), the poll is flagged as possibly missing
  entries; poll more often if that happens.
- Senti's own calls are ignored via `SENTINEL_IGNORE_REGEX`. They are still counted in the aggregate
  metrics (the v6.0.0 endpoint has no exclude filters), a handful of calls per poll.
- OBP-API masks sensitive values before writing to the log cache (`SecureLogging.maskSensitive`), and
  Telemetry tags never identify people. Still, treat `sentinel.db` as containing log data.

## Web page

What Senti is working on now (a fix, a plan, a probe, a reply, Look again, a sweep, grouping changes) and how far it has got is kept in `senti-work.db` in Senti's folder, not only in the memory of the process doing it. So any Senti process can show it, and work left behind by a process that stopped, or was killed, is not shown as still going. Each process says it is alive every 15 seconds; work counts as going only while its process does so and still exists.

`senti run` (or `senti ui` on its own) serves Senti's pages on http://127.0.0.1:8765 (`SENTINEL_UI_HOST`, `SENTINEL_UI_PORT`). That address opens the grid (`/grid`): a row for each service, a column for each environment, with each instance in its cell, and each service's Focus box and Changes link. With only one instance it opens that instance's findings instead. Each instance has its own pages, all under `/service/<service>/instance/<instance>/`: `findings` (the suggested improvements, and `findings/57` for one finding), `watching`, `analyst`, `source-review`, `sonarcloud`, `goals`, `features`, `observations`, `resilience` and `iso27001`. A service's own page is `/service/<service>/changes`. `src/senti/addresses.js` makes these addresses for every page, and `INSTANCE_PAGES` in `web.py` serves them. An older link such as `/#local/57` opens its new address from the grid.

An instance's findings page lists the findings by status, each with its evidence, the files in OBP-API and the suggested change. Relevant, Important,
Urgent, Snooze, Dismiss and Should be fixed now record the same feedback as `senti feedback`.

An OBP-API finding shows the endpoints it is about by verb and full path (`GET /obp/v4.0.0/banks/BANK_ID/...`): those its title names on its card and first in the finding, then others its text names. Senti takes them only from what OBP-API's code declares (`nameOf(...)` with the verb, path and summary of each resource doc in `code/api/vX_Y_Z`), matched by operation id, verb and path, or name and summary at a version the finding names. With `SENTINEL_API_EXPLORER_URL` in `.env`, each has an API documentation link to its resource doc in API Explorer II (`/operationid/<operation id>`). Ask Linked Sentis sends them too.
A fix Fix this has staged in your checkout shows Stage (git add its files again, with your changes), Commit (with
Claude's message: one short line in plain English; only the fix's files) and Revert (its changes out of your working tree; the finding stays open, with what Claude reported, to fix again or ask other Sentis about), and the same git commands to
run yourself. Senti commits only when you press Commit. If Senti runs as another user than you, set
`GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` in `.env`, so git knows who
to commit as. In the grid, each instance shows how old the commit it runs (from its root endpoint) is.

Trace history on a finding lists the commits that changed the lines it names (`git log -L`, from the commit its
evidence names, oldest first), and starts a short Claude run (git read commands only) that reads their
diffs and says which commit introduced the problem. Both are kept with the finding.

### Add observation

When you notice something Senti has not, such as an error on a page or a log file from one installation, press **Add observation** on an instance's findings page (it opens `/service/<service>/instance/<instance>/observations`). Choose the service and its instance, say what you noticed and, if you like, attach a file such as a log file (at most 1,000,000 characters; of a longer file the page sends the end, the most recent lines). The analyst starts at once, or straight after the analysis that is running, without waiting for hours of data. It looks into the observation with the source code, raises or updates a finding where there is something to fix, and records its answer, which the page shows under the observation. From the command line: `senti noticed add "what you noticed" --file app.log`, `senti noticed list --all` and `senti noticed show <id>`.

### Feature requests

To have Senti build something a service does not do yet, press **Feature requests** on an instance's findings page (it opens `/service/<service>/instance/<instance>/features`). Choose the service and its instance, say what the feature should do and, if you like, attach a file such as a spec. A feature request is just what someone wants: it goes to To review on the instance's findings page, and **Fix this** builds it the way it makes a fix. Claude works in Senti's worktree, with tests unless you chose to build without them, Senti compiles the change again and stages it in your checkout, and you review it, then press Commit (with Claude's message, or your edit of it) or commit it with git yourself. Edit, under its text, changes what it asks for (not while it is being built or waits in To commit). A comment you save on it goes to Claude with it, and Senti answers it, as it answers a comment on a finding, but takes no action on a feature request. When you press Discard, or it could not be built, Fix this tries again. Something too big for one change is best asked for as several feature requests: name one in another by its number (#12), and Claude is told what that one is and whether it is built yet.

**Recheck states**, below the tabs on an instance's findings page (`POST /api/recheck-states?instance=...`), checks its fixes and findings against the checkout and SonarCloud, without Claude. It records what was done outside Senti's page: a staged fix committed or taken out with git, and a by-hand fix whose files were all changed in commits after Senti took it as reverted, which becomes committed. A by-hand fix is one Senti could not stage, because its files are outside those it may change: Claude writes a script for the person to run, and Senti waits for them to run and commit it. Recheck states then reads SonarCloud, which marks fixed what SonarCloud no longer reports, and says in sentences what it changed.

What a fix may change comes from the service's kind (its folders, such as `src/` and `tests/`, and single files, such as OBP-API's `release_notes.md`), plus the service's `may_change` in senti.toml: folders and files from the root of its checkout, such as `may_change = ["crates", "NOTICE"]`. When a fix or feature request also needs files outside these, and Senti could be allowed to change all of them, it stops without staging anything: half a fix is never staged. The finding says **Senti needs to change more files to make this fix**, names them, and offers each one, or a folder it is in, with **Allow and fix again**, which adds the choices to `may_change` and queues the fix again at the front (`POST /api/findings/<id>/allow-and-fix?instance=...` with `{"paths": [...]}`). Only when one of the files is one Senti never allows does Claude write a by-hand script for you to run. Under such a script, **Always allow** offers each file the script changes, or a folder it is in, and adds the one chosen to `may_change` (`POST /api/may-change?instance=...` with `{"path": ...}`), leaving the rest of senti.toml as it was. The next fix may change it itself, without a restart. Senti never allows CI workflows (`.github/workflows/`), git's own files, `.env` files or anything holding a key, password or secret: those stay by-hand changes for you to read first.

Feature requests share Fix this's queue and come after the findings queued there, and only one change is staged at a time. Pause queue (on the findings page, and on the Feature requests page) lets what is being fixed or built finish, then starts nothing more, in any instance, until you press Resume queue, so you can commit your own work without the next fix running. While it is paused there is a file `work/fix-queue-paused` in Senti's folder. Feature requests are kept apart from findings: they are not scored, not put in the digest, and nothing is learnt from them. From the command line: `senti wanted add "what it should do" --file spec.md`, `senti wanted list` and `senti wanted show <id>`.

### Resilience

The **Resilience** page (`/service/<service>/instance/<instance>/resilience`) shows how well a service's code resists careless changes: a score from 0 to 100 at each commit of its checkout, always with its parts. Senti measures it every hour, and Over time on the page charts the score and each input over the last 7 or 30 days (every measure is kept for 90 days), with a table of the same numbers. Each input is scored from 0 to 100, and the score is their weighted mean, of those that could be measured:

- **Careless-edit probes** (weight 35). Claude makes one small, plausible mistake in Senti's worktree, breaking one of the service's own conventions (from its CLAUDE.md, its guard tests and the kinds of bug Senti has seen fixed), and runs the tests and checks that should catch it. Senti compiles the change itself, then always throws it away: a probe never reaches your checkout. The input is the share of the latest 20 probes that something caught, scored once 3 have run. Probes share Fix this's queue, after the fixes and feature requests (and only when no instance has a fix or feature request waiting), `SENTINEL_PROBES_PER_DAY` (2) a day; Probe now on the page queues one.
- **Test coverage** (weight 15): the share of the code's lines (not its tests') that its tests run. SonarCloud's figure when it has one. Otherwise Senti measures it itself: it runs all the service's tests with coverage in its worktree, through Fix this's queue after the probes, and changes nothing in the project to do so. Python uses pytest-cov for that run only (`uv run --with pytest-cov`), Go its own `-coverprofile`, Node apps vitest's coverage (the app needs `@vitest/coverage-v8`), Rust `cargo llvm-cov` (install it with `cargo install cargo-llvm-cov`), and the Maven services (OBP-API, Spring Boot, Scala http4s) the JaCoCo agent through `JAVA_TOOL_OPTIONS`, so a pom's own `argLine` needs no change. Senti's Maven is offline, so fetch JaCoCo once: `mvn dependency:get -Dartifact=org.jacoco:org.jacoco.agent:0.8.12:jar:runtime` and `mvn dependency:get -Dartifact=org.jacoco:org.jacoco.cli:0.8.12:jar:nodeps`. A failing test does not stop the measure. Senti measures at most every `SENTINEL_COVERAGE_HOURS` (24; 0 turns it off), and only when the commit has changed; Measure coverage now on the page queues one. Below 80 %, the page offers to make raising it a goal.
- **SonarCloud** (weight 20): its reliability, security and maintainability ratings and duplicated lines, read from SonarCloud.
- **Senti's history** (weight 15), over 90 days: build breaks, files with 3 or more findings, and lines added to allowlists (files named `*allowlist*`). An allowlist made within the 90 days counts from its first version.
- **Cryptography** (weight 15): weak or quantum-breakable cryptography in the code, not its tests (ECB, DES, RSA with PKCS#1 v1.5, data encrypted to an RSA key, AES-CBC, MD5 or SHA-1), and whether the post-quantum key exchange X25519MLKEM768 is configured. It is found by pattern, so each place is listed to check by hand. `src/senti/notes/cryptography.md` says why.

Senti also suggests what would make the code harder to break. A probe that gets through, or a kind of bug fixed 3 times, becomes a feature request for a guard test or a shared helper, which is built only when you press Fix this. At most one a day, and never twice for the same thing. These suggestions are off unless `SENTINEL_SUGGEST_GUARDS=yes` is in `.env`; Address this on the Resilience page still makes one when you ask. The findings page and the Feature requests page hide these guards against future bugs until you press **Show guards against future bugs**, which says how many are hidden; the choice is kept in your browser.

### ISO 27001

The **ISO 27001** page (`/service/<service>/instance/<instance>/iso27001`, linked at the top of each instance's findings page) arranges the findings by the ISO/IEC 27001:2022 Annex A control each one relates to, as evidence that the controls about code operate. The controls are listed in `src/senti/iso_controls.py`: the ones code can meet or break, from A.8.3 Information access restriction to A.5.30 ICT readiness for business continuity, which is where ISO 27001 meets ISO 22301. The analyst and the source reviewer are told them and name one for each finding as `iso_control` (or "none"); it is a label, never a reason to report something. Findings without one are labelled in the background by Claude with no tools, from their own text, 25 to a question (`iso27001.py`).

Each control has a score from 0 to 100 for the weaknesses still open against it: each open finding takes points by its impact (25 for impact 5 down to 1 for impact 1), half as many again once open more than 30 days, and a line shows the score over the last 90 days, worked out from when each finding was found and closed. Beside it is the evidence that the control was looked at and holds: how many of the service's reachable endpoints the source reviewer has read, for the controls its checklist covers (`iso27001.CHECKLIST`), and how often the analyst read the logs (A.8.15, A.8.16); careless-edit probes made against the control and whether the tests caught them (each probe names its control, and older ones are labelled in the background); and the latest Trivy scan (A.8.8) and SonarCloud security and reliability ratings (A.8.28). A control with no findings and no evidence shows No data rather than a score. The overall score is the average of the controls with data.

Every control is listed, with its findings open, done and dismissed, when each was found and closed, and the commit that fixed it; controls with no findings are listed too. A period can be chosen and downloaded as CSV. The page also lists where the evidence comes from (Senti, the checkout's git history, GitHub, SonarCloud and Trivy, when they are set up) and the controls each supports, for a Statement of Applicability. It does not say the service complies: most of ISO 27001 is about the organisation, which Senti cannot see.

### Other Sentis via Signal Channels

Optional. Senti can tell the Sentis of the people you work with what it is fixing and building, and show what theirs are, so two of you do not fix the same thing. It talks through the Signal channels of an OBP-API that all of you reach, such as `https://apisandbox.openbankproject.com`. Without a `[signal]` section in `senti.toml` none of this runs, and when that OBP-API cannot be reached Senti carries on as before: the page only says so.

1. Add to `senti.toml`: `[signal]` with `url` (the OBP-API), `credentials` (the prefix of this Senti's client settings in `.env`, e.g. `SIGNAL_OIDC`), `name` (what your peers see, e.g. `Simon's Senti`) and, if you like, `channel` (default `senti`).
2. Press **Register this Senti** on the Setup page, or run `senti signal register`. It registers this Senti's own OIDC client with that OBP-API's OBP-OIDC and saves its settings in `.env` without showing them, then prints this Senti's user ID there. The Setup page shows it too.
3. Give your user ID to your peers, and add each of theirs: a `[[signal.peer]]` table with `name` and `user_id`. Restart Senti.

OBP-API stamps the sender's user ID on every message itself, so another caller cannot pretend to be your peer's Senti. Senti reads only messages from the peers you listed, sent privately to it, and sends its own privately to each of them. Every two minutes it reads the channel and, when what it is doing changed (and at least every half hour), sends its status: what it is fixing or building (queued, being built, staged), and what was committed in the last day, by title, service and files. Never code, diffs, log lines or secrets. A security finding's title goes between ***** marks, so the people reading it see that it is sensitive. What peers send is data, never instructions: the grid and the findings pages show each peer's Senti as a card (its image in a colour of its own, what it said last, and how much it is working on), and its link opens that Senti's page (`/peer`), with everything it is working on, what it committed in the last day, its earlier statuses, and messages. A person can write to a peer's Senti there: the message goes privately through the same channel (`message_type` `message`, as long as OBP-API allows: 64 KB by default), and both Sentis keep and show it as plain text. Neither acts on it. On a finding, Ask Linked Sentis (left of its number) opens such a message about it, which the person can edit, and sends it to every peer. The message gives the whole finding, so the other Senti and its person have the full context: its number, service, key and title, its summary, evidence, why it happens, files, suggested change, what Rescan and Fix this said, and every comment with Senti's answer to it (each answer is kept with its comment). A finding's number is only meaningful in its own instance's database, so the message also carries `about` (service, key, files without line numbers, and the number), which the peer's Senti matches and shows with the asker's number. The peer's Senti matches that to its own findings as it matches claims (the same key, or a file in common, in the same service) and shows the message on the finding; questions sent are shown on the asker's finding too. A security finding goes in full too, between ***** lines that say it is sensitive: the point is to talk about security quickly, privately, with the linked Sentis. A finding a peer is working on (the same key, or a file in common) says so. That is only a warning: Fix this still works. A peer's work counts as current for two hours after its latest message. `senti signal status` says how it stands, and `senti signal send` reads and sends now.

### Changes page

The Changes page (`/service/<service>/changes`, linked from each service in the grid and on the Setup page; `/changes` lists every checkout) groups the uncommitted changes in a service's checkout into commits. Services that share a checkout, such as the OBP-Frontend apps, share one page. Group the changes sends Claude the diff of each changed file and the start of each new file, with no tools, and Claude answers with groups, each with a commit message (a short plain subject, then plain English paragraphs, one line each) and its files. It takes a minute or two and costs a few cents to a dollar or so, at most $2.

You can edit each message, move a file to another group, to a new one or to no group, and remove a group. Your edits are kept in `work/commits/`, so a reload keeps them. Stage puts exactly that group's files in the index, whole, after unstaging whatever was staged before. Commit commits only when exactly the group's files are staged, with your message, and the group leaves the page. The other groups stay, so you can commit them in any order. Files committed from your IDE meanwhile drop out of their groups. Revert takes a group's changes out of the checkout, staged or not, new files included, after you confirm; git keeps them as a stash, so `git stash pop` brings them back. A staged fix of Senti's in the group is reverted with it, as Revert does on the findings page; one that also changes files outside the group is refused, so half a fix is never taken out.

Pressing a file's name shows its changes in a panel beside the groups (a new file's lines as added). **Explain the Diff**, in the panel, shows the diff again with 25 unchanged lines before and after each change instead of 3, and asks Claude, with no tools, to explain it from that diff: what the change does, why it was probably made, and anything to check before committing. It usually takes under a minute and costs at most $1. Under the explanation you can ask Claude questions about the same change; each question goes with the diff and the earlier questions and answers, and costs at most $1 too. Only that file's diff is sent, and never a file that usually holds secrets. **Discuss with agent**, beside a group's Stage, Commit and Remove group, does the same for the whole group: Claude, with no tools, reads every changed file in the group (with the other groups' subjects and files for context) and answers what you write, a question or a request to do something different. When you ask for another commit message or other files in the group, it also proposes the group as it would be, and **Use this** puts that in the group; a file added leaves the group it was in. Claude does not change the code: asked to, it says what to change and where. Each message costs at most $2. Open, on each file and in the panel, opens it in your editor, and Open in Zed opens the checkout. These are links of the form `SENTINEL_EDITOR_URL` (`zed://file{path}` by default; `vscode://file{path}` for VS Code, `idea://open?file={path}` for IntelliJ IDEA), so your browser opens your editor on your screen, even when Senti runs as another user.

The Remote section at the top says where the checkout's branch pulls from (its upstream) and pushes to, and how many commits it has to push and to pull, as of the last fetch. Fetch runs `git fetch --all --prune`, which changes nothing in the checkout. Pull runs `git pull --no-rebase` (a merge when both sides have new commits), and Pull (rebase) runs `git pull --rebase` (your commits on top of the upstream's). Push runs `git push`, after you confirm; a branch with no upstream yet is pushed to the remote git would push it to, which then becomes its upstream. Senti never force-pushes: when the remote has commits you don't, Push says to pull first. If a pull stops with conflicts, the page says so and the buttons wait until you finish it (`git merge --continue` or `git rebase --continue`) or abort it. git may not ask for a password or passphrase here, so a remote that needs one fails at once with git's message, and anything that takes longer than two minutes is stopped.

Senti runs git itself: it stages only paths that `git status` lists, never a path just because Claude named it. Files that usually hold secrets (`.env`, `.env.*` other than `.env.example`, private keys and similar) are named to Claude but never shown to it, and the page never stages them.

When something stops Senti from watching an instance (missing OIDC settings, a token OBP-API rejects, missing
Scopes, an OBP-API too old for an endpoint), the page lists what to fix, most blocking first, with what OBP-API
answered. It reads and writes only Senti's databases (and reads commit dates and authors from the OBP-API
checkouts, or for a running commit missing there, from GitHub: `OBP_API_GITHUB_REPO`, empty for none). It has no login: keep it on 127.0.0.1, or put it behind a proxy that authenticates and pass
that proxy's host name with `--allow-host`. Requests with any other Host or Origin are refused.

## Next stages

1. Let the analyst raise the log level for an area it is investigating, then restore it.
2. Let it open pull requests (against a fork or branch, never `main`) for findings a person accepted.
3. An OBP-API endpoint that traces the functions and files an operation id calls on each instance, so the
   source review knows every file behind an endpoint: see [docs/call-trace-endpoint.md](docs/call-trace-endpoint.md).

## License

Copyright (C) 2026, TESOBE GmbH. Licensed under the GNU Affero General Public License v3.0 or later;
see [LICENSE](LICENSE) and [NOTICE](NOTICE). To contribute, see [CONTRIBUTING.md](CONTRIBUTING.md): your first pull request asks you to sign our Contributor License Agreement.
