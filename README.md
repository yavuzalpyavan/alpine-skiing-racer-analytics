# Alpine Skiing Live Timing & Simulation System

A professional-grade, high-precision live timing and broadcast graphics system designed for Alpine Skiing (Slalom / Giant Slalom) disciplines. The project consists of a Python-based server implementing high-resolution physics and synchronization manager, paired with an elegant, responsive HTML5 client that serves both as a controller interface and a full-screen TV broadcast graphics display.

---

## 🚀 Features

### 1. Timing
* **Centisecond Accuracy:** Times are truncated (not rounded) to 1/100 s and measured on the controller device with a monotonic clock.
* **Reliable Signals:** Start, gate and finish signals are stored on the controller and resent until the server acknowledges them; duplicates are ignored.
* **Persistent State:** The race is saved to disk after every change and restored when the server restarts. A reset is backed up first and can be undone.
* **Two Runs:** Run 1, run 2 (reverse start order), combined ranking with tied ranks, and rank change against run 1.
* **DNF / DSQ / DNS:** Penalties and cancelled runs, both reversible where it matters.

### 2. Course Profiles
* Named profiles with a turn count and 2 to 5 sectors, stored on the server.
* Each run has its own course, so a combined event can use different profiles. A course is locked once its run has started.
* Turn-by-turn reference times are kept separately for each profile.

### 3. Controller UI
* Phone-friendly control panel for start, turns, gates, finish and penalties.
* Turn-by-turn comparison against a reference run on a color-coded track bar.
* Optional racer notes that appear on the TV pre-start card.

### 4. TV Mode
* 1920x1080 stage that scales to any screen size.
* Pre-start card, running clock, split and finish differences, sector table and live standings.
* Vertical track bar with sectors, turn colors, sector deltas and critical gain/loss streaks.
* Graphics opened from the controller or keyboard: race title (`T`), weather and course (`H`), podium (`P`), results (`S`).

### 5. Reports
* PDF report with run 1, overall and sector tables.
* CSV export with every intermediate time.

---

## 🛠️ Architecture & Technology Stack

* **Backend:** Python 3.x, `asyncio`, `websockets` (running on port `8765`).
* **Frontend:** HTML5, CSS3, JavaScript.
* **PDF Exporter:** `jsPDF` & `jspdf-autotable` integration.

---

## 📦 Installation & Running

### Prerequisites
Make sure you have Python 3.x installed. Install the `websockets` package:
```bash
pip install websockets
```

1. Start the Server
Run the python script to boot up the telemetry manager:
```bash
python alpdisiplinibeta.py
```
2. Open the Client
Simply double-click or open alpdisiplinibeta.html in any web browser (Chrome, Safari, Firefox).

Before the first use, replace `YOUR_IP` in `WS_URL` (in `alpdisiplinibeta.html`) with the IP address of the computer running the server.

To toggle TV mode, click the "TV MODU" button in the top right corner.
To exit TV mode, click the "TV MODUNDAN ÇIK" button or press `Esc`.
