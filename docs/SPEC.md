# Project Specification: Raspberry Pi Power Outage Monitor

**Project name:** Home Power Reliability Monitor  
**Version:** 1.0 — Initial specification  
**Platform:** Raspberry Pi, Python, TP-Link Tapo P100  
**Interface:** Local web dashboard  
**Primary objective:** Automatically monitor residential electricity outages, maintain historical records, and analyze power supply reliability over time.

---

## 1. Project Overview

Build a lightweight, self-hosted power outage monitoring and analytics system using a Raspberry Pi and a TP-Link Tapo P100 smart plug.

The system should continuously monitor whether the smart plug is reachable over the local Wi-Fi network, detect suspected electricity outages, record their estimated start and end times, and provide a browser-based dashboard for historical analysis.

The primary objective is not to control electrical appliances but to understand the frequency, duration, timing, and patterns of electricity interruptions at home.

The application should operate autonomously, require minimal maintenance, and preserve historical data across Raspberry Pi reboots.

## 2. Existing Hardware Setup

| Component | Configuration |
|---|---|
| Raspberry Pi | Runs continuously, powered by UPS |
| Wi-Fi router | Remains operational during power cuts |
| Smart plug | TP-Link Tapo P100 |
| Smart plug power | Connected directly to non-UPS mains |
| Appliance connected to plug | None required |
| Network | Raspberry Pi and P100 on same local LAN |
| Monitoring interval | Default 10 seconds, configurable |
| User interface | Browser-based dashboard |

The P100's internal relay may remain OFF. The monitoring system should not depend on the relay's ON/OFF state.

### Important hardware behavior

- When mains electricity is available, the P100 is powered and normally reachable over Wi-Fi.
- During a power cut, the P100 loses power and becomes unreachable.
- When electricity returns, the P100 reboots and reconnects to Wi-Fi.
- The Raspberry Pi continues monitoring throughout the outage using its UPS.

**Limitation:** Device unreachability is a proxy for mains failure, not a direct electrical measurement. Network faults, firmware restarts, and Wi-Fi interference must be treated as possible alternative explanations.

## 3. Functional Requirements

### FR-01: Automatic Device Discovery

Use the `python-kasa` library to discover the Tapo P100 on the local network.

Requirements:

- No mandatory hardcoded plug IP address.
- Identify the correct plug using a stable device identifier where supported.
- Support automatic rediscovery if its IP address changes.
- Cache the current connection or address to avoid unnecessary repeated discovery.
- Handle discovery failures, authentication errors, and network timeouts.
- Allow initial selection of the intended device if multiple compatible plugs are found.

DHCP reservation should be optional.

### FR-02: Continuous Monitoring

A Python background service should check the P100's reachability at configurable intervals.

Default polling interval: 10 seconds.

Each observation should capture:

- Timestamp, stored in UTC
- Device identifier
- Current IP address, when known
- Reachability status
- Response latency, when available
- Error category, if communication fails
- Monitoring service health

The application must not call `turn_on()` or `turn_off()` during normal monitoring.

### FR-03: Outage Detection

Use a state machine to identify suspected power interruptions.

Proposed states:

- **ONLINE:** Device is responding normally.
- **SUSPECTED_OUTAGE:** Multiple consecutive checks have failed.
- **RECOVERING:** Device has responded again, but recovery confirmation is pending.
- **UNKNOWN:** Monitoring is unavailable or evidence is insufficient.

Initial detection settings:

- Poll interval: 10 seconds.
- Suspected outage threshold: 3 consecutive failures.
- Recovery threshold: 2 consecutive successful checks.
- All thresholds configurable.

A suspected outage should be recorded with estimated start and restoration times, duration, and evidence supporting the classification.

A communication failure alone must not be presented as a confirmed electricity outage.

### FR-04: Historical Data Storage

Use SQLite as the local database.

Maintain two primary datasets:

**Observations**

Individual monitoring checks, including timestamps, reachability, response times, and errors.

**Outage Events**

Derived events containing:

- Unique event ID
- Estimated outage start time
- Estimated restoration time
- Estimated duration
- Event status
- Detection confidence or classification
- Manual verification flag
- Optional user notes

Preserve incomplete events when the Pi restarts or monitoring is interrupted.

Historical data should survive application upgrades and device restarts.

### FR-05: Web Dashboard

Provide a responsive dashboard accessible from desktop and mobile browsers.

Suggested stack:

- Python
- Flask
- SQLite
- Chart.js
- HTML/CSS/JavaScript

The dashboard should display current monitoring status, historical events, reliability metrics, and analytical charts.

