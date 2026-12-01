#!/usr/bin/env python3
"""Bayesian outage analysis -> self-contained HTML report (offline; not part of the dashboard).

Runs in its own venv so the dashboard's .venv stays untouched:
    python3 -m venv .venv-bayes && .venv-bayes/bin/pip install -r requirements-bayes.txt
    .venv-bayes/bin/python scripts/bayes_report.py            # -> reports/bayes_report.html
    .venv-bayes/bin/python scripts/bayes_report.py --quick    # fewer draws, for testing

The database is opened READ-ONLY. Models (PyMC):
  1. Outage rate        counts/day ~ NegativeBinomial(rate x monitored fraction)
  2. Change-point       did the daily rate change at some day? (Poisson, two regimes)
  3. Duration           durations ~ LogNormal -> P(an outage lasts longer than t)
  4. Time of day        hierarchical Poisson over 4-hour blocks (partial pooling)
  5. 30-day forecast    posterior predictive from models 1-3
"""
from __future__ import annotations

import argparse
import base64
import html
import io
import json
import math
import os
import sqlite3
import sys
import time
import warnings
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

import analytics  # noqa: E402
import config as config_mod  # noqa: E402
import database as db  # noqa: E402

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

HDI_PROB = 0.90
FINDINGS: list[str] = []   # one plain sentence per section, shown at the top of the report
RESULTS: dict = {}         # numbers + chart series for the dashboard (written as JSON)
JSON_VERSION = 1


def r4(x):
    return round(float(x), 4)


def rng3(x, prob=HDI_PROB):
    """median + 90% HDI as a small dict."""
    lo, hi = hdi(x, prob)
    return {"median": r4(np.median(x)), "lo": r4(lo), "hi": r4(hi)}
BLOCK_H = 4
BLOCKS = [f"{h:02d}–{h + BLOCK_H:02d}" for h in range(0, 24, BLOCK_H)]

# palette
INK, MUTED, GRID = "#1f2933", "#6b7785", "#e4e7eb"
ACCENT, ACCENT_SOFT = "#2f6fd6", "#9dbcf0"
WARM, WARM_SOFT = "#d9822b", "#f3c79a"
GOOD = "#2e8b57"

plt.rcParams.update({
    "figure.dpi": 130, "savefig.dpi": 130, "font.size": 10,
    "axes.edgecolor": GRID, "axes.labelcolor": INK, "axes.titlecolor": INK,
    "axes.titlesize": 11, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
    "xtick.color": MUTED, "ytick.color": MUTED, "legend.frameon": False,
})


# ============================================================ helpers
def hdi(x, prob=HDI_PROB):
    """Shortest interval containing `prob` of the samples."""
    x = np.sort(np.asarray(x).ravel())
    n = len(x)
    k = max(1, int(math.floor(prob * n)))
    widths = x[k:] - x[: n - k]
    i = int(np.argmin(widths))
    return float(x[i]), float(x[i + k])


def flat(idata, name):
    return idata.posterior[name].values.reshape(-1, *idata.posterior[name].values.shape[2:])


def fig_to_img(fig, alt):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f'<img src="data:image/png;base64,{b64}" alt="{html.escape(alt)}">'


def fmt_min(m):
    if m >= 90:
        return f"{m / 60:.1f} h"
    return f"{m:.0f} min"


def diag_rows(idata, names, label):
    import arviz as az
    s = az.summary(idata, var_names=names)
    rows = []
    for idx, r in s.iterrows():
        ok = r["r_hat"] <= 1.01 and r["ess_bulk"] >= 400
        rows.append((label, str(idx), float(r["r_hat"]), int(r["ess_bulk"]), ok))
    return rows


