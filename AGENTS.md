# Gaia Live Sky: instructions for coding agents

## When asked to set up or run this project

Complete the local installation, launch the server, verify that it responds,
and give the user the browser URL. A request to set up and run the app authorizes
these steps; do not stop at a proposed plan or a list of commands. Follow any
catalogue or port preference in the user's prompt.

The default is **public Gaia DR4**, **G ≤ 13**, **3,072 HEALPix partitions**,
with **final Gaia DR4** archive statistics. No archive account, password, token
or login is needed. The statistics client handles Kibana's anonymous guest
session automatically. No Node.js, Docker or browser extension is required.

## Install

1. Work inside the repository. If it is not downloaded, clone
   `https://github.com/wyrzykow/gaia-live-sky.git` into an available local folder.
   Preserve existing user files and changes; reuse an existing checkout when
   appropriate.
2. Find Python **3.10 or newer**; prefer 3.12 or 3.13 when available. Check the
   executable's version rather than assuming `python` selects the right one.
   On Windows, try `py -3`. If no suitable Python exists, report that specific
   prerequisite and the installation step needed on the user's operating system.
3. Create or reuse this checkout's `.venv`. Install into that environment, not
   the system Python. Run installation commands from the repository root.

macOS / Linux:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install .
```

Windows PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install .
```

Use the chosen Python executable in the first command if it has a different
name. If `.venv` already exists, verify its Python version and reuse it when
compatible. Explicit executable paths avoid shell-activation and PowerShell
execution-policy issues. Installing with `pip install .` must be repeated after
updating the source, because a normal installation is not editable.

## Launch and keep the server running

Run the virtual environment's Python in a persistent terminal:

```sh
.venv/bin/python -m gaia_live_sky
```

On Windows:

```powershell
.\.venv\Scripts\python.exe -m gaia_live_sky
```

The default address is **http://127.0.0.1:8876/**. The command opens the browser
and remains running. Keep the terminal session alive after reporting success.
If the agent environment cannot open a browser, add `--no-open` and provide a
clickable URL. If a persistent terminal is unavailable, use an operating-system
appropriate detached process, save its PID and logs under `.runtime/`, and
confirm that it still responds after the launch command returns. Do not leave
the server attached to a short-lived tool process that will be terminated when
the agent finishes.

Check for an existing server first. Reuse this app's healthy instance when it
already serves the requested configuration. Do not kill an unrelated listener
or interrupt another map build. If port 8876 is occupied, choose a free port and
pass `--port PORT`. Only one server can write to the default cache directory,
`~/.cache/gaia-live-sky/`; a separate instance also needs a separate directory,
for example `--data-dir .runtime/data-8877`. Report the actual URL and any custom
cache location. Keep the binding on loopback.

## Verify and start the map

1. Request `/` and `/api/state` at the chosen address. Confirm HTTP 200, a usable
   page, and JSON containing `phase`, `config`, `sources` and `monitor`. The
   default `config.profile` is `public`; the default monitor selection is
   `gaiadr4`.
2. Open the page and choose **Build**. When browser control is
   unavailable, the equivalent API request is `POST /api/start` with
   `Content-Type: application/json`, an `Origin` equal to the server's base URL
   (including port, without a trailing slash), and this JSON body:

   ```json
   {"profile": "public", "magnitude": 13, "order": 4}
   ```

   Do not start another scan if one is already running. Starting the server
   alone does not start the map's catalogue queries.
3. Check `/api/state` again. `connecting`, `running`, `complete` or `waiting`
   are valid outcomes after starting. If DR4 is not public or ESA is unavailable,
   **Waiting for the archive** is expected. The scanner retries automatically
   on a one-second target cadence for ordinary connection failures. HTTP 429 uses
   Retry-After or 30 seconds. Requests run sequentially;
   slow responses can extend the interval. Leave it running; do not invent
   data or switch catalogues automatically. A listening web server or a waiting
   state verifies local setup, not a successful DR4 catalogue read.
4. Confirm the server still responds before ending the task. Report the URL,
   selected catalogue, whether real rows arrived or the archive is still being
   awaited, and how to stop the server. For a terminal launch, stop with Ctrl+C;
   for a detached launch, provide the saved PID and the appropriate stop command.

Tell the user that **Full screen**, beside the source counter, hides browser
tabs and title while keeping the catalogue, magnitude, partition level, build
controls, map, source count and both charts visible.
Esc exits. The estimate beside the percentage appears after enough measured
progress and resets after pauses, waiting or a new build.

## If the user requests a live DR3 test

- `--catalogue dr3` selects `gaiadr3.gaia_source` at the public ESA archive.
- `--catalogue dr3-aip` selects the public AIP mirror, useful during ESA outages.
- Select the catalogue, magnitude and partition level, then click **Build**.
  Changing settings never starts or switches a build automatically. During an
  existing scan, Build finishes its current request before applying the selected
  settings. Keep DR4 selected unless the user requests a test.
- Select **This map build** in the Monitor menu to see this server's query and
  returned-row rates. **Archive-wide · Gaia DR3** uses ESA's statistics feed.
  AIP queries do not appear in ESA's archive-wide statistics.
- Catalogue and monitor selections are independent. For release opening, restore
  **Gaia DR4 · ESA archive** and **Archive-wide · final Gaia DR4**.

The **HPs per query** menu offers 1 (default) or 2 neighbouring partitions per
query, applied only on Build. This is batching within one job. Restart map clears
the selected live cache and starts from scratch; Pause / Build resumes saved work.

Catalogue queries run sequentially. Never add parallel workers to speed up a
setup check. A single validated tile is enough to establish live catalogue
access. Missing or delayed archive statistics do not invalidate a successful
catalogue read and must not be reported as zero traffic.

## Optional account sign-in

Keep anonymous access as the default. If the user requests account access on
macOS, use `--username USER --keychain-service SERVICE` with their existing
Keychain entry. Never put a password in command-line arguments, logs, source,
notebooks or commits. The toolbar reports the configured account and whether
it is signed in. Account sessions apply only to the public ESA TAP endpoint;
AIP and the ESDC statistics feed keep their own independent access methods.
Verify a small authenticated query before claiming catalogue access. Back off
on HTTP 429 using Retry-After (30 seconds when absent).

## Working on the code

- `src/gaia_live_sky/server.py`: local HTTP server, scanner and cache lifecycle.
- `catalogue.py` and `tap_jobs.py` in that directory: public TAP profiles,
  metadata checks, validated results and resumable asynchronous jobs.
- `monitor.py` and `archive_stats.py`: independent archive statistics.
- `static/`: packaged browser assets; no frontend build step.
- `tests/`: local fixtures and regression checks.

For code changes, run the virtual environment's Python with
`-m unittest discover -s tests -v`. Optional Node.js checks run automatically
when Node.js is installed. For documentation-only changes, check commands,
relative links and `git diff --check`; no live catalogue scan is required.

Preserve the defaults, sequential submissions, exact integer source IDs,
overflow validation, saved job URLs and cache provenance. Keep the map credit:
**Credit: ESA/Gaia/DPAC/Lukasz Wyrzykowski (Warsaw).** Never describe the README's
stored RC3 example as final public DR4 data. Keep runtime data, logs, credentials
and downloaded catalogues out of commits. Do not publish changes unless the
user has requested publication.
