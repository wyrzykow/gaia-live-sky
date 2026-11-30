# Gaia Live Sky

Build a map of the Milky Way from small public Gaia catalogue queries and watch
Gaia archive activity in your browser. Designed for the Gaia DR4 opening, with
public Gaia DR3 available for testing. Runs on your computer; no account or
browser extensions are needed.

![Completed Galactic sky map from 3,072 HEALPix tiles with G ≤ 13](docs/completed-map-g13-3072.png)

Completed example: **3,072 HEALPix tiles**, **G ≤ 13**, **7,296,148 sources**.
This demonstration uses the stored Gaia DR4 release-candidate catalogue (RC3);
the public app reads the live archive. Brightness shows source count and hue
shows mean BP−RP colour.

![Gaia Live Sky](docs/screenshot.png)

Browser interface with the map and both archive activity panels.

## Install

Requires **Python 3.10 or newer**, Git, and a current browser. Python 3.12 or 3.13
is a good choice. On macOS or Linux:

```sh
git clone https://github.com/wyrzykow/gaia-live-sky.git
cd gaia-live-sky
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install .
gaia-live-sky
```

On Windows, use PowerShell:

```powershell
git clone https://github.com/wyrzykow/gaia-live-sky.git
cd gaia-live-sky
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\gaia-live-sky.exe
```

Alternatively, download and extract the repository ZIP, open a terminal in its
folder, and run the commands starting with creation of the virtual environment.

## Run

The command opens **http://127.0.0.1:8876/**. Keep the terminal open and choose
**Start building**. Stop the server with **Ctrl+C**. You can also launch it with
`python -m gaia_live_sky`.

For a test using the public DR3 catalogue:

```sh
gaia-live-sky --catalogue dr3
```

DR4 mode uses `gaiadr4.gaia_source` at the public ESA archive. It checks the
service, catalogue columns, and a small query before scanning. If that table is
not yet public or the service is unavailable, the map shows
**Waiting for the archive** and retries automatically after 5, 10, 20, then at
most every 30 seconds. It starts building when the archive responds. **Pause**
stops retries and lets you select another catalogue, including DR3 for testing.
The app does not silently switch releases.

Useful options:

```sh
gaia-live-sky --port 8877 --no-open
gaia-live-sky --data-dir ./data
```

The default cache directory is `~/.cache/gaia-live-sky/`. Only one server can write
to a given cache directory. Use a different port and directory for a second
instance. The server accepts connections only from your own computer.

## Display and controls

- **Catalogue:** public Gaia DR4 at ESA, or public Gaia DR3 at the AIP mirror.
- **G magnitude limit:** inclusive; defaults to **G ≤ 13**.
- **Sky partitions:** 768, 3,072 (default), or 12,288 initial HEALPix partitions.
- **Pause / Resume:** pause submissions and resume using saved jobs and validated data.
- **Restart map:** rebuild the display, reuse saved partitions, then query missing
  ones. It keeps the downloads.
- **Save map:** export a PNG, including the credit.
- **Full screen:** show the map, source count and two charts. Press Esc to exit.

Scroll down to hide the title and settings. The map uses Galactic coordinates
in a Mollweide projection. Brightness represents source count and hue represents
mean BP−RP colour, with an asinh brightness stretch. The counter records acquired
sources; sources lacking usable coordinates do not contribute to map pixels.

## Activity charts

Both charts poll every **0.5 seconds** and show **queries/second** and **returned
rows/second**. A faint line shows each half-second rate; a stronger line shows a
five-second moving average. Time is fixed **CET (UTC+1)**. The display leaves
30 seconds to the right of the current-time marker.

**Show countdown** displays a large red seconds counter in both panels until
**2 December 2026, 12:00 CET**. It updates every second and uses the current time,
including when inspecting older logs. The switch is on initially and remembers
your choice in the browser. Both the numbers and switch disappear at opening.

The Monitor menu selects:

| Selection | Data |
| --- | --- |
| All Gaia releases | Archive-wide Gaia query events |
| Final Gaia DR4 (default) | Events referencing the whole schema token `gaiadr4` |
| Compare: all Gaia + final DR4 | Both series from the same histogram request; DR4 is orange |
| This map build | Only catalogue query responses from this server |

Archive activity comes from the [ESDC statistics service](https://esdcstats.esac.esa.int/index.html)
using its Kibana guest access. One statistics worker serves all browser tabs.
Both the map and statistics default to **Gaia DR4**. If no matching statistics
have arrived, the charts show **Waiting for the archive** and keep checking.
Indexing may be delayed or the service may be unavailable. The app keeps event
timestamps, reports event age, and leaves unreported time blank. **Inspect latest
logs** shows the last recorded interval; click **Return to live time** to return.
Polling every half-second does not guarantee half-second publication by ESDC.

Rows/s sums nonnegative reported row counts; the coverage indicator shows how
many query events include that metric. Missing counts and failed searches do not
become zero activity. **Flush stats cache** refreshes statistics without deleting
map data.

DR4 events contribute to both the all-Gaia total and the DR4 subset when they are
present in the feed. The app cannot show a release-opening jump before ESDC
publishes those events. The statistics adapter uses index `gaia-data-stream*`,
timestamp `@timestamp`, query types `sync`/`async`, schema field
`request_schemas_used.keyword`, and row field `request_rows_returned_number`.
These settings and the Kibana guest-search route may need adjustment if ESDC
changes its service.

## Querying and saved results

Catalogue reads run sequentially as asynchronous TAP jobs. Each ADQL query selects explicit columns and
one NESTED HEALPix range of exact 64-bit source IDs. Overflow results are split
into smaller partitions and are never accepted as complete. Results are mapped
using their catalogue Galactic coordinates, not HEALPix tile centres.

Job URLs are saved before polling. Pause, a network interruption, or a server
restart preserves the submitted job; resuming checks that job before submitting
another. A job waiting longer than ten minutes returns to the archive-waiting
state and is checked again automatically. Pausing can leave the single submitted
job queued or running at the archive. If a submission times out before a job URL is returned, the scan stops
and preserves its `.job.json` record: inspect the archive's job list or ask its
operators to establish whether a job was created before removing that record
and retrying.

Validated VOTables, query text, job URLs, checksums, row counts, and catalogue provenance
are saved locally. Restarting the server preserves those results. Cached reads
do not generate new query-activity events. Do not run many independent scanners
against the archive: each installation submits its own queries.

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

Python dependencies and browser assets are included in the package definition.
The browser uses local HTML, CSS, and Canvas JavaScript, with no CDN or build step.
CI checks Linux, macOS, and Windows. Unit tests use local fixtures rather than
submitting catalogue jobs.

## Credit and licence

**Credit: ESA/Gaia/DPAC/Lukasz Wyrzykowski (Warsaw).**

This credit appears at the lower left of the map and in exported PNGs. Software
is licensed under the [MIT licence](LICENSE). Catalogue data retain their
[Gaia acknowledgement requirements](https://www.cosmos.esa.int/web/gaia-users/credits).
This is an independent visualization tool.