# ============================================================ data
def load_data(cfg, now):
    tz = ZoneInfo(cfg.dashboard.timezone)
    path = (ROOT / cfg.db_path) if not Path(cfg.db_path).is_absolute() else Path(cfg.db_path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    epoch = db.monitoring_epoch(conn)
    cov = analytics.merge(db.coverage_overlapping(conn, epoch, now))
    cov = analytics.clip(cov, epoch, now)
    events = [db.event_from_row(r) for r in conn.execute("SELECT * FROM outage_events ORDER BY start_utc")]
    conn.close()
    counted = [e for e in events if analytics.is_counted(e) and e["start_utc"] >= epoch]
    excluded = [e for e in events if not analytics.is_counted(e)]

    # per local day: exposure (monitored fraction of the day) and outage starts
    days, exposure, counts = [], [], []
    d = datetime.fromtimestamp(epoch, tz).date()
    last = datetime.fromtimestamp(now, tz).date()
    while d <= last:
        a, b = analytics.local_day_bounds(d, tz)
        days.append(d)
        exposure.append(analytics.measure_in(cov, max(a, epoch), min(b, now)) / 86400)
        counts.append(sum(1 for e in counted if a <= e["start_utc"] < b))
        d += timedelta(days=1)

    # per 4-hour block: exposure in days and outage starts
    blk_exp = np.zeros(len(BLOCKS))
    for d in days:
        a, _ = analytics.local_day_bounds(d, tz)
        for i in range(len(BLOCKS)):
            lo, hi = a + i * BLOCK_H * 3600, a + (i + 1) * BLOCK_H * 3600
            blk_exp[i] += analytics.measure_in(cov, max(lo, epoch), min(hi, now)) / 86400
    hours = [datetime.fromtimestamp(e["start_utc"], tz).hour for e in counted]
    blk_cnt = np.zeros(len(BLOCKS), dtype=int)
    for h in hours:
        blk_cnt[h // BLOCK_H] += 1

    durations = np.array([e["duration_s"] / 60 for e in counted if e.get("duration_s")])
    return {
        "tz": tz, "epoch": epoch, "now": now, "days": days,
        "exposure": np.array(exposure), "counts": np.array(counts, dtype=int),
        "blk_exp": blk_exp, "blk_cnt": blk_cnt, "hours": hours,
        "durations": durations, "n_events": len(counted),
        "verif": Counter(e["verification"] or "unverified" for e in counted),
        "excluded": len(excluded),
    }


# ============================================================ models
def sample(model, args, **kw):
    import pymc as pm
    with model:
        return pm.sample(draws=args.draws, tune=args.tune, chains=4, cores=4,
                         random_seed=args.seed, progressbar=False, **kw)


def model_rate(D, args):
    import pymc as pm
    with pm.Model() as m:
        lam = pm.Gamma("lam", alpha=1.0, beta=1.0)          # outages per day; prior mean 1
        inv_phi = pm.HalfNormal("inv_phi", sigma=1.0)       # 0 = plain Poisson; bigger = clumpier
        pm.NegativeBinomial("y", mu=lam * D["exposure"] + 1e-9, alpha=1.0 / (inv_phi + 1e-6),
                            observed=D["counts"])
    return sample(m, args, target_accept=0.95)


def cp_loglik(l1, l2, D):
    """log P(data | tau, lam1, lam2) for every possible change day tau (numpy, per draw)."""
    from scipy.special import gammaln
    y, ex = D["counts"], D["exposure"]
    n = len(y)
    taus = np.arange(1, n)
    mask = np.arange(n)[None, :] < taus[:, None]                     # (T, n)
    mu = np.where(mask, l1, l2) * ex + 1e-9
    return (y * np.log(mu) - mu - gammaln(y + 1)).sum(1)              # (T,)


def cp_bayes_factor(D, a=1.0, b=1.0):
    """Exact marginal-likelihood ratio: one change-point (uniform day) vs a constant rate.
    Gamma(a, b) priors on the rates; the y*log(exposure) - log(y!) terms cancel."""
    from scipy.special import gammaln, logsumexp
    y, ex = D["counts"], D["exposure"]

    def logml(Y, E):
        return a * math.log(b) - gammaln(a) + gammaln(a + Y) - (a + Y) * np.log(b + E)

    cy, ce = np.cumsum(y), np.cumsum(ex)
    Y, E = cy[-1], ce[-1]
    taus = np.arange(1, len(y))
    l_cp = logml(cy[taus - 1], ce[taus - 1]) + logml(Y - cy[taus - 1], E - ce[taus - 1])
    return float(np.exp(logsumexp(l_cp) - math.log(len(taus)) - logml(Y, E)))


def model_changepoint(D, args):
    """Change day tau is summed out exactly (uniform prior), so NUTS can sample the rates;
    P(tau | data) is recovered per draw afterwards (see section_changepoint)."""
    import pymc as pm
    import pytensor.tensor as pt
    y, ex = D["counts"], D["exposure"]
    n = len(y)
    taus = np.arange(1, n)
    mask = (np.arange(n)[None, :] < taus[:, None]).astype("float64")
    with pm.Model() as m:
        lam1 = pm.Gamma("lam_before", alpha=1.0, beta=1.0)
        lam2 = pm.Gamma("lam_after", alpha=1.0, beta=1.0)
        mu = (mask * lam1 + (1 - mask) * lam2) * ex + 1e-9
        ll = (y * pt.log(mu) - mu - pt.gammaln(y + 1)).sum(axis=1)
        pm.Potential("marginal_tau", pm.math.logsumexp(ll) - math.log(len(taus)))
    return sample(m, args, target_accept=0.95)


def model_duration(D, args):
    import pymc as pm
    with pm.Model() as m:
        mu = pm.Normal("mu", mu=math.log(10), sigma=1.5)   # log-minutes; prior centred on 10 min
        sigma = pm.HalfNormal("sigma", sigma=1.5)
        pm.LogNormal("d", mu=mu, sigma=sigma, observed=D["durations"])
    return sample(m, args)


def model_timeofday(D, args):
    import pymc as pm
    k = len(BLOCKS)
    with pm.Model() as m:
        log_mean = pm.Normal("log_mean", mu=math.log(1.0 / k), sigma=1.0)
        spread = pm.HalfNormal("spread", sigma=1.0)              # how different blocks are allowed to be
        z = pm.Normal("z", 0.0, 1.0, shape=k)                    # non-centred
        lam_b = pm.Deterministic("lam_block", pm.math.exp(log_mean + spread * z))
        pm.Poisson("y", mu=lam_b * D["blk_exp"], observed=D["blk_cnt"])
    return sample(m, args, target_accept=0.97)


# ============================================================ charts + text
def section_rate(D, idr):
    lam = flat(idr, "lam")
    phi = 1.0 / (flat(idr, "inv_phi") + 1e-6)
    p_any = 1 - (phi / (phi + lam)) ** phi            # P(>=1 outage on a full day)
    lo, hi = hdi(lam)
    plo, phi_ = hdi(p_any)
    raw = D["counts"].sum() / D["exposure"].sum()

    fig, axes = plt.subplots(1, 2, figsize=(10, 3.4), gridspec_kw={"width_ratios": [1.25, 1]})
    ax = axes[0]
    ax.hist(lam, bins=70, density=True, color=ACCENT_SOFT, edgecolor="none")
    ax.axvspan(lo, hi, color=ACCENT, alpha=0.12, lw=0)
    ax.axvline(np.median(lam), color=ACCENT, lw=2)
    ax.axvline(raw, color=INK, lw=1, ls="--")
    ax.text(np.median(lam), ax.get_ylim()[1] * 0.95, f"  median {np.median(lam):.2f}/day", color=ACCENT,
            va="top", fontsize=9)
    ax.text(raw, ax.get_ylim()[1] * 0.82, f"  simple average {raw:.2f} (dashed)", color=INK, va="top", fontsize=9)
    ax.set_title("Outages per day (shaded: 90% range)")
    ax.set_xlabel("outages per day")
    ax.set_yticks([])

    # model check: observed vs predicted distribution of outages per day
    rng = np.random.default_rng(1)
    full = D["exposure"] >= 0.9
    obs = Counter(D["counts"][full].tolist())
    ks = np.arange(0, max(4, max(obs) + 2))
    sims = []
    for i in rng.choice(len(lam), 2000):
        p = phi[i] / (phi[i] + lam[i])
        sims.append(rng.negative_binomial(phi[i], p, size=full.sum()))
    sims = np.array(sims)
    pred = np.array([(sims == k).sum(1) for k in ks]).T
    pm_, plo_, phi2 = pred.mean(0), np.percentile(pred, 5, 0), np.percentile(pred, 95, 0)
    ax = axes[1]
    ax.bar(ks, [obs.get(k, 0) for k in ks], color=INK, alpha=0.75, width=0.55, label="observed days")
    ax.errorbar(ks, pm_, yerr=[pm_ - plo_, phi2 - pm_], fmt="o", color=WARM, capsize=4, label="model predicts (90%)")
    ax.set_xticks(ks)
    ax.set_xlabel("outages on a day")
    ax.set_ylabel("number of days")
    ax.set_title("Model check vs real days")
    ax.legend(fontsize=8, loc="upper right")
    img = fig_to_img(fig, "Posterior of daily outage rate and model check")

    RESULTS["rate"] = {
        "per_day": rng3(lam), "per_month": rng3(30 * lam), "p_any_day": rng3(p_any),
        "simple_avg_per_day": r4(raw),
    }
    FINDINGS.append(f"About <b>{np.median(lam):.2f} outages a day</b> (90%: {lo:.2f}–{hi:.2f}); "
                    f"on a given day there is a <b>{100 * np.median(p_any):.0f}%</b> chance of at least one.")
    nums = [("Outage rate", f"{np.median(lam):.2f} / day", f"90%: {lo:.2f} – {hi:.2f}"),
            ("Per month (30 d)", f"≈ {30 * np.median(lam):.0f}", f"90%: {30 * lo:.0f} – {30 * hi:.0f}"),
            ("Chance of ≥1 outage on a day", f"{100 * np.median(p_any):.0f}%",
             f"90%: {100 * plo:.0f} – {100 * phi_:.0f}%")]
    text = (f"Over {D['exposure'].sum():.1f} monitored days with {D['counts'].sum()} outages, the rate is most likely "
            f"<b>{np.median(lam):.2f} outages/day</b>. Given the data, there is a 90% chance the true long-run rate is between "
            f"<b>{lo:.2f}</b> and <b>{hi:.2f}</b>. The range is wide because three weeks is still a short history. "
            f"The right panel checks whether the model reproduces real days with 0, 1, 2 or 3 outages: dots near the bars mean the fit is good.")
    spec = ("outages on day d ~ NegativeBinomial(mean = λ · monitored fraction of day d, dispersion φ)<br>"
            "λ ~ Gamma(1, 1) (prior mean 1/day), 1/φ ~ HalfNormal(1) (0 means plain Poisson).<br>"
            "NegativeBinomial instead of Poisson allows for 'clumpy' days (scheduled cuts often come several at once).")
    return img, nums, text, spec, {"lam": lam, "phi": phi}


def section_changepoint(D, idc):
    l1, l2 = flat(idc, "lam_before"), flat(idc, "lam_after")
    # recover the change day: P(tau | rates, data) per draw, then sample one tau per draw
    rng = np.random.default_rng(7)
    tau = np.empty(len(l1), dtype=int)
    for i in range(len(l1)):
        ll = cp_loglik(l1[i], l2[i], D)
        w = np.exp(ll - ll.max())
        tau[i] = 1 + rng.choice(len(w), p=w / w.sum())
    days = D["days"]
    p_up = float((l2 > l1).mean())
    bf = cp_bayes_factor(D)
    p_change = bf / (1 + bf)          # with 50/50 prior odds between "change" and "no change"
    strength = ("very strong" if bf >= 30 else "strong" if bf >= 10 else "moderate" if bf >= 3
                else "weak" if bf >= 1 else "against a change")
    ratio = l2 / l1
    tc = Counter(tau.tolist())
    mode_tau = max(tc, key=tc.get)

    fig, axes = plt.subplots(2, 1, figsize=(10, 5.2), sharex=True, gridspec_kw={"height_ratios": [1.6, 1]})
    ax = axes[0]
    x = mdates.date2num(days)
    ax.bar(x, D["counts"], color=MUTED, alpha=0.55, width=0.7, label="outages that day")
    # posterior mean rate per day + band
    idx = np.arange(len(days))
    rate = np.where(idx[None, :] < tau[:, None], l1[:, None], l2[:, None])
    ax.fill_between(x, np.percentile(rate, 5, 0), np.percentile(rate, 95, 0), color=ACCENT, alpha=0.15, lw=0,
                    step="mid", label="rate, 90% range")
    ax.step(x, np.median(rate, 0), where="mid", color=ACCENT, lw=2.2, label="rate (median)")
    ax.set_ylabel("outages / day")
    ax.set_title("Did the outage rate change? Daily outages and the estimated rate")
    ax.legend(fontsize=8, loc="upper left", ncol=3)
    ax = axes[1]
    probs = np.array([tc.get(i, 0) for i in range(len(days))]) / len(tau)
    ax.bar(x, probs, color=WARM, width=0.7)
    ax.set_ylabel("probability")
    ax.set_title("When did the change most likely start?")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=3))
    img = fig_to_img(fig, "Change-point analysis of the daily outage rate")

    b_lo, b_hi = hdi(l1)
    a_lo, a_hi = hdi(l2)
    r_lo, r_hi = np.percentile(ratio, [5, 95])   # equal-tailed: the ratio is very skewed
    t_lo, t_hi = np.percentile(tau, [5, 95]).astype(int)
    RESULTS["change"] = {
        "days": [d.isoformat() for d in days], "counts": D["counts"].tolist(),
        "exposure": [r4(e) for e in D["exposure"]],
        "rate_median": [r4(v) for v in np.median(rate, 0)],
        "rate_lo": [r4(v) for v in np.percentile(rate, 5, 0)],
        "rate_hi": [r4(v) for v in np.percentile(rate, 95, 0)],
        "bayes_factor": r4(bf), "p_change": r4(p_change), "strength": strength, "p_up": r4(p_up),
        "most_likely_day": days[mode_tau].isoformat(), "most_likely_day_prob": r4(tc[mode_tau] / len(tau)),
        "window_90": [days[t_lo].isoformat(), days[min(t_hi, len(days) - 1)].isoformat()],
        "before": rng3(l1), "after": rng3(l2),
        "ratio": {"median": r4(np.median(ratio)), "lo": r4(np.percentile(ratio, 5)), "hi": r4(np.percentile(ratio, 95))},
    }
    FINDINGS.append(f"Outages have <b>very likely become more frequent</b> ({strength} evidence, Bayes factor {bf:.0f}): "
                    f"about ×{np.median(ratio):.1f}, starting around {days[mode_tau].strftime('%d %b')}." if bf >= 3 else
                    f"No clear evidence that the outage rate changed (Bayes factor {bf:.1f}).")
    nums = [("Most likely change", days[mode_tau].strftime("%d %b"), f"{100 * tc[mode_tau] / len(tau):.0f}% of the probability"),
            ("Rate before → after", f"{np.median(l1):.2f} → {np.median(l2):.2f} /day",
             f"90%: {b_lo:.2f}–{b_hi:.2f} → {a_lo:.2f}–{a_hi:.2f}"),
            ("Evidence for a change", f"×{bf:.1f} ({strength})",
             f"P(change) ≈ {100 * p_change:.0f}% from 50/50 odds"),
            ("How much more frequent", f"×{np.median(ratio):.1f}", f"90%: ×{r_lo:.1f} – ×{r_hi:.1f}")]
    text = (f"The model assumes there was one day when the rate switched, and asks which day that most likely was and how big the switch was. "
            f"Compared with a constant-rate model, the data favour a change by a factor of <b>{bf:.1f}</b> (a Bayes factor; {strength} evidence). "
            f"Starting from 50/50, that gives a <b>{100 * p_change:.0f}%</b> probability that the rate really changed. If it did, the most likely "
            f"start is around <b>{days[mode_tau].strftime('%d %b')}</b>, and outages are about <b>×{np.median(ratio):.1f}</b> as frequent as before. "
            f"Treat the date as approximate: the lower panel shows how spread out it is. "
            f"The Bayes factor already allows for luck, but it depends on the 'exactly one change' assumption and on the priors, and "
            f"three weeks is short. A seasonal or schedule shift would look the same. Re-check this as more data comes in.")
    spec = ("τ ~ DiscreteUniform(day 1 … day N−1); λ_before, λ_after ~ Gamma(1, 1)<br>"
            "outages on day d ~ Poisson((d &lt; τ ? λ_before : λ_after) · monitored fraction)<br>"
            "τ is summed out exactly in the likelihood (NUTS samples the rates); P(τ) is then recovered for every draw.")
    return img, nums, text, spec, {"l2": l2}


