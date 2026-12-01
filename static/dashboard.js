/* Power Monitor dashboard */
(() => {
  "use strict";
  const TZ = document.body.dataset.tz || "Asia/Kolkata";
  const $ = (s) => document.querySelector(s);
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const charts = {};
  let summary = null;
  let eventsCache = [];

  // ------------------------------------------------------------ formatting
  const fmtTs = (ts, opts = {}) => ts == null ? "—" : new Date(ts * 1000).toLocaleString("en-IN",
    { timeZone: TZ, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, ...opts });
  const fmtDur = (s) => {
    if (s == null) return "—";
    s = Math.round(s);
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`;
    return `${Math.floor(s / 86400)}d ${Math.round((s % 86400) / 3600)}h`;
  };
  const fmtPct = (p, d = 3) => p == null ? "—" : `${p.toFixed(d)}%`;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const localToday = () => new Date().toLocaleDateString("en-CA", { timeZone: TZ });
  const addDays = (iso, n) => { const d = new Date(iso + "T00:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };

  async function getJSON(url, opts) {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  }

  // ------------------------------------------------------------ status
  const HEADLINES = {
    ONLINE: ["Power ON", "pill-ok"], RECOVERING: ["Recovering", "pill-warn"],
    SUSPECTED_OUTAGE: ["Suspected outage", "pill-bad"], UNKNOWN: ["Unknown", "pill-unknown"],
    MONITOR_DOWN: ["Monitor not running", "pill-unknown"], NOT_CONFIGURED: ["Setup needed", "pill-warn"],
  };

  async function refreshStatus() {
    let st;
    try { st = await getJSON("/api/status"); } catch (e) { $("#headline").textContent = "Dashboard error"; return; }
    const [txt, cls] = HEADLINES[st.headline] || [st.headline, "pill-unknown"];
    const pill = $("#headline"); pill.textContent = txt; pill.className = `pill ${cls}`;

    const p = st.plug, m = st.monitor;
    const set = (id, text, cls, hint) => { const el = $(id); el.textContent = text; el.className = `value ${cls || ""}`; $(id + "-hint").textContent = hint || ""; };
    if (!m.running) set("#st-power", "Unknown", "unknown", "no fresh monitoring data");
    else if (st.open_event) set("#st-power", "Likely OFF", "bad", `since ~${fmtTs(st.open_event.start_utc)} (${fmtDur(st.now - st.open_event.start_utc)})`);
    else if (p.state === "ONLINE") set("#st-power", "ON", "ok", "plug answering normally");
    else set("#st-power", "Unknown", "unknown", p.error || "");

    if (p.ok) set("#st-plug", "Reachable", "ok", [p.host, p.latency_ms != null ? Math.round(p.latency_ms) + " ms" : null, p.info && p.info.rssi != null ? "RSSI " + p.info.rssi : null].filter(Boolean).join(" · "));
    else if (p.reachable) set("#st-plug", "Answering with error", "warn", p.error || "");
    else set("#st-plug", p.error ? "Not answering" : "—", p.error ? "bad" : "unknown", [p.error, p.host].filter(Boolean).join(" · "));

    set("#st-monitor", m.running ? "Running" : "Not running", m.running ? "ok" : "bad",
      m.last_update ? `last check ${fmtDur(m.age_s)} ago · ${m.backend || ""}${m.backend === "simulated" ? " (SIMULATION)" : ""}` : "never ran");

    const gw = st.gateway;
    if (gw.ok === true) set("#st-gw", "Reachable", "ok", gw.host || "");
    else if (gw.ok === false) set("#st-gw", "Unreachable", "bad", `${gw.host ? gw.host + " — " : ""}plug failure may be a network problem`);
    else set("#st-gw", "—", "unknown", gw.host ? `${gw.host} · checked only while plug is silent` : "checked only while plug is silent");

    const banner = $("#setup-banner");
    const msgs = [];
    if (m.backend === "simulated") msgs.push("Running against the <b>simulated</b> plug backend — data is not real.");
    if (p.error === "not_configured") msgs.push("Tapo credentials missing: put TAPO_USERNAME / TAPO_PASSWORD in <code>.env</code> and restart the monitor.");
    if (p.error === "auth_error") msgs.push("Plug rejected the credentials (auth_error). Check the Tapo account e-mail/password in <code>.env</code>.");
    if (p.error === "no_device_selected") {
      const c = p.candidates || [];
      msgs.push(c.length > 1 ? `Several plugs found (${c.map((x) => esc(x.alias || x.host)).join(", ")}). Run <code>scripts/discover_devices.py --select N</code>.`
        : "No plug selected yet — waiting for discovery. Is the P100 powered and on the same LAN?");
    }
    banner.innerHTML = msgs.join("<br>");
    banner.hidden = msgs.length === 0;
  }

  // ------------------------------------------------------------ range
  function rangeQS() { return `start=${$("#start").value}&end=${$("#end").value}`; }
  function setPreset(days) {
    const end = localToday();
    $("#end").value = end; $("#start").value = addDays(end, -(days - 1));
    document.querySelectorAll(".presets button").forEach((b) => b.classList.toggle("active", +b.dataset.days === days));
  }

  // ------------------------------------------------------------ metrics
  function renderMetrics(m) {
    const card = (k, v, title = "") => `<div class="metric" title="${esc(title)}"><div class="v">${v}</div><div class="k">${k}</div></div>`;
    $("#metrics-power").innerHTML = [
      card("Power availability", fmtPct(m.availability_pct), "Share of validly monitored time with supply available"),
      card("Total outages", m.total_outages),
      card("Total downtime", fmtDur(m.total_downtime_s)),
      card("Average duration", fmtDur(m.avg_duration_s)),
      card("Median duration", fmtDur(m.median_duration_s)),
      card("P90 duration", fmtDur(m.p90_duration_s)),
      card("Longest", fmtDur(m.longest_s)),
      card("Shortest", fmtDur(m.shortest_s)),
      card("MTBF", fmtDur(m.mtbf_s), "Mean powered time between outages"),
      card("MTTR", fmtDur(m.mttr_s), "Mean estimated restoration time"),
      card("Outage-free days", `${m.outage_free_days} / ${m.days_in_range}`, "Days with no outage and enough monitoring coverage"),
    ].join("");
    $("#metrics-monitor").innerHTML = [
      card("Monitoring coverage", fmtPct(m.coverage_pct, 2), summary && summary.range.monitoring_since_utc
        ? `Share of the period with valid observations, counted from when monitoring began (${fmtTs(summary.range.monitoring_since_utc)})`
        : "Share of the selected period with valid observations"),
      card("Unknown time", fmtDur(m.unknown_s), "Monitor down or network issue — counted as neither uptime nor downtime"),
      card("Network-issue time", fmtDur(m.network_unknown_s)),
      card("Network-issue events", m.network_issue_events),
      card("Unverified events", m.unverified_events),
    ].join("");
  }

  // ------------------------------------------------------------ charts
  function chartDefaults() {
    Chart.defaults.color = css("--muted");
    Chart.defaults.borderColor = css("--border");
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    Chart.defaults.maintainAspectRatio = false;
    Chart.defaults.plugins.legend.display = false;
  }
  function upsert(id, config) {
    if (charts[id]) { charts[id].data = config.data; charts[id].options = config.options || {}; charts[id].update(); return; }
    charts[id] = new Chart(document.getElementById(id), config);
  }
  const bar = (labels, data, color, extra = {}) => ({ type: "bar", data: { labels, datasets: [{ data, backgroundColor: color, borderRadius: 3, ...extra }] },
    options: { scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } } });

  function renderCharts(s) {
    const out = css("--out"), accent = css("--accent");
    const dayLabels = s.daily.map((d) => d.date.slice(5));
    // Rolling window scales with the selected range; only well-covered days count.
    const nDays = s.daily.length;
    const win = nDays <= 14 ? 0 : nDays <= 45 ? 7 : nDays <= 120 ? 14 : 30;
    const ok = s.daily.map((d) => d.well_covered);
    const muted = css("--muted");
    function avgChart(id, capId, title, unit, values, fmt) {
      const okVals = values.filter((_, i) => ok[i]);
      const periodAvg = okVals.length ? okVals.reduce((a, b) => a + b, 0) / okVals.length : null;
      const rolling = values.map((_, i) => {
        if (!win) return null;
        const w = values.slice(Math.max(0, i - win + 1), i + 1).filter((_, j) => ok[Math.max(0, i - win + 1) + j]);
        return w.length ? +(w.reduce((a, b) => a + b, 0) / w.length).toFixed(2) : null;
      });
      const datasets = [{ type: "bar", label: title, data: values, backgroundColor: out, borderRadius: 3, order: 3 }];
      if (win) datasets.push({ type: "line", label: `${win}-day avg`, data: rolling, borderColor: accent, borderWidth: 1.5,
                               pointRadius: 0, tension: .3, spanGaps: false, order: 1 });
      if (periodAvg != null) datasets.push({ type: "line", label: "Period avg", data: values.map(() => +periodAvg.toFixed(2)),
                               borderColor: muted, borderWidth: 1, borderDash: [4, 4], pointRadius: 0, order: 2 });
      upsert(id, { type: "bar", data: { labels: dayLabels, datasets },
                   options: { scales: { y: { beginAtZero: true } }, interaction: { mode: "index", intersect: false } } });
      const parts = [title];
      if (win) parts.push(`${win}-day avg`);
      if (periodAvg != null) parts.push(`avg ${fmt(periodAvg)}${unit}/day`);
      $(capId).textContent = parts.join(" · ");
    }
    avgChart("c-daily-dur", "#cap-daily-dur", "Daily outage duration (min)", " min",
             s.daily.map((d) => d.downtime_min), (v) => v.toFixed(v < 10 ? 1 : 0));
    avgChart("c-daily-count", "#cap-daily-count", "Daily outage count", "",
             s.daily.map((d) => d.outages), (v) => v.toFixed(1));
    upsert("c-hour", bar([...Array(24).keys()].map((h) => String(h).padStart(2, "0")), s.hour_of_day, out));
    upsert("c-weekday", bar(s.weekday.labels, s.weekday.counts, out));
    upsert("c-buckets", bar(s.duration_buckets.map((b) => b.label), s.duration_buckets.map((b) => b.count), out));
    const av = s.monthly.map((m) => m.availability_pct).filter((x) => x != null);
    upsert("c-monthly", {
      type: "line",
      data: { labels: s.monthly.map((m) => m.month), datasets: [{ data: s.monthly.map((m) => m.availability_pct), borderColor: accent, backgroundColor: accent, pointRadius: 4, spanGaps: true }] },
      options: { scales: { y: { suggestedMin: av.length ? Math.max(0, Math.min(...av) - 0.5) : 95, suggestedMax: 100 } } },
    });
    renderHeatmap(s);
    renderTimeline(s.timeline);
  }

  function renderHeatmap(s) {
    const mode = $("#heat-mode").value;
    const grid = s.heatmap[mode];
    const max = Math.max(1e-9, ...grid.flat());
    const c0 = css("--heat0"), c1 = css("--heat1");
    let html = "<table><tr><th></th>" + [...Array(24).keys()].map((h) => `<th>${h}</th>`).join("") + "</tr>";
    grid.forEach((row, d) => {
      html += `<tr><th>${s.weekday.labels[d]}</th>` + row.map((v, h) => {
        const t = v / max;
        const bg = v ? `color-mix(in srgb, ${c1} ${Math.round(15 + 85 * t)}%, ${c0})` : c0;
        return `<td style="background:${bg}" title="${s.weekday.labels[d]} ${h}:00 — ${v}${mode === "counts" ? " outage(s)" : " min"}">${v ? (mode === "counts" ? v : Math.round(v)) : ""}</td>`;
      }).join("") + "</tr>";
    });
    $("#heatmap").innerHTML = html + "</table>";
  }

  function renderTimeline(tl) {
    const [lo, hi] = tl.range;
    const span = Math.max(hi - lo, 1);
    const pos = (a, b) => `left:${(100 * (a - lo)) / span}%;width:${(100 * (b - a)) / span}%`;
    let html = tl.monitor_gaps.map(([a, b]) => `<div class="seg gap" style="${pos(a, b)}" title="Monitor not running: ${fmtTs(a)} → ${fmtTs(b)}"></div>`).join("");
    html += tl.events.map((e) => {
      const cls = e.verification === "false_positive" ? "fp" : (e.counted && e.confidence !== "low" ? "out" : "low");
      return `<div class="seg ${cls}" data-id="${e.id}" style="${pos(Math.max(e.start, lo), Math.min(e.end, hi))}" title="#${e.id} ${fmtTs(e.start)} → ${fmtTs(e.end)} (${fmtDur(e.end - e.start)}) ${e.classification}"></div>`;
    }).join("");
    $("#timeline").innerHTML = html;
    let axis = $("#timeline").nextElementSibling;
    if (!axis || !axis.classList.contains("timeline-axis")) {
      axis = document.createElement("div"); axis.className = "timeline-axis"; $("#timeline").after(axis);
    }
    const ticks = 5;
    axis.innerHTML = [...Array(ticks + 1).keys()].map((i) => `<span>${fmtTs(lo + (span * i) / ticks, { second: undefined })}</span>`).join("");
  }

  // ------------------------------------------------------------ events
  const TYPE = { suspected_power_outage: "Power (suspected)", network_issue: "Network issue" };
  const VER = { confirmed: "✔ confirmed", false_positive: "✘ false positive" };
  // A confirmed event is a power cut by the user's word (analytics counts it as one).
  const typeLabel = (e) => e.verification === "confirmed" ? "Power (confirmed)" : (TYPE[e.classification] || e.classification);
  // Once verified, the automatic confidence is only historical evidence: grey it out.
  const confBadge = (e) => e.verification
    ? `<span class="badge ${e.confidence} overridden" title="Automatic confidence; overridden by manual verification">${e.confidence}</span>`
    : `<span class="badge ${e.confidence}">${e.confidence}</span>`;
  async function refreshEvents() {
    eventsCache = await getJSON(`/api/events?${rangeQS()}`);
    const tbody = $("#events tbody");
    if (!eventsCache.length) { tbody.innerHTML = `<tr><td colspan="8" class="hint">No events in this range.</td></tr>`; return; }
    tbody.innerHTML = eventsCache.map((e) => `<tr>
      <td>${e.id}</td>
      <td>${fmtTs(e.start_utc)}${e.start_uncertainty_s != null ? ` <span class="hint">±${fmtDur(e.start_uncertainty_s)}</span>` : ' <span class="hint">(start unknown)</span>'}</td>
      <td>${e.status === "open" ? "<b>ongoing</b>" : fmtTs(e.end_utc)}${e.end_uncertainty_s != null ? ` <span class="hint">±${fmtDur(e.end_uncertainty_s)}</span>` : ""}${e.status === "incomplete" ? ' <span class="hint">(≥, monitor stopped)</span>' : ""}</td>
      <td>${e.status === "open" ? fmtDur(Date.now() / 1000 - e.start_utc) + "…" : fmtDur(e.duration_s)}</td>
      <td>${typeLabel(e)}</td>
      <td>${confBadge(e)}</td>
      <td>${VER[e.verification] || '<span class="hint">unverified</span>'}</td>
      <td><button data-id="${e.id}">Details</button></td></tr>`).join("");
  }

  function openEvent(id) {
    const e = eventsCache.find((x) => x.id === +id);
    if (!e) return;
    $("#ev-title").textContent = `Event #${e.id} — ${typeLabel(e)}`;
    const rows = [
      ["Status", e.status], ["Confidence", e.verification ? `${e.confidence} (automatic; overridden by manual verification)` : e.confidence],
      ["Estimated start", `${fmtTs(e.start_utc)} ± ${fmtDur(e.start_uncertainty_s)}`],
      ["Estimated end", e.end_utc ? `${fmtTs(e.end_utc)} ± ${fmtDur(e.end_uncertainty_s)}` : "—"],
      ["Duration", fmtDur(e.duration_s)],
      ["Last OK check before", fmtTs(e.last_ok_utc)], ["First failed check", fmtTs(e.first_fail_utc)],
      ["Outage declared at", fmtTs(e.detected_utc)], ["Last failed check", fmtTs(e.last_fail_utc)],
      ["First OK check after", fmtTs(e.first_ok_utc)], ["Recovery confirmed", fmtTs(e.recovered_utc)],
      ["Failed checks", e.fail_count], ["Router checks (failed)", `${e.gateway_checks} (${e.gateway_failures})`],
      ["Flaps", e.flaps], ["Evidence", ((e.evidence && e.evidence.reasons) || []).join("; ") || "—"],
      ["Verification", VER[e.verification] || "unverified"], ["Notes", e.notes || "—"],
    ];
    $("#ev-details").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
    $("#ev-dialog").showModal();
  }

  $("#events").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-id]"); if (b) openEvent(b.dataset.id); });
  $("#timeline").addEventListener("click", async (ev) => {
    const seg = ev.target.closest(".seg[data-id]");
    if (!seg) return;
    if (!eventsCache.find((x) => x.id === +seg.dataset.id)) await refreshEvents();
    openEvent(seg.dataset.id);
  });

  // ------------------------------------------------------------ Bayesian long-run outlook
  // Precomputed nightly by scripts/bayes_report.py (power-bayes.timer); covers ALL history,
  // so it ignores the date range. The page only reads /api/bayes.
  let bayes = null, bayesFetchedAt = 0;
  const STALE_S = 36 * 3600;
  const pct = (p, d = 0) => `${(100 * p).toFixed(d)}%`;
  const pctR = (r, d = 0) => `likely ${(100 * r.lo).toFixed(d)}–${(100 * r.hi).toFixed(d)}%`;
  const num = (v, d = 2) => (+v).toFixed(d);
  const fmtMin = (m) => m >= 90 ? `${(m / 60).toFixed(1)} h` : `${Math.round(m)} min`;
  const dayFmt = (iso) => new Date(iso + "T12:00:00Z").toLocaleDateString("en-IN", { day: "2-digit", month: "short", timeZone: "UTC" });
  const agoTxt = (s) => s < 3600 ? `${Math.max(1, Math.round(s / 60))} min ago` : s < 48 * 3600 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`;
  const bcard = (k, v, r = "", title = "") => `<div class="metric" title="${esc(title)}"><div class="v">${v}</div><div class="k">${esc(k)}</div>${r ? `<div class="r">${esc(r)}</div>` : ""}</div>`;
  const alpha = (hex, a) => {   // canvas needs a plain colour, not color-mix()
    const h = hex.replace("#", ""), f = h.length === 3 ? h.split("").map((x) => x + x).join("") : h.slice(0, 6);
    const n = parseInt(f, 16);
    return Number.isNaN(n) ? hex : `rgba(${n >> 16 & 255}, ${n >> 8 & 255}, ${n & 255}, ${a})`;
  };

  function bayesAge() {
    return bayes ? (bayes.now - bayes.generated_utc) + (Date.now() / 1000 - bayesFetchedAt) : null;
  }
  function renderBayesAge() {
    const age = bayesAge();
    if (age == null) return;
    const stale = age > STALE_S;
    document.querySelectorAll("#bayes .upd").forEach((el) => {
      el.textContent = `Last updated ${agoTxt(age)}${stale ? " · stale" : ""}`;
      el.classList.toggle("stale", stale);
      el.title = `Calculated ${fmtTs(bayes.generated_utc)}. Recalculated once a day (about 04:00).`;
    });
    const d = bayes.data;
    $("#bayes-meta").textContent = `Based on ${d.outages} outages over ${num(d.monitored_days, 1)} monitored days since ` +
      `${fmtTs(d.monitoring_since_utc, { hour: undefined, minute: undefined, second: undefined })}. ` +
      `Recalculated once a day · last updated ${agoTxt(age)}` +
      (stale ? " (stale: the nightly calculation may have failed)" : "") +
      (bayes.diagnostics_ok ? "" : " · note: the last calculation had convergence warnings");
  }

  async function refreshBayes() {
    let b;
    try { b = await getJSON("/api/bayes"); } catch (e) { $("#bayes-meta").textContent = "Long-run analysis unavailable."; return; }
    if (!b.available) {
      $("#bayes").hidden = true;
      $("#bayes-meta").textContent = "The long-run analysis has not been calculated yet. It runs once a day.";
      return;
    }
    bayes = b; bayesFetchedAt = Date.now() / 1000;
    $("#bayes").hidden = false;
    renderBayes();
  }

  function renderBayes() {
    if (!bayes) return;
    const accent = css("--accent"), out = css("--out"), muted = css("--muted"), fp = css("--fp");
    const legend = { display: true, position: "bottom", labels: { boxWidth: 12, boxHeight: 12, usePointStyle: false } };

    // ---- 1. how often (numbers only)
    const r = bayes.rate;
    $("#bayes-rate").innerHTML = [
      bcard("Expected outages per day", num(r.per_day.median), `likely ${num(r.per_day.lo)}–${num(r.per_day.hi)}`,
        "Long-run average number of outages per day"),
      bcard("Chance of at least one outage on a given day", pct(r.p_any_day.median), pctR(r.p_any_day)),
      bcard("Expected outages per 30 days", `≈ ${Math.round(r.per_month.median)}`,
        `likely ${Math.round(r.per_month.lo)}–${Math.round(r.per_month.hi)}`),
      bcard("Plain average so far", `${num(r.simple_avg_per_day)} / day`,
        `${bayes.data.outages} outages ÷ ${num(bayes.data.monitored_days, 1)} days`),
    ].join("");
    $("#bayes-rate-text").innerHTML =
      `On a typical day there is about a <b>${pct(r.p_any_day.median)}</b> chance of at least one power cut, and about ` +
      `<b>${num(r.per_day.median)}</b> cuts a day on average (≈ ${Math.round(r.per_month.median)} a month). The likely range ` +
      `(${num(r.per_day.lo)}–${num(r.per_day.hi)} a day) shows how sure we can be: it is wide because there are only ` +
      `${Math.round(bayes.data.monitored_days)} days of history, and it narrows as more days are recorded. The model also allows ` +
      `for “bunched” days, when several cuts come together.`;

    // ---- 2. more frequent? (change-point)
    const c = bayes.change;
    const labels = c.days.map((d) => d.slice(5));
    upsert("c-b-change", {
      type: "bar",
      data: { labels, datasets: [
        { type: "line", label: "Likely range (low)", data: c.rate_lo, borderWidth: 0, pointRadius: 0, stepped: "middle", order: 2 },
        { type: "line", label: "Likely range of the rate", data: c.rate_hi, borderWidth: 0, pointRadius: 0, stepped: "middle",
          fill: "-1", backgroundColor: alpha(accent, .18), order: 2 },
        { type: "line", label: "Estimated outage rate", data: c.rate_median, borderColor: accent, borderWidth: 2.5,
          pointRadius: 0, stepped: "middle", order: 1 },
        { type: "bar", label: "Outages that day", data: c.counts, backgroundColor: fp, borderRadius: 3, order: 3 },
      ] },
      options: {
        interaction: { mode: "index", intersect: false },
        scales: { y: { beginAtZero: true, title: { display: true, text: "outages per day" } } },
        plugins: { legend: { ...legend, labels: { ...legend.labels, filter: (i) => i.text !== "Likely range (low)" } },
          tooltip: { filter: (i) => i.dataset.label !== "Likely range (low)",
            callbacks: { title: (it) => dayFmt(c.days[it[0].dataIndex]),
              label: (i) => i.dataset.label === "Likely range of the rate"
                ? `Likely range: ${num(c.rate_lo[i.dataIndex])}–${num(c.rate_hi[i.dataIndex])} / day`
                : i.dataset.type === "bar" ? `Outages that day: ${i.raw}` : `Estimated rate: ${num(i.raw)} / day` } } },
      },
    });
    const changed = c.bayes_factor >= 3;
    $("#bayes-change-m").innerHTML = [
      bcard("Evidence of a change", `${esc(c.strength)}`, `the data favour “changed” ${num(c.bayes_factor, 0)}× over “no change”`,
        "Bayes factor: how many times better a model with one change explains the data than a constant rate"),
      bcard("Outages per day: before → now", `${num(c.before.median)} → ${num(c.after.median)}`,
        `about ${num(c.ratio.median, 1)}× as often`),
      bcard("Change most likely began", dayFmt(c.most_likely_day), `likely between ${dayFmt(c.window_90[0])} and ${dayFmt(c.window_90[1])}`),
    ].join("");
    $("#bayes-change-text").innerHTML = changed
      ? `<b>Yes, very likely.</b> Grey bars are the outages on each day, and the blue line is the estimated outage rate. ` +
        `Since around <b>${dayFmt(c.most_likely_day)}</b>, cuts happen about <b>${num(c.after.median)} a day</b>, compared with ` +
        `${num(c.before.median)} a day before: about <b>${num(c.ratio.median, 1)}×</b> as often. The evidence is ${esc(c.strength)}. ` +
        `The model looks for the single most likely day the rate switched, so a gradual change would also show up as a step.`
      : `<b>No clear sign of a change.</b> Grey bars are the outages on each day, and the blue line is the estimated rate. ` +
        `The data fit a steady rate about as well as one with a change (evidence ${num(c.bayes_factor, 1)}×), ` +
        `so day-to-day ups and downs are most likely chance.`;

    // ---- 3. how long
    const du = bayes.duration;
    const pts = (ys) => du.t_min.map((t, i) => ({ x: t, y: 100 * ys[i] }));
    const TICKS = [1, 2, 5, 10, 15, 30, 60, 120, 240, 600];
    upsert("c-b-dur", {
      type: "line",
      data: { datasets: [
        { label: "Likely range (low)", data: pts(du.p_longer_lo), borderWidth: 0, pointRadius: 0 },
        { label: "Likely range", data: pts(du.p_longer_hi), borderWidth: 0, pointRadius: 0, fill: "-1", backgroundColor: alpha(accent, .18) },
        { label: "Estimated chance", data: pts(du.p_longer_median), borderColor: accent, borderWidth: 2.5, pointRadius: 0 },
        { type: "scatter", label: "Real outages", data: du.observed.map((o) => ({ x: o.min, y: 100 * o.p_longer })),
          backgroundColor: out, pointRadius: 3.5 },
      ] },
      options: {
        interaction: { mode: "nearest", intersect: false, axis: "x" },
        scales: {
          x: { type: "logarithmic", min: 1, max: 600, title: { display: true, text: "outage length (log scale)" },
            afterBuildTicks: (ax) => { ax.ticks = TICKS.map((v) => ({ value: v })); },
            ticks: { callback: (v) => (v >= 60 ? `${v / 60}h` : `${v}m`) } },
          y: { min: 0, max: 100, title: { display: true, text: "% of outages lasting longer" }, ticks: { callback: (v) => `${v}%` } },
        },
        plugins: { legend: { ...legend, labels: { ...legend.labels, filter: (i) => i.text !== "Likely range (low)" } },
          tooltip: { filter: (i) => i.dataset.label === "Estimated chance" || i.dataset.label === "Real outages",
            callbacks: { title: (it) => `Longer than ${fmtMin(it[0].raw.x)}`,
              label: (i) => i.dataset.label === "Real outages" ? `A real outage of ${fmtMin(i.raw.x)}`
                : `Chance: ${i.raw.y.toFixed(i.raw.y < 10 ? 1 : 0)}%` } } },
      },
    });
    const oneIn = (p) => (p > 0 ? Math.max(1, Math.round(1 / p)) : null);
    $("#bayes-dur-m").innerHTML = [
      bcard("Typical outage length", fmtMin(du.typical_min.median), `likely ${fmtMin(du.typical_min.lo)}–${fmtMin(du.typical_min.hi)}`,
        "Median: half of outages are shorter, half longer"),
      bcard("Longer than 30 min", pct(du.p_over_30.median), pctR(du.p_over_30)),
      bcard("Longer than 1 hour", pct(du.p_over_60.median, 1), pctR(du.p_over_60, 1)),
      bcard("Longer than 2 hours", pct(du.p_over_120.median, 1), pctR(du.p_over_120, 1)),
    ].join("");
    const n60 = oneIn(du.p_over_60.median);
    $("#bayes-dur-text").innerHTML =
      `Most cuts are short. A typical one lasts about <b>${fmtMin(du.typical_min.median)}</b>, about ` +
      `<b>${pct(du.p_over_30.median)}</b> last longer than 30 minutes${n60 ? `, and roughly 1 in ${n60} lasts over an hour` : ""}. ` +
      `<i>How to read it:</i> pick a length on the bottom axis, and the blue line gives the chance that a cut lasts longer than that. Red dots are real outages.` +
      (du.p_seeing_longest < 0.1
        ? ` The longest so far (<b>${fmtMin(du.longest_min)}</b>) is far longer than the rest, probably a fault rather than a routine cut, so treat the 1 h+ figures as optimistic.`
        : "");

    // ---- 4. time of day
    const t = bayes.time_of_day;
    upsert("c-b-tod", {
      type: "bar",
      data: { labels: t.blocks, datasets: [
        { label: "Estimated chance", data: t.p_median.map((p) => 100 * p), backgroundColor: alpha(accent, .45), borderRadius: 3,
          grouped: false, barPercentage: .8, order: 2 },
        { label: "Likely range", data: t.p_lo.map((lo, i) => [100 * lo, 100 * t.p_hi[i]]), backgroundColor: accent,
          grouped: false, barPercentage: .12, order: 1 },
      ] },
      options: {
        interaction: { mode: "index", intersect: false },
        scales: { x: { title: { display: true, text: "time of day (IST), 4-hour windows" } },
          y: { min: 0, max: 100, title: { display: true, text: "chance an outage starts, per day" }, ticks: { callback: (v) => `${v}%` } } },
        plugins: { legend,
          tooltip: { callbacks: {
            title: (it) => `${t.blocks[it[0].dataIndex]} IST`,
            label: (i) => i.datasetIndex === 0 ? `Chance on a given day: ${i.raw.toFixed(0)}%`
              : `Likely range: ${i.raw[0].toFixed(0)}–${i.raw[1].toFixed(0)}%`,
            afterBody: (it) => [`Outages so far in this window: ${t.counts[it[0].dataIndex]}`] } } },
      },
    });
    const top = t.riskiest, q = t.quietest;
    $("#bayes-tod-m").innerHTML = [
      bcard("Riskiest window", `${t.blocks[top]}`, `${pct(t.p_median[top])} chance per day (likely ${(100 * t.p_lo[top]).toFixed(0)}–${(100 * t.p_hi[top]).toFixed(0)}%)`),
      bcard("Quietest window", `${t.blocks[q]}`, `${pct(t.p_median[q])} chance per day`),
    ].join("");
    const night = !t.top3.includes(0) && !t.top3.includes(5);
    $("#bayes-tod-text").innerHTML =
      `Cuts cluster in <b>${t.top3.map((i) => t.blocks[i]).join("</b>, <b>")}</b> IST` +
      (night ? ` and hardly ever start at night, which fits scheduled power cuts.` : ".") +
      ` Each bar is the chance that a cut starts in that 4-hour window on a given day, and the thin dark bar is its likely range. ` +
      `Windows with few outages are pulled slightly toward the overall average, so a one-off cut doesn't look like a pattern.`;

    renderBayesAge();
  }

  // ------------------------------------------------------------ wiring
  async function refreshSummary() {
    summary = await getJSON(`/api/summary?${rangeQS()}`);
    renderMetrics(summary.metrics);
    renderCharts(summary);
  }
  async function refreshAll() {
    await Promise.allSettled([refreshStatus(), refreshSummary(), refreshEvents()]);
  }

  document.querySelectorAll(".presets button").forEach((b) => b.addEventListener("click", () => { setPreset(+b.dataset.days); refreshAll(); }));
  ["#start", "#end"].forEach((id) => $(id).addEventListener("change", () => {
    document.querySelectorAll(".presets button").forEach((b) => b.classList.remove("active")); refreshAll();
  }));
  $("#heat-mode").addEventListener("change", () => summary && renderHeatmap(summary));
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    Object.values(charts).forEach((c) => c.destroy()); for (const k in charts) delete charts[k];
    chartDefaults(); summary && renderCharts(summary); renderBayes();
  });

  chartDefaults();
  setPreset(30);
  refreshAll();
  setInterval(refreshStatus, 10_000);
  setInterval(() => { refreshSummary(); refreshEvents(); }, 60_000);
  refreshBayes();
  setInterval(refreshBayes, 10 * 60_000);   // results change once a day; this just picks up the new run
  setInterval(renderBayesAge, 60_000);
})();
