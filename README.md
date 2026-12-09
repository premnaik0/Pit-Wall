# Pit Wall

Pit Wall is a browser-based Formula 1 session analysis dashboard. It combines a single-page HTML interface with a small Flask server to explore race weekends, compare drivers, and inspect session data.

## Features

- Race results, lap times, sectors, speed traps, pit stops, tyre stints, and overtakes
- Driver and teammate comparisons, qualifying results, and championship standings
- Session conditions, weather, and race-control messages
- Lap replay and driver telemetry comparisons
- Race-pace and tyre-wear analysis
- Cached session data, with tools to inspect and pre-warm the cache
- Optional team-radio transcription when its additional dependencies are installed

The dashboard uses OpenF1 data for many views and can use FastF1 through the local server for additional session and telemetry analysis. Some calendar and standings data is provided through Jolpica. Data availability depends on the selected season and session.

## Run locally

Requirements: Python 3.9+ and an internet connection to retrieve session data.

```bash
python -m venv .venv
```

Activate the virtual environment:

```bash
# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# macOS or Linux
source .venv/bin/activate
```

Install dependencies and start the server:

```bash
python -m pip install -r requirements.txt
python fastf1_server.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000) in your browser. The server creates a local `f1cache` directory to cache data.

## Optional team-radio transcription

Install the optional transcription dependencies:

```bash
python -m pip install "av>=11,<19" faster-whisper
```

Transcription downloads and processes audio and may require additional disk space and processing time.

## Deployment

The repository includes a Render service definition in [`render.yaml`](render.yaml) and an AWS EC2 deployment guide in [`EC2_DEPLOY.md`](EC2_DEPLOY.md).

## Technology

- Python, Flask, and Gunicorn
- FastF1, NumPy, and pandas
- HTML, CSS, and JavaScript