def section_duration(D, idd):
    mu, sg = flat(idd, "mu"), flat(idd, "sigma")
    from scipy.stats import norm
    dur = np.sort(D["durations"])
    ts = np.logspace(np.log10(1), np.log10(600), 200)
    surv = 1 - norm.cdf((np.log(ts)[None, :] - mu[:, None]) / sg[:, None])

    fig, ax = plt.subplots(figsize=(10, 3.8))
    ax.fill_between(ts, np.percentile(surv, 5, 0), np.percentile(surv, 95, 0), color=ACCENT, alpha=0.15, lw=0,
                    label="model, 90% range")
    ax.plot(ts, np.median(surv, 0), color=ACCENT, lw=2.2, label="model (median)")
    emp = (len(dur) - np.arange(len(dur)) - 0.5) / len(dur)   # plotting positions
    ax.plot(dur, emp, "o", color=INK, ms=5, alpha=0.8, label="actual outages")
    for t in (30, 60, 120):
        ax.axvline(t, color=MUTED, lw=0.8, ls=":")
    ax.set_xscale("log")
    ax.set_xticks([1, 2, 5, 10, 15, 30, 60, 120, 240, 600])
    ax.set_xticklabels(["1m", "2m", "5m", "10m", "15m", "30m", "1h", "2h", "4h", "10h"])
    ax.set_ylim(0, 1.02)
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    ax.set_xlabel("outage length t")
    ax.set_ylabel("P(outage lasts longer than t)")
    ax.set_title("How long do outages last? Chance an outage lasts longer than t")
    ax.legend(fontsize=8, loc="lower left")
    img = fig_to_img(fig, "Duration exceedance curve")

    def exceed(t):
        p = 1 - norm.cdf((math.log(t) - mu) / sg)
        lo, hi = hdi(p)
        return np.median(p), lo, hi

    med = np.exp(mu)
    m_lo, m_hi = hdi(med)
    e30, e60, e120 = exceed(30), exceed(60), exceed(120)
    nums = [("Typical (median) outage", fmt_min(np.median(med)), f"90%: {fmt_min(m_lo)} – {fmt_min(m_hi)}"),
            ("P(lasts > 30 min)", f"{100 * e30[0]:.0f}%", f"90%: {100 * e30[1]:.0f} – {100 * e30[2]:.0f}%"),
            ("P(lasts > 1 h)", f"{100 * e60[0]:.1f}%", f"90%: {100 * e60[1]:.1f} – {100 * e60[2]:.1f}%"),
            ("P(lasts > 2 h)", f"{100 * e120[0]:.1f}%", f"90%: {100 * e120[1]:.1f} – {100 * e120[2]:.1f}%")]
    longest = dur.max()
    # how surprising is the longest outage? P(at least one of n outages >= longest), per posterior draw
    p_long = 1 - norm.cdf((math.log(longest) - mu) / sg)
    p_seen = float(np.mean(1 - (1 - p_long) ** len(dur)))
    grid = np.logspace(0, math.log10(600), 61)          # 1 min .. 10 h
    sg_ = 1 - norm.cdf((np.log(grid)[None, :] - mu[:, None]) / sg[:, None])
    RESULTS["duration"] = {
        "t_min": [r4(t) for t in grid],
        "p_longer_median": [r4(v) for v in np.median(sg_, 0)],
        "p_longer_lo": [r4(v) for v in np.percentile(sg_, 5, 0)],
        "p_longer_hi": [r4(v) for v in np.percentile(sg_, 95, 0)],
        "observed": [{"min": r4(d_), "p_longer": r4(p_)} for d_, p_ in zip(dur, emp)],
        "typical_min": rng3(med),
        "p_over_30": {"median": r4(e30[0]), "lo": r4(e30[1]), "hi": r4(e30[2])},
        "p_over_60": {"median": r4(e60[0]), "lo": r4(e60[1]), "hi": r4(e60[2])},
        "p_over_120": {"median": r4(e120[0]), "lo": r4(e120[1]), "hi": r4(e120[2])},
        "longest_min": r4(longest), "p_seeing_longest": r4(p_seen),
    }
    FINDINGS.append(f"A typical outage lasts <b>{fmt_min(np.median(med))}</b>; about <b>{100 * e30[0]:.0f}%</b> last over 30 min."
                    + (f" The longest ({fmt_min(longest)}) is unusually long for the model, so it was probably a different kind of event."
                       if p_seen < 0.1 else ""))
    text = (f"A log-normal curve fits outage lengths well: most are short, and a few are very long. A typical outage lasts about "
            f"<b>{fmt_min(np.median(med))}</b>. Roughly <b>1 in {max(1, round(1 / max(e60[0], 1e-9)))}</b> outages should be expected to last over an hour. "
            f"The longest so far (<b>{fmt_min(longest)}</b>) is more extreme than the curve expects: among {len(dur)} outages the model "
            f"gives only a <b>{100 * p_seen:.0f}%</b> chance of seeing one that long. That suggests it was a different <i>kind</i> of outage "
            f"(e.g. a fault rather than a scheduled cut), so the 1 h / 2 h figures are probably <b>too optimistic</b>. The tail rests on very "
            f"few long outages and will move as data comes in.")
    spec = ("duration (minutes) ~ LogNormal(μ, σ); μ ~ Normal(log 10, 1.5), σ ~ HalfNormal(1.5)<br>"
            "P(D &gt; t) = 1 − Φ((log t − μ)/σ), computed for every posterior draw.")
    return img, nums, text, spec, {"mu": mu, "sigma": sg}