No external cloud service should be required for normal operation.

### FR-06: Automatic Startup

Use `systemd` to start the monitoring service automatically when the Raspberry Pi boots.

Requirements:

- Restart automatically after unexpected failures.
- Continue monitoring independently of browser sessions.
- Write diagnostic logs.
- Report monitoring-service downtime.
- Do not misclassify periods when the Pi was unavailable as power outages.

## 4. Dashboard Metrics

The dashboard should calculate the following metrics for configurable date ranges.

| Metric | Description |
|---|---|
| Total outages | Number of suspected or verified outage events |
| Total downtime | Sum of estimated outage durations |
| Power availability | Percentage of valid monitored time with supply available |
| Average outage duration | Mean duration per outage |
| Median outage duration | Typical interruption duration |
| Longest outage | Maximum recorded duration |
| Shortest outage | Minimum recorded duration |
| P90 outage duration | Duration at or below which 90% of outages fall |
| Outage-free days | Days with no detected outages and sufficient monitoring coverage |
| MTBF | Mean observed powered time between outages |
| MTTR | Mean estimated restoration duration |
| Monitoring coverage | Percentage of the selected period with valid monitoring observations |

The application must clearly distinguish **estimated electricity availability** from **monitoring-system availability**.

Unknown periods must not silently be counted as either electricity uptime or downtime.

## 5. Data Visualizations

### Graph 1: Daily Outage Duration

Bar chart displaying total outage minutes per day.

Purpose: Identify the days experiencing the most downtime.

### Graph 2: Outage Start Time Distribution

Histogram displaying the number of outages beginning in each hour of the day.

Purpose: Identify recurring outage start times.

### Graph 3: Day-of-Week Outage Frequency

Bar chart showing outage frequency across Monday through Sunday.

Purpose: Identify potential weekly patterns.

### Graph 4: Outage Duration Distribution

Histogram grouping outages by duration:

- 0–5 minutes
- 5–15 minutes
- 15–30 minutes
- 30–60 minutes
- 1–2 hours
- 2–4 hours
- More than 4 hours

Purpose: Understand whether interruptions are predominantly short or prolonged.

### Graph 5: Monthly Power Availability

Line chart showing estimated electricity availability percentage across months.

Purpose: Track long-term supply reliability.

### Graph 6: Weekday–Hour Heatmap

Heatmap showing outage frequency or downtime across weekdays and hours.

Purpose: Identify recurring time-of-day patterns.

### Graph 7: Daily Outage Frequency

Bar or line chart showing the number of outages per day, with an optional seven-day rolling average.

Purpose: Detect periods with unusually frequent interruptions.

### Graph 8: Outage Timeline

Chronological timeline showing outage intervals and periods of normal operation.

Purpose: Make individual interruptions and their durations easy to inspect.

## 6. Analytics and Statistical Analysis

The application should support descriptive analytics initially, with more advanced statistical analysis added after sufficient historical data has accumulated.

### Descriptive analytics

- Daily, weekly, and monthly summaries
- Hour-of-day patterns
- Weekday versus weekend comparisons
- Duration percentiles
- Rolling averages
- Monthly reliability comparisons
- Seasonal patterns, when enough data exists

### Advanced analytics — Future Phase

Potential features:

- Poisson models for outage counts
- Negative Binomial models for overdispersed outage frequencies
- Bayesian estimation of outage rates
- Credible intervals for reliability metrics
- Probability of exceeding a specified number of outages
- Statistical comparisons between months or time periods
- Detection of unusually high outage frequency

Statistical models should report uncertainty and should not claim predictive accuracy without sufficient data and validation.

## 7. Data Accuracy and Reliability

The application must handle:

- Temporary Wi-Fi disconnections
- Router communication problems
- Tapo device reboot delays
- Device IP address changes
- Raspberry Pi restarts
- Monitoring-process crashes
- Authentication failures
- Duplicate observations
- Uncertain outage start/end timestamps

A 10-second polling interval does not guarantee 10-second accuracy. Actual uncertainty also depends on network timeouts, failure thresholds, and P100 reconnection delays.

Store the last successful observation and first failed observation around each suspected outage, and equivalent recovery timestamps, so detection uncertainty can be inspected later.

## 8. Data Export

Support exporting:

- Raw monitoring observations to CSV
- Outage event history to CSV
- Aggregated daily and monthly metrics to CSV

Use local timestamps in the dashboard (Asia/Kolkata), while storing timestamps in UTC.

## 9. User Interface Requirements

The dashboard should be:

- Responsive on desktop and mobile.
- Lightweight enough to run comfortably on a Raspberry Pi.
- Readable in both light and dark modes, if practical.
- Accessible on the home LAN through the Raspberry Pi's IP address or hostname.
- Clear about current plug reachability, monitoring health, and uncertainty.
- Equipped with date-range filters.

Include a manual verification mechanism so the user can mark an event as a confirmed power cut or a false positive.

## 10. Security

- Keep Tapo credentials outside source code.
- Use environment variables or a protected configuration file.
- Do not display credentials in the dashboard or logs.
- Keep the dashboard private to the trusted LAN initially.
- Do not expose the Flask development server directly to the public internet.
- Use a suitable production WSGI server for unattended deployment.
- Consider Tailscale for remote access in a later phase.

## 11. Non-Functional Requirements

- Low CPU and memory usage.
- No Docker requirement.
- No mandatory cloud database.
- No recurring subscription.
- Automatic recovery after process failures.
- Graceful handling of network failures.
- Database backup capability.
- Minimal manual intervention after setup.
- Straightforward installation and maintenance.

## 12. Suggested Project Structure

```text
power-monitor/
├── app.py
├── monitor.py
├── discovery.py
├── outage_detector.py
├── analytics.py
├── database.py
├── config.py
├── requirements.txt
├── templates/
│   └── dashboard.html
├── static/
│   ├── style.css
│   └── dashboard.js
├── scripts/
│   └── export_csv.py
├── systemd/
│   └── power-monitor.service
├── tests/
├── data/
│   └── power_monitor.db
└── README.md
```

The implementation may adjust this structure to keep responsibilities separated and avoid unnecessary complexity.

## 13. Implementation Phases

### Phase 1 — Connectivity and Monitoring

- Install `python-kasa`.
- Discover and authenticate with the P100.
- Verify reachability without controlling its relay.
- Run periodic checks.
- Save raw observations to SQLite.
- Test detection using a controlled unplug/replug experiment.

### Phase 2 — Outage Detection

- Implement the outage state machine.
- Record suspected outage intervals.
- Handle device rediscovery.
- Handle Raspberry Pi and service restarts.
- Classify uncertain periods.
- Validate event timing against manually observed outages.

### Phase 3 — Web Dashboard

- Build a Flask application.
- Display current monitoring state.
- Show reliability metrics.
- Add historical outage logs.
- Implement the eight primary visualizations.
- Add date-range filtering and CSV exports.

### Phase 4 — Production Hardening

- Configure systemd.
- Improve logging and error handling.
- Implement SQLite backup and retention policies.
- Add manual event verification.
- Validate extended unattended operation.
- Document installation, recovery, and maintenance.

### Phase 5 — Advanced Analytics

- Add rolling trends and seasonal comparisons.
- Introduce probabilistic outage models.
- Report uncertainty intervals.
- Add anomaly detection and optional forecasting.

## 14. Acceptance Criteria

The project will be considered successful when:

1. The Pi can automatically discover the P100 without requiring a permanent hardcoded IP address.
2. Monitoring runs continuously without a browser being open.
3. A controlled mains interruption produces a suspected outage event.
4. The system records an estimated outage start time, restoration time, and duration.
5. The system resumes monitoring automatically after power restoration and P100 reconnection.
6. Temporary communication failures are classified conservatively.
7. Historical data remains available after Raspberry Pi reboots.
8. The dashboard displays current status, metrics, and outage visualizations.
9. The user can export historical data to CSV.
10. The application does not need to switch the P100's relay ON or OFF.
11. The system distinguishes missing monitoring data from actual suspected power outages.

## 15. Out of Scope — Initial Version

The initial release will not include:

- Appliance ON/OFF control.
- Electricity consumption or wattage monitoring.
- Smart plug scheduling.
- Cloud hosting.
- Mandatory Home Assistant integration.
- Mobile-native applications.
- SMS or WhatsApp notifications.
- AI-based outage prediction.
- Utility-grid fault diagnosis.

## 16. Final Project Goal

Create a reliable, lightweight, self-hosted monitoring system that converts a simple Tapo P100 smart plug into a source of historical electricity availability observations.

The final system should enable the user to answer:

**How often does electricity fail at my home, how long do interruptions last, when do they usually happen, and is the reliability of my electricity supply improving or deteriorating?**

The system should be designed to collect useful historical data for months or years with minimal maintenance.

---

**Core design principle:** Collect accurate raw observations first, distinguish evidence from assumptions, and derive all historical metrics and visualizations from that preserved data.