def section_timeofday(D, idt):
    lam = flat(idt, "lam_block")                # outages starting per day in each block
    p_block = 1 - np.exp(-lam)                  # P(an outage starts in this block on a given day)
    best = Counter(np.argmax(lam, axis=1).tolist())
    raw = D["blk_cnt"] / np.maximum(D["blk_exp"], 1e-9)
    raw_p = 1 - np.exp(-raw)

    fig, axes = plt.subplots(1, 2, figsize=(10, 3.6), gridspec_kw={"width_ratios": [1.35, 1]})
    ax = axes[0]
    x = np.arange(len(BLOCKS))
    med = np.median(p_block, 0)
    lo = np.array([hdi(p_block[:, i])[0] for i in x])
    hi = np.array([hdi(p_block[:, i])[1] for i in x])
    ax.bar(x, med, color=ACCENT_SOFT, width=0.6, label="model (partial pooling)")
    ax.errorbar(x, med, yerr=[med - lo, hi - med], fmt="none", color=ACCENT, capsize=5, lw=1.5)
    ax.plot(x, raw_p, "D", color=INK, ms=5, label="raw rate (no pooling)")
    for i in x:
        ax.text(i, 0.02, f"n={D['blk_cnt'][i]}", ha="center", fontsize=8, color=INK)
    ax.set_xticks(x)
    ax.set_xticklabels(BLOCKS)
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    ax.set_xlabel("time of day (IST)")
    ax.set_ylabel("chance an outage starts")
    ax.set_title("Chance an outage starts, per day (90% range)")
    ax.set_ylim(0, 1.12)
    ax.legend(fontsize=8, loc="upper right", bbox_to_anchor=(1, 1.0), ncol=1)

    ax = axes[1]
    hc = Counter(D["hours"])
    ax.bar(range(24), [hc.get(h, 0) for h in range(24)], color=WARM, width=0.8)
    ax.set_xticks(range(0, 24, 3))
    ax.set_xticklabels([f"{h:02d}" for h in range(0, 24, 3)])
    ax.set_xlabel("hour outage started (IST)")
    ax.set_ylabel("outages")
    ax.set_title("Raw start hours")
    ax.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    img = fig_to_img(fig, "Time-of-day risk")

    order = np.argsort(-med)
    top = order[0]
    top3 = sorted(order[:3].tolist())
    RESULTS["time_of_day"] = {
        "blocks": BLOCKS, "counts": D["blk_cnt"].tolist(), "monitored_days": [r4(v) for v in D["blk_exp"]],
        "p_median": [r4(v) for v in med], "p_lo": [r4(v) for v in lo], "p_hi": [r4(v) for v in hi],
        "p_raw": [r4(v) for v in raw_p],
        "riskiest": int(top), "p_riskiest_is_top": r4(best.get(int(top), 0) / len(lam)),
        "quietest": int(order[-1]), "top3": top3,
    }
    FINDINGS.append(f"Outages cluster in {', '.join(f'<b>{BLOCKS[i]}</b>' for i in top3)} IST"
                    + (" and almost never start at night, which looks like a schedule." if {0, 5}.isdisjoint(top3) else "."))
    nums = [(f"Riskiest block {BLOCKS[top]}", f"{100 * med[top]:.0f}% / day", f"90%: {100 * lo[top]:.0f} – {100 * hi[top]:.0f}%"),
            ("P(it really is the riskiest)", f"{100 * best.get(int(top), 0) / len(lam):.0f}%", "among the 6 blocks"),
            (f"Quietest block {BLOCKS[order[-1]]}", f"{100 * med[order[-1]]:.0f}% / day",
             f"90%: {100 * lo[order[-1]]:.0f} – {100 * hi[order[-1]]:.0f}%")]
    top_h = [h for h, _ in hc.most_common(3)]
    text = (f"Outages are <b>not</b> spread evenly over the day. Start times cluster around "
            f"<b>{', '.join(f'{h:02d}:00' for h in sorted(top_h))}</b>, which looks like scheduled cuts. On a given day, the chance that an "
            f"outage starts in {BLOCKS[top]} is about <b>{100 * med[top]:.0f}%</b>. The model uses <i>partial pooling</i> (the "
            f"principled form of the Bayesian average): blocks with few outages are pulled slightly toward the overall average instead "
            f"of being taken at face value, so the bars sit a little closer together than the raw ◆ marks. Hour-by-hour (right panel) is "
            f"shown only as raw counts; 20 outages is too few to model 24 separate hours.")
    spec = ("outages starting in block b ~ Poisson(λ_b · monitored days in block b)<br>"
            "log λ_b = log_mean + spread · z_b; z_b ~ Normal(0, 1); log_mean ~ Normal(log(1/6), 1); spread ~ HalfNormal(1)<br>"
            "P(outage starts in block on a day) = 1 − exp(−λ_b).")
    return img, nums, text, spec


def section_forecast(rate, cp, dur, args):
    rng = np.random.default_rng(args.seed)
    lam, phi = rate["lam"], rate["phi"]
    mu, sg = dur["mu"], dur["sigma"]
    l2 = cp["l2"]
    S = 6000
    H = 30

    def simulate(kind):
        n_out, minutes = np.empty(S, dtype=int), np.empty(S)
        for s in range(S):
            if kind == "overall":
                i = rng.integers(len(lam))
                a = phi[i] * H
                n = rng.negative_binomial(a, a / (a + lam[i] * H))
            else:
                n = rng.poisson(l2[rng.integers(len(l2))] * H)
            j = rng.integers(len(mu))
            n_out[s] = n
            minutes[s] = rng.lognormal(mu[j], sg[j], size=n).sum() if n else 0.0
        return n_out, minutes / 60

    n_a, h_a = simulate("overall")
    n_b, h_b = simulate("recent")

    fig, axes = plt.subplots(1, 2, figsize=(10, 3.5))
    ax = axes[0]
    top = int(np.percentile(np.concatenate([n_a, n_b]), 99.5)) + 1
    bins = np.arange(0, top + 3, 2) - 0.5
    ax.hist(n_a, bins=bins, density=True, color=ACCENT, alpha=0.45, label="if the overall rate holds")
    ax.hist(n_b, bins=bins, density=True, color=WARM, alpha=0.45, label="if the recent rate continues")
    ax.set_xlabel("outages in the next 30 days")
    ax.set_yticks([])
    ax.set_title("Next 30 days: how many outages?")
    ax.legend(fontsize=8)
    ax = axes[1]
    topm = np.percentile(np.concatenate([h_a, h_b]), 99)
    mb = np.linspace(0, topm, 50)
    ax.hist(h_a, bins=mb, density=True, color=ACCENT, alpha=0.45, label="overall rate")
    ax.hist(h_b, bins=mb, density=True, color=WARM, alpha=0.45, label="recent rate")
    ax.set_xlabel("total hours without power in the next 30 days")
    ax.set_yticks([])
    ax.set_title("Next 30 days: how many hours off?")
    ax.legend(fontsize=8)
    img = fig_to_img(fig, "30 day forecast")

    def rng_txt(x, unit=""):
        lo, hi = np.percentile(x, [5, 95])
        return f"{np.median(x):.0f}{unit}", f"90%: {lo:.0f} – {hi:.0f}{unit}"

    def rng_h(x):
        lo, hi = np.percentile(x, [5, 95])
        return f"{np.median(x):.1f} h", f"90%: {lo:.1f} – {hi:.1f} h"

    FINDINGS.append(f"Next 30 days: about <b>{np.median(n_a):.0f}–{np.median(n_b):.0f} outages</b> and "
                    f"<b>{np.median(h_a):.0f}–{np.median(h_b):.0f} hours</b> without power (overall vs recent rate).")
    nums = [("Outages (overall rate)", *rng_txt(n_a)),
            ("Outages (recent rate)", *rng_txt(n_b)),
            ("Hours off (overall rate)", *rng_h(h_a)),
            ("Hours off (recent rate)", *rng_h(h_b))]
    text = ("These forecasts combine everything above: uncertainty about the rate, how clumpy the days are, and how long each outage lasts. "
            "Two scenarios are shown because the change-point model suggests the rate has recently gone up. "
            "The <span style='color:#2f6fd6'><b>blue</b></span> scenario assumes the long-run average holds, and the "
            "<span style='color:#d9822b'><b>orange</b></span> one assumes the recent rate continues. The hours-off forecast has a long right tail: "
            "a single multi-hour outage (like the 4.5 h one) can dominate a month.")
    spec = ("For each of 6,000 simulations: draw a rate (and dispersion) from the posterior, draw the number of outages in 30 days, "
            "then draw a duration for each outage from the duration model's posterior and add them up.")
    return img, nums, text, spec


# ============================================================ HTML
CSS = """
:root{--ink:#1f2933;--muted:#6b7785;--line:#e4e7eb;--bg:#f6f7f9;--card:#fff;--accent:#2f6fd6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding:28px max(4vw,16px) 60px}
.scroll{overflow-x:auto}
h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:0 0 2px}
.sub{color:var(--muted);font-size:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:18px 0}
.q{color:var(--muted);font-size:14px;margin-bottom:10px}
img{width:100%;height:auto;display:block;margin:8px 0 12px}
.nums{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin:6px 0 12px}
.num{border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.num .l{font-size:12px;color:var(--muted)}.num .v{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
.num .r{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.badge{display:inline-block;font-size:12px;font-weight:600;padding:2px 9px;border-radius:999px;margin-left:8px;vertical-align:middle}
.b-good{background:#e3f4ea;color:#1f6b41}.b-ok{background:#fdf0dc;color:#94560f}.b-weak{background:#fbe4e4;color:#9b2c2c}
details{margin-top:6px;font-size:13px;color:var(--muted)}summary{cursor:pointer}
table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-weight:600}
.ok{color:#1f6b41;font-weight:600}.bad{color:#9b2c2c;font-weight:600}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px 18px;font-size:14px}
.kv b{display:block;font-size:18px}
ul{margin:6px 0;padding-left:20px}
"""


def render_section(title, question, badge, img, nums, text, spec):
    cls, label = badge
    cards = "".join(f'<div class="num"><div class="l">{html.escape(l)}</div><div class="v">{html.escape(v)}</div>'
                    f'<div class="r">{html.escape(r)}</div></div>' for l, v, r in nums)
    return (f'<section class="card"><h2>{title}<span class="badge {cls}">{label}</span></h2>'
            f'<div class="q">{question}</div>{img}<div class="nums">{cards}</div><p>{text}</p>'
            f'<details><summary>Model details</summary><p>{spec}</p></details></section>')


def build_html(D, sections, diags, elapsed, args):
    tz = D["tz"]
    since = datetime.fromtimestamp(D["epoch"], tz).strftime("%d %b %Y %H:%M")
    gen = datetime.fromtimestamp(D["now"], tz).strftime("%d %b %Y %H:%M")
    v = D["verif"]
    d = D["durations"]
    diag_html = "".join(
        f"<tr><td>{m}</td><td>{html.escape(p)}</td><td>{r:.3f}</td><td>{e}</td>"
        f"<td class='{'ok' if ok else 'bad'}'>{'OK' if ok else 'check'}</td></tr>" for m, p, r, e, ok in diags)
    all_ok = all(x[-1] for x in diags)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bayesian outage analysis</title><style>{CSS}</style></head><body><main>
<h1>Power outages: Bayesian analysis</h1>
<div class="sub">Offline report from scripts/bayes_report.py · generated {gen} IST · not part of the live dashboard</div>

<section class="card"><h2>Key findings</h2><ul>{''.join(f"<li>{f}</li>" for f in FINDINGS)}</ul></section>

<section class="card"><h2>Data used</h2>
<div class="kv" style="margin-top:10px">
<div>Monitoring since<b>{since}</b></div>
<div>Monitored time<b>{D['exposure'].sum():.1f} days</b></div>
<div>Outages counted<b>{D['n_events']}</b></div>
<div>Verified<b>{v.get('confirmed', 0)} confirmed · {v.get('unverified', 0)} unverified</b></div>
<div>Excluded<b>{D['excluded']} (false positive / network)</b></div>
<div>Durations<b>{d.min():.1f} min – {fmt_min(d.max())}</b></div>
</div>
<details open><summary>How to read this report</summary><ul>
<li>Each result is a <b>range of plausible values</b> given the data, not a single number. The "90%" ranges are
<i>credible intervals</i>: given the data and the model, there is a 90% chance the true value lies inside.</li>
<li>Narrow range = the data pins it down. Wide range = we do not know yet; more data will narrow it.</li>
<li>Badges: <span class="badge b-good">reliable now</span> <span class="badge b-ok">indicative</span>
<span class="badge b-weak">too little data</span>, based on how much data each question needs.</li>
</ul></details></section>

{''.join(sections)}

<section class="card"><h2>Sampler diagnostics<span class="badge {'b-good' if all_ok else 'b-weak'}">{'all converged' if all_ok else 'some need a look'}</span></h2>
<div class="q">R-hat ≤ 1.01 and effective sample size ≥ 400 mean the MCMC chains agree, so the numbers above can be trusted
as a summary of each model. Sampling took {elapsed:.0f} s (4 chains × {args.draws} draws).</div>
<div class="scroll"><table><tr><th>Model</th><th>Parameter</th><th>R-hat</th><th>ESS (bulk)</th><th></th></tr>{diag_html}</table></div></section>

<section class="card"><h2>Caveats</h2><ul>
<li><b>Short history.</b> About three weeks of data. Every range here will tighten noticeably by 60–90 days. Re-run monthly.</li>
<li><b>Detector-dependent.</b> Most outages are unverified detector events, so the analysis is only as good as the detection.</li>
<li><b>Not used: weekday effects.</b> About 3 of each weekday so far is too few to say anything about weekdays.</li>
<li><b>Scheduled cuts.</b> If outages follow a utility schedule, the "random events" assumption is a simplification. The
time-of-day section is where that structure shows.</li>
</ul></section>
</main></body></html>"""


# ============================================================ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "reports" / "bayes_report.html"))
    ap.add_argument("--draws", type=int, default=2000)
    ap.add_argument("--tune", type=int, default=1500)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--quick", action="store_true", help="500 draws / 500 tune (testing)")
    ap.add_argument("--json", default=None,
                    help="dashboard results file (default: bayes_results.json next to the database)")
    ap.add_argument("--no-json", action="store_true", help="only write the HTML report")
    args = ap.parse_args()
    if args.quick:
        args.draws, args.tune = 500, 500

    import logging
    logging.getLogger("pymc").setLevel(logging.ERROR)

    cfg = config_mod.load_config()
    D = load_data(cfg, time.time())
    print(f"data: {D['exposure'].sum():.1f} monitored days, {D['n_events']} outages, {len(D['durations'])} durations")

    t0 = time.time()
    print("sampling: rate …", flush=True)
    idr = model_rate(D, args)
    print("sampling: change-point …", flush=True)
    idc = model_changepoint(D, args)
    print("sampling: duration …", flush=True)
    idd = model_duration(D, args)
    print("sampling: time of day …", flush=True)
    idt = model_timeofday(D, args)
    elapsed = time.time() - t0

    img, nums, text, spec, rate = section_rate(D, idr)
    s1 = render_section("1 · How often do outages happen?", "Long-run outage rate, allowing for clumpy days.",
                        ("b-good", "reliable now"), img, nums, text, spec)
    img, nums, text, spec, cp = section_changepoint(D, idc)
    s2 = render_section("2 · Have outages become more frequent?", "One change-point model over the daily history.",
                        ("b-ok", "indicative"), img, nums, text, spec)
    img, nums, text, spec, dur = section_duration(D, idd)
    s3 = render_section("3 · How long do outages last?", "Log-normal duration model.",
                        ("b-ok", "typical: reliable · tail: indicative"), img, nums, text, spec)
    img, nums, text, spec = section_timeofday(D, idt)
    s4 = render_section("4 · When during the day do outages start?", "Hierarchical model over six 4-hour blocks.",
                        ("b-ok", "indicative"), img, nums, text, spec)
    img, nums, text, spec = section_forecast(rate, cp, dur, args)
    s5 = render_section("5 · What to expect in the next 30 days", "Posterior predictive simulation.",
                        ("b-ok", "indicative"), img, nums, text, spec)

    diags = (diag_rows(idr, ["lam", "inv_phi"], "Rate") + diag_rows(idc, ["lam_before", "lam_after"], "Change-point")
             + diag_rows(idd, ["mu", "sigma"], "Duration") + diag_rows(idt, ["lam_block"], "Time of day"))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_html(D, [s1, s2, s3, s4, s5], diags, elapsed, args), encoding="utf-8")
    bad = [d for d in diags if not d[-1]]
    if not args.no_json:
        RESULTS.update({
            "version": JSON_VERSION, "generated_utc": time.time(), "elapsed_s": round(elapsed, 1),
            "data": {"monitoring_since_utc": D["epoch"], "monitored_days": r4(D["exposure"].sum()),
                     "outages": D["n_events"], "confirmed": D["verif"].get("confirmed", 0),
                     "unverified": D["verif"].get("unverified", 0)},
            "diagnostics_ok": not bad, "draws": args.draws, "chains": 4,
        })
        jpath = Path(args.json) if args.json else cfg.db_path.parent / "bayes_results.json"
        tmp = jpath.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(RESULTS, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, jpath)            # atomic: the dashboard never sees a half-written file
        print(f"wrote {jpath} ({jpath.stat().st_size / 1024:.0f} KB)")
    print(f"wrote {out} ({out.stat().st_size / 1024:.0f} KB) in {time.time() - t0:.0f} s; "
          f"diagnostics: {'all OK' if not bad else f'{len(bad)} need a look: ' + ', '.join(b[1] for b in bad)}")


if __name__ == "__main__":
    main()
