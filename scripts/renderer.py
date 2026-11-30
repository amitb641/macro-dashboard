#!/usr/bin/env python3
"""
Agent 4 — RENDERER  (renderer.py)
Reads raw_data.json + analysis.json.
Patches index.html: chart arrays, KPIs, tab commentary.
No LLM. Output: index.html (updated in-place).
"""

import os, re, json, datetime, math, sys
from pathlib import Path


ROOT      = Path(__file__).parent.parent
HTML_FILE = ROOT / 'index.html'
RAW_FILE  = ROOT / 'data' / 'raw_data.json'
SIG_FILE  = ROOT / 'data' / 'signals.json'
ANA_FILE  = ROOT / 'data' / 'analysis.json'
OVR_FILE  = ROOT / 'data' / 'overrides.json'
VAL_FILE  = ROOT / 'data' / 'validation_report.json'
BANK_FILE = ROOT / 'data' / 'bank_earnings.json'

applied  = []
errors   = []
warnings = []

START_YEAR = 1990   # all annual/historical charts start from this year

# Single source of truth for the rolling-monthly trend window. Every chart
# that shows a "last N months" view (CPI, PCE, U-3, Wage, Saving, Sentiment,
# Housing, NFP-vs-ADP) rebuilds N entries from this constant. Bumping it
# auto-updates the panel titles too via _patch_trend_window_titles.
# Does NOT affect: NFP_BLS_MOM (24mo by design), shock-tracker windows
# (different methodology), Sahm Rule trailing 12-month low (Fed's rule).
MONTHLY_TREND_WINDOW = 13


# ── CHART HISTORY HELPERS ─────────────────────────────────────────────

def _annual_avg(monthly_series, start_year=START_YEAR):
    """Compute annual averages from monthly data (newest-first). Returns (labels, values)."""
    if not monthly_series or len(monthly_series) < 12:
        return [], []
    by_yr = {}
    for obs in monthly_series:
        yr = int(obs['date'][:4])
        if yr >= start_year:
            by_yr.setdefault(yr, []).append(obs['value'])
    today = datetime.date.today()
    labels, values = [], []
    for yr in sorted(by_yr):
        # Skip current year (partial) — monthly charts show current data
        if yr == today.year:
            continue
        # Require at least 6 months of data for a valid annual average
        if len(by_yr[yr]) >= 6:
            labels.append(str(yr))
            values.append(round(sum(by_yr[yr]) / len(by_yr[yr]), 1))
    return labels, values


def _dec_yoy(monthly_series, start_year=START_YEAR):
    """Compute Dec-to-Dec YoY% from monthly index data. Returns (labels, values)."""
    if not monthly_series or len(monthly_series) < 24:
        return [], []
    by_ym = {}
    for obs in monthly_series:
        yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
        by_ym[(yr, mo)] = obs['value']
    labels, values = [], []
    today = datetime.date.today()
    for yr in sorted(set(y for y, m in by_ym if y >= start_year and y < today.year)):
        cur = by_ym.get((yr, 12))
        prev = by_ym.get((yr - 1, 12))
        if cur is not None and prev is not None and prev != 0:
            labels.append(str(yr))
            values.append(round((cur - prev) / prev * 100, 1))
    return labels, values


def _latest_yoy(monthly_series):
    """Compute latest-month YoY% from monthly index data.
    Matches by calendar month 12 months prior (not by index position),
    so gaps in monthly data (e.g. gov't shutdown) don't shift the comparison.
    """
    if not monthly_series or len(monthly_series) < 13:
        return None, None
    latest = monthly_series[0]
    v0 = latest['value']
    d0 = datetime.datetime.strptime(latest['date'], '%Y-%m-%d')
    # Find the observation from exactly 12 months ago
    target_yr = d0.year - 1
    target_mo = d0.month
    v12 = None
    for obs in monthly_series:
        od = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
        if od.year == target_yr and od.month == target_mo:
            v12 = obs['value']
            break
    if v12 is None or v12 == 0:
        return None, None
    yoy = round((v0 - v12) / v12 * 100, 1)
    lbl = d0.strftime("%b'%y")
    return lbl, yoy


def _monthly_yoy_series(monthly_series, n_months=None):
    """Compute YoY% for the last n_months from monthly index data (newest-first).
    Returns (labels, values) where labels are "Mon'YY" strings.
    Default = MONTHLY_TREND_WINDOW — gives a full year-over-year visual span
    (latest plus same month a year ago) on the rolling trend charts."""
    if n_months is None:
        n_months = MONTHLY_TREND_WINDOW
    if not monthly_series or len(monthly_series) < 13 + n_months:
        return [], []
    # Build date→value lookup
    by_ym = {}
    for obs in monthly_series:
        yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
        by_ym[(yr, mo)] = obs['value']
    # Compute YoY for most recent n_months (series is newest-first)
    labels, values = [], []
    for i in range(n_months):
        obs = monthly_series[i]
        d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
        yr_ago_val = by_ym.get((d.year - 1, d.month))
        if yr_ago_val and yr_ago_val != 0:
            yoy = round((obs['value'] - yr_ago_val) / yr_ago_val * 100, 1)
            labels.append(d.strftime("%b'%y"))
            values.append(yoy)
    # Reverse to oldest-first for chart display
    labels.reverse()
    values.reverse()
    return labels, values


def _monthly_avg_by_month(weekly_series, n_months=None, include_mtd=False):
    """Compute monthly averages from weekly data (newest-first).
    Returns (labels, avg_values) for the last n_months complete months.
    Default n_months = MONTHLY_TREND_WINDOW.

    include_mtd=True appends the current (partial) month as a
    month-to-date average labelled "Nov'26 MTD", so a chart ends on the same
    month as the KPI tile that reads the latest weekly print."""
    if n_months is None:
        n_months = MONTHLY_TREND_WINDOW
    if not weekly_series:
        return [], []
    from collections import defaultdict
    by_ym = defaultdict(list)
    for obs in weekly_series:
        yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
        by_ym[(yr, mo)].append(obs['value'])
    # Sort by date, take last n_months+1 (skip current partial month)
    today = datetime.date.today()
    sorted_ym = sorted(by_ym.keys())
    # Exclude current month (may be partial)
    sorted_ym = [(y, m) for y, m in sorted_ym if (y, m) < (today.year, today.month)]
    cur = by_ym.get((today.year, today.month))
    # Keep the window at n_months total: the MTD point replaces the oldest month.
    n_full = n_months - 1 if (include_mtd and cur) else n_months
    recent = sorted_ym[-n_full:] if len(sorted_ym) >= n_full else sorted_ym
    labels, values = [], []
    for yr, mo in recent:
        d = datetime.date(yr, mo, 1)
        avg = round(sum(by_ym[(yr, mo)]) / len(by_ym[(yr, mo)]), 2)
        labels.append(d.strftime("%b'%y"))
        values.append(avg)
    if include_mtd and cur:
        labels.append(datetime.date(today.year, today.month, 1).strftime("%b'%y") + ' MTD')
        values.append(round(sum(cur) / len(cur), 2))
    return labels, values


def _annual_from_freq(annual_series, start_year=START_YEAR, precision=1, scale=1):
    """Extract annual data from FRED freq='a' series. Returns (labels, values)."""
    if not annual_series:
        return [], []
    labels, values = [], []
    today = datetime.date.today()
    for obs in sorted(annual_series, key=lambda x: x['date']):
        yr = int(obs['date'][:4])
        if yr >= start_year and yr < today.year:
            labels.append(str(yr))
            values.append(round(obs['value'] * scale, precision))
    return labels, values


def _annual_avg_from_monthly(monthly_series, start_year=START_YEAR, precision=1, scale=1):
    """Aggregate a monthly FRED series to annual averages. Returns (labels, values).
    Used when FRED's freq='a' aggregation is unreliable (e.g. BAML OAS series)."""
    if not monthly_series:
        return [], []
    today = datetime.date.today()
    by_year = {}
    for obs in monthly_series:
        yr = int(obs['date'][:4])
        if yr >= start_year and yr < today.year:
            by_year.setdefault(yr, []).append(obs['value'])
    labels, values = [], []
    for yr in sorted(by_year):
        avg = sum(by_year[yr]) / len(by_year[yr])
        labels.append(str(yr))
        values.append(round(avg * scale, precision))
    return labels, values


def _inject_const(html, var_name, obj):
    """Replace const VAR_NAME = {...}; in HTML with new data."""
    new_json = json.dumps(obj, separators=(', ', ':'))
    # Match from 'const VAR_NAME = {' to next '};'
    pattern = rf'const {var_name}\s*=\s*\{{[\s\S]*?\}};'
    new_decl = f'const {var_name} = {new_json};'
    # Use lambda to avoid regex interpreting \u escapes in replacement
    new_html, n = re.subn(pattern, lambda m: new_decl, html, count=1)
    if n:
        pts = len(obj.get('labels', []))
        applied.append(f'{var_name} rebuilt ({pts} pts from {START_YEAR})')
        return new_html
    else:
        warnings.append(f'_inject_const: {var_name} not matched')
        return html


def _month_lbl(date_str):
    """Convert 'YYYY-MM-DD' to "Feb'26" style label."""
    return datetime.datetime.strptime(date_str, '%Y-%m-%d').strftime("%b'%y")


def _patch_trend_window_titles(html):
    """Roll panel titles + JS comments to match MONTHLY_TREND_WINDOW.
    Single source of truth: bumping MONTHLY_TREND_WINDOW automatically updates
    every chart's title text on the next render. Patterns are explicit per
    panel to avoid clobbering legitimate non-chart-window references like the
    Sahm Rule's 'trailing 12-month low' or the NY Fed's '12-month-ahead'
    recession probability."""
    n = MONTHLY_TREND_WINDOW
    # Panel titles using "X-Month Trend"
    for prefix in [r'Monthly Unemployment Rate — ',
                   r'Monthly CPI — Headline vs Core YoY % \(',
                   r'Monthly Wage Growth — Nominal vs Real YoY % \(']:
        html = re.sub(rf'({prefix})\d+(-Month Trend)',
                      lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    # Housing — "(X-Month)" w/o "Trend"
    html = re.sub(r'(Monthly Housing Trend — Case-Shiller YoY % &amp; 30yr Mortgage Rate \()\d+(-Month\))',
                  lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    # "Last X Months" panel titles (Saving Rate, Consumer Sentiment)
    for prefix in [r'Personal Saving Rate — Last ',
                   r'Consumer Sentiment — Last ']:
        html = re.sub(rf'({prefix})\d+( Months)',
                      lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    # PCE panel-sub: "Last X months · BEA · Fed's preferred..."
    html = re.sub(r'(panel-sub">Last )\d+( months · BEA · Fed)',
                  lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    # JS comments
    html = re.sub(r'(// Saving rate — monthly \(last )\d+( months, bar chart\))',
                  lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    html = re.sub(r'(// UMich Consumer Sentiment — monthly \(last )\d+( months, bar chart\))',
                  lambda m: f'{m.group(1)}{n}{m.group(2)}', html)
    return html


def rebuild_charts(html, data):
    """Rebuild all chart arrays from collected historical data (from START_YEAR)."""
    today = datetime.date.today()
    # Roll panel titles to match the current trend window first — so titles
    # and rebuilt data consts can never disagree.
    html = _patch_trend_window_titles(html)

    # ── U_ANNUAL (annual averages only — monthly shown in U_MONTHLY) ──
    unrate = data.get('unrate', [])
    if len(unrate) >= 60:
        labels, values = _annual_avg(unrate)
        if labels:
            html = _inject_const(html, 'U_ANNUAL', {'labels': labels, 'data': values})

    # ── CPI_ANNUAL (Dec-to-Dec only — monthly shown in CPI_MONTHLY) ───
    # Prefer vintage-pinned series for the historical annual aggregate; the
    # current-period monthly/YoY values elsewhere continue to read live data.
    cpi_all = data.get('cpi_all_pinned') or data.get('cpi_all', [])
    if len(cpi_all) >= 60:
        labels, values = _dec_yoy(cpi_all)
        # Compute 3-month moving average of monthly YoY rates
        avg3m = []
        if len(cpi_all) >= 15:
            # cpi_all is newest-first; compute monthly YoY for recent months
            # Build date→value lookup for year-ago matching (handles data gaps)
            _cpi_by_ym = {}
            for obs in cpi_all:
                _d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
                _cpi_by_ym[(_d.year, _d.month)] = obs['value']
            monthly_yoy = []
            for i in range(min(len(cpi_all), 36)):
                cur_v = cpi_all[i]['value']
                _d = datetime.datetime.strptime(cpi_all[i]['date'], '%Y-%m-%d')
                yr_ago = _cpi_by_ym.get((_d.year - 1, _d.month))
                if yr_ago and yr_ago != 0:
                    monthly_yoy.append(round((cur_v - yr_ago) / yr_ago * 100, 2))
                else:
                    monthly_yoy.append(None)
            # 3M avg of the 3 most recent monthly YoY rates
            valid = [v for v in monthly_yoy[:3] if v is not None]
            if valid:
                avg3m = [round(sum(valid) / len(valid), 1)]
        if labels:
            html = _inject_const(html, 'CPI_ANNUAL', {
                'labels': labels, 'data': values,
                'avg3m': avg3m[0] if avg3m else None})

    # ── PCE_ANNUAL ────────────────────────────────────────────────────
    # Pinned inputs: headline + core PCE (Fed's preferred inflation gauge).
    # BEA does annual revisions + occasional methodology updates that restate
    # multi-year history; pin stabilizes the long chart against those.
    pce = data.get('pce_pinned') or data.get('pce', [])
    pce_core = data.get('pce_core_pinned') or data.get('pce_core', [])
    if len(pce) >= 60 and len(pce_core) >= 60:
        h_labels, h_values = _dec_yoy(pce)
        c_labels, c_values = _dec_yoy(pce_core)
        # Align both series to same label set
        common_labels = [l for l in h_labels if l in c_labels]
        headline = [h_values[h_labels.index(l)] for l in common_labels]
        core = [c_values[c_labels.index(l)] for l in common_labels]
        # Annual only — monthly shown in PCE_MONTHLY
        if common_labels:
            html = _inject_const(html, 'PCE_ANNUAL', {
                'labels': common_labels, 'headline': headline, 'core': core})

    # ── WAGE_ANNUAL ───────────────────────────────────────────────────
    # Primary source: Atlanta Fed Wage Growth Tracker 3MMA (FRBATLWGT3MMAUMHWGO).
    # Each monthly observation is already a YoY %, so annual-rate = the
    # December reading of that year (3MMA measured at end-Q4 ≈ the year's
    # headline wage-growth rate). Fallback: AHETPI Dec-to-Dec YoY (vintage-
    # pinned) — keeps long-history continuity if the new series hasn't been
    # collected yet.
    atl_wgt = data.get('wage_growth_atl', [])
    ahetpi = data.get('ahetpi_pinned') or data.get('ahetpi', [])
    c_labels_all, c_values_all = (_dec_yoy(cpi_all) if len(cpi_all) >= 60 else ([], []))
    labels, nominal, real = [], [], []
    if atl_wgt and len(atl_wgt) >= 12 and c_labels_all:
        # Group Atlanta Fed monthly values by year and pick each year's
        # December reading (or latest month if Dec not yet available).
        by_year = {}
        for obs in atl_wgt:
            y, m = obs['date'][:4], int(obs['date'][5:7])
            # Prefer December; else keep the latest month seen for that year
            if y not in by_year or by_year[y][0] < m:
                by_year[y] = (m, obs['value'])
        for y in sorted(by_year.keys()):
            if y in c_labels_all:
                n = round(by_year[y][1], 1)
                c = c_values_all[c_labels_all.index(y)]
                labels.append(y)
                nominal.append(n)
                real.append(round(n - c, 1))
    elif len(ahetpi) >= 60 and c_labels_all:
        # Fallback: AHETPI Dec-YoY
        w_labels, w_values = _dec_yoy(ahetpi)
        for l in w_labels:
            if l in c_labels_all:
                n = w_values[w_labels.index(l)]
                c = c_values_all[c_labels_all.index(l)]
                labels.append(l)
                nominal.append(n)
                real.append(round(n - c, 1))
    # Annual only — monthly shown in WAGE_MONTHLY
    if labels:
        html = _inject_const(html, 'WAGE_ANNUAL', {
            'labels': labels, 'nominal': nominal, 'real': real})

    # ── JOBS_ANNUAL ───────────────────────────────────────────────────
    # Pinned for historical stability against BLS annual benchmark revisions
    # (the 2025 benchmark rewrote ~862K jobs across 2024; pin prevents that
    # from silently restating numbers on the 25yr payrolls chart).
    payems = data.get('payems_pinned') or data.get('payems', [])
    if len(payems) >= 60:
        by_ym = {}
        for obs in payems:
            yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
            by_ym[(yr, mo)] = obs['value']
        labels, values = [], []
        for yr in sorted(set(y for y, m in by_ym if y >= START_YEAR and y < today.year)):
            dec_cur = by_ym.get((yr, 12))
            dec_prev = by_ym.get((yr - 1, 12))
            if dec_cur is not None and dec_prev is not None:
                labels.append(str(yr))
                values.append(round(dec_cur - dec_prev))
        if labels:
            html = _inject_const(html, 'JOBS_ANNUAL', {
                'labels': labels, 'data': values})

    # ── CLAIMS_WEEKLY ────────────────────────────────────────────────
    icsa = data.get('icsa', [])
    ccsa = data.get('ccsa', [])
    if len(icsa) >= 52:
        # Weekly data newest-first; reverse to oldest-first
        icsa_sorted = sorted(icsa, key=lambda x: x['date'])
        ccsa_sorted = sorted(ccsa, key=lambda x: x['date']) if ccsa else []
        ccsa_by_date = {o['date']: o['value'] for o in ccsa_sorted}
        labels, initial, continued = [], [], []
        prev_month = None
        for obs in icsa_sorted:
            yr = int(obs['date'][:4])
            if yr >= 2020:  # Show from 2020 to capture COVID spike + recovery
                d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
                cur_month = (d.year, d.month)
                # Label: "Jan'20" for first week of each month, blank otherwise
                if cur_month != prev_month:
                    labels.append(d.strftime("%b'%y"))
                else:
                    labels.append('')
                prev_month = cur_month
                initial.append(round(obs['value']))
                cc_val = ccsa_by_date.get(obs['date'])
                continued.append(round(cc_val) if cc_val is not None else None)
        # Ensure last data point always has a visible label showing the latest week's date
        if labels:
            d = datetime.datetime.strptime(icsa_sorted[-1]['date'], '%Y-%m-%d')
            # `%-d` (no zero-pad) is Linux/macOS-only — Windows raises
            # ValueError("Invalid format string"). Build the day manually so
            # both platforms produce e.g. "8 Mar'26" identically.
            labels[-1] = f'{d.day} ' + d.strftime("%b'%y")
        if labels:
            html = _inject_const(html, 'CLAIMS_WEEKLY', {
                'labels': labels, 'initial': initial, 'continued': continued})

    # ── SAVING_ANNUAL (annual averages from START_YEAR) ───────────────
    psavert = data.get('psavert', [])
    if len(psavert) >= 60:
        labels, values = _annual_avg(psavert)
        if labels:
            html = _inject_const(html, 'SAVING_ANNUAL', {'labels': labels, 'data': values})

    # ── SAVING_MONTHLY (last 13 months) ──────────────────────────────
    if len(psavert) >= MONTHLY_TREND_WINDOW:
        monthly = sorted(psavert[:MONTHLY_TREND_WINDOW], key=lambda x: x['date'])  # oldest-first for chart
        m_labels = [_month_lbl(o['date']) for o in monthly]
        m_values = [round(o['value'], 1) for o in monthly]
        html = _inject_const(html, 'SAVING_MONTHLY', {'labels': m_labels, 'data': m_values})

    # ── UMCSENT_MONTHLY (last 13 months) ────────────────────────────
    # statuses[] parallels data[]: 'preliminary' (UMich (P) flag) or 'final'.
    # Chart uses the last entry's status to render a PRELIM badge.
    umcsent = data.get('umcsent', [])
    if len(umcsent) >= MONTHLY_TREND_WINDOW:
        monthly = sorted(umcsent[:MONTHLY_TREND_WINDOW], key=lambda x: x['date'])  # oldest-first for chart
        m_labels = [_month_lbl(o['date']) for o in monthly]
        m_values = [round(o['value'], 1) for o in monthly]
        m_statuses = [o.get('status', 'final') for o in monthly]
        html = _inject_const(html, 'UMCSENT_MONTHLY',
                             {'labels': m_labels, 'data': m_values, 'statuses': m_statuses})

    # ── GDP_TOTAL_DATA ────────────────────────────────────────────────
    # Prefer vintage-pinned real + nominal GDP for historical stability (see
    # METHODOLOGY.md §5). Both share the same pin date so the real/nominal
    # deflator math doesn't drift. Falls back to live-revised on either line
    # if its pinned fetch failed — chart never goes blank.
    gdpc1_pinned = data.get('gdpc1_annual_pinned', []) or []
    gdp_pinned   = data.get('gdp_annual_pinned',   []) or []
    gdpc1_a = gdpc1_pinned or data.get('gdpc1_annual', [])
    gdp_a   = gdp_pinned   or data.get('gdp_annual',   [])
    vintage_info = (data.get('vintages') or {}).get('gdpc1_annual') or {}
    gdp_vintage = {
        'pinned': bool(gdpc1_pinned and gdp_pinned),
        'pin_date': vintage_info.get('pin_date'),
        'refresh': vintage_info.get('refresh_cadence'),
    }
    html = _inject_const(html, 'GDP_VINTAGE_INFO', gdp_vintage)
    if gdpc1_a and gdp_a:
        r_labels, r_values = _annual_from_freq(gdpc1_a, precision=1, scale=0.001)
        n_labels, n_values = _annual_from_freq(gdp_a, precision=1, scale=0.001)
        common = [l for l in r_labels if l in n_labels]
        real = [r_values[r_labels.index(l)] for l in common]
        nominal = [n_values[n_labels.index(l)] for l in common]
        if common:
            html = _inject_const(html, 'GDP_TOTAL_DATA', {
                'labels': common, 'nominal': nominal, 'real': real})

    # ── FFR_DATA ──────────────────────────────────────────────────────
    ffr_a = data.get('fedfunds_annual', [])
    if ffr_a:
        labels, values = _annual_from_freq(ffr_a, precision=2)
        # FEDFUNDS' frequency='a' aggregation only ever produces a
        # *complete* calendar year (found 2026-09-28) -- it never emits a
        # partial in-progress-year bucket, so `labels[-1]` stays the last
        # FINISHED year (e.g. "2025") for the entire following year. The
        # separate weekly render_rates() patch (patch_array_last('actual',
        # ffr)) blindly overwrites whatever the array's last slot is with
        # THIS WEEK's live current rate -- meaning every week since the
        # calendar rolled into the new year, it was silently clobbering
        # the prior, real, complete year's true annual average with a
        # live in-year snapshot, all while the label stayed frozen on the
        # old year. Confirmed via an early-2026 archive: the "2025" slot
        # read 3.64 in July 2026 and had drifted to 3.88 by September --
        # tracking that week's current rate, not a fixed historical
        # average. Fix: explicitly append a genuine current-year bucket
        # here whenever FRED's own annual data hasn't caught up yet, so
        # the prior complete year is preserved untouched and the weekly
        # patch's "last slot" naturally becomes this new, correctly
        # labeled bucket instead of the old one.
        cur_year = str(datetime.date.today().year)
        if labels and labels[-1] != cur_year:
            cur_ffr = data.get('ffr')
            if cur_ffr and isinstance(cur_ffr, dict):
                labels.append(cur_year)
                values.append(round(cur_ffr['value'], 2))
        # Add forecast dots (null for historical, values for forecasts)
        dots = [None] * len(labels)
        # Append last actual year's dot
        if values:
            dots[-1] = values[-1]
        # Keep existing forecast entries
        for fc_label, fc_val in [('GS 26F', 3.25), ('JPM 26F', 3.75), ('MS 26F', 3.25)]:
            labels.append(fc_label)
            values.append(None)
            dots.append(fc_val)
        if labels:
            html = _inject_const(html, 'FFR_DATA', {
                'labels': labels, 'actual': values, 'dots': dots})

    # ── MORTGAGE_DATA ─────────────────────────────────────────────────
    mtg_a = data.get('mortgage30_annual', [])
    if mtg_a and ffr_a:
        m_labels, m_values = _annual_from_freq(mtg_a, precision=2)
        f_labels, f_values = _annual_from_freq(ffr_a, precision=2)
        common = [l for l in m_labels if l in f_labels]
        rate30 = [m_values[m_labels.index(l)] for l in common]
        ffr = [f_values[f_labels.index(l)] for l in common]
        # Same fix as FFR_DATA above: mortgage30_annual/fedfunds_annual only
        # emit a *complete* calendar year, so `common[-1]` stayed frozen on
        # the last finished year through the following year -- and the
        # weekly patch_array_last(html, 'rate30', mtg, 2) call in
        # render_housing() (unscoped, so it targets whatever the array's
        # literal LAST element currently is) landed on the `_fc_yr` forecast
        # placeholder appended below, not a real year -- meaning that
        # placeholder's hardcoded 6.0 never survived a single render; it
        # silently mirrored that week's live rate instead (confirmed via a
        # July 2026 archive: 6.51 then, drifted to 7.03 by September, never
        # the intended 6.0). Explicitly add a genuine current-year bucket
        # here so the weekly patch targets *that* instead, leaving the
        # forecast placeholder's value alone.
        cur_year = str(datetime.date.today().year)
        if common and common[-1] != cur_year:
            cur_mtg = data.get('mortgage30')
            cur_ffr_v = data.get('ffr')
            if cur_mtg and isinstance(cur_mtg, list) and isinstance(cur_ffr_v, dict):
                common.append(cur_year)
                rate30.append(round(cur_mtg[0]['value'], 2))
                ffr.append(round(cur_ffr_v['value'], 2))
        # Add forecast (dynamic year)
        _fc_yr = str(datetime.date.today().year + 1) + 'F'
        if common and common[-1] != _fc_yr:
            common.append(_fc_yr)
            rate30.append(6.0)
            ffr.append(3.75)
        if common:
            html = _inject_const(html, 'MORTGAGE_DATA', {
                'labels': common, 'rate30': rate30, 'ffr': ffr})

    # ── STARTS_DATA ───────────────────────────────────────────────────
    houst = data.get('houst', [])
    houst1f = data.get('houst1f', [])
    if len(houst) >= 60 and len(houst1f) >= 60:
        t_labels, t_values = _annual_avg(houst)
        s_labels, s_values = _annual_avg(houst1f)
        common = [l for l in t_labels if l in s_labels]
        sf = [round(s_values[s_labels.index(l)]) for l in common]
        mf = [round(t_values[t_labels.index(l)] - s_values[s_labels.index(l)]) for l in common]
        # Same corruption class as FFR_DATA/MORTGAGE_DATA above, different
        # shape: _annual_avg() deliberately SKIPS the current year (see its
        # own "Skip current year (partial)" comment) -- so `common[-1]`
        # stays on the last complete year ("2025") through all of the
        # following year. render_housing()'s weekly
        # patch_array_last(html, 'sf', round(starts), 0) call then blindly
        # overwrote that "2025" slot with the live current *TOTAL* starts
        # figure (vals['housing_starts'], sourced from 'houst' -- not
        # single-family-specific 'houst1f' at all) every week -- a second,
        # compounding bug (wrong year AND wrong metric). Confirmed via a
        # July 2026 archive: sf's last value read 1465 then, drifted to
        # 1275 by September, while mf (never separately patched) stayed
        # exactly stable at 415 both times. Fix: append a genuine
        # current-year bucket here using the correct single/multi-family
        # split, so the (also-fixed, see render_housing()) weekly patch
        # targets the right slot with the right metric.
        cur_year = str(datetime.date.today().year)
        if common and common[-1] != cur_year and houst and houst1f:
            common.append(cur_year)
            sf.append(round(houst1f[0]['value']))
            mf.append(round(houst[0]['value'] - houst1f[0]['value']))
        if common:
            html = _inject_const(html, 'STARTS_DATA', {
                'labels': common, 'sf': sf, 'mf': mf})

    # ── HPI_DATA ──────────────────────────────────────────────────────
    cs_hpi = data.get('cs_hpi', [])
    if len(cs_hpi) >= 60:
        # Use annual averages of monthly Case-Shiller index
        labels, values = _annual_avg(cs_hpi)
        cs = [round(v) for v in values]
        # Approximate FHFA as CS * 1.03 (close historical ratio)
        fhfa = [round(v * 1.03) for v in values]
        if labels:
            html = _inject_const(html, 'HPI_DATA', {
                'labels': labels, 'cs': cs, 'fhfa': fhfa})

    # ── CPI_MONTHLY (rolling 12-month YoY from index data) ────────────
    cpi_all_m = data.get('cpi_all', [])
    cpi_core_m = data.get('cpi_core', [])
    if len(cpi_all_m) >= 25 and len(cpi_core_m) >= 25:
        h_labels, h_values = _monthly_yoy_series(cpi_all_m, MONTHLY_TREND_WINDOW)
        c_labels, c_values = _monthly_yoy_series(cpi_core_m, MONTHLY_TREND_WINDOW)
        # Align to same labels (they should match)
        if h_labels and h_labels == c_labels:
            html = _inject_const(html, 'CPI_MONTHLY', {
                'labels': h_labels, 'headline': h_values, 'core': c_values})
        elif h_labels:
            html = _inject_const(html, 'CPI_MONTHLY', {
                'labels': h_labels, 'headline': h_values, 'core': c_values[:len(h_values)]})

    # ── PCE_MONTHLY (rolling 12-month YoY from index data) ────────────
    pce_m = data.get('pce', [])
    pce_core_m = data.get('pce_core', [])
    if len(pce_m) >= 25 and len(pce_core_m) >= 25:
        h_labels, h_values = _monthly_yoy_series(pce_m, MONTHLY_TREND_WINDOW)
        c_labels, c_values = _monthly_yoy_series(pce_core_m, MONTHLY_TREND_WINDOW)
        if h_labels and h_labels == c_labels:
            html = _inject_const(html, 'PCE_MONTHLY', {
                'labels': h_labels, 'headline': h_values, 'core': c_values})
        elif h_labels:
            html = _inject_const(html, 'PCE_MONTHLY', {
                'labels': h_labels, 'headline': h_values, 'core': c_values[:len(h_values)]})

    # ── WAGE_MONTHLY (last 13 months) ───────────────────────────────
    # Source: Atlanta Fed Wage Growth Tracker 3MMA (FRBATLWGT3MMAUMHWGO);
    # value is already a YoY %. Real = nominal − CPI YoY for the same month.
    atl_wgt_m = data.get('wage_growth_atl', [])
    cpi_all_m = data.get('cpi_all', [])
    if len(atl_wgt_m) >= MONTHLY_TREND_WINDOW and len(cpi_all_m) >= MONTHLY_TREND_WINDOW + 12:
        cpi_by_ym = {(int(o['date'][:4]), int(o['date'][5:7])): o['value']
                     for o in cpi_all_m}
        labels_w, nom_w, real_w = [], [], []
        for obs in reversed(atl_wgt_m[:MONTHLY_TREND_WINDOW]):  # newest-first → reverse to oldest-first
            d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
            nom = round(obs['value'], 1)
            cpi_now = cpi_by_ym.get((d.year, d.month))
            cpi_prev = cpi_by_ym.get((d.year - 1, d.month))
            real = round(nom - (cpi_now - cpi_prev) / cpi_prev * 100, 1) \
                   if cpi_now and cpi_prev else None
            labels_w.append(d.strftime("%b'%y"))
            nom_w.append(nom)
            real_w.append(real)
        if labels_w:
            html = _inject_const(html, 'WAGE_MONTHLY', {
                'labels': labels_w, 'nominal': nom_w, 'real': real_w})

    # ── U_MONTHLY (rolling 13-month unemployment rate) ────────────────
    unrate_m = data.get('unrate', [])
    if len(unrate_m) >= MONTHLY_TREND_WINDOW:
        # Unemployment rate is already a rate, not an index — no YoY needed
        labels_u, values_u = [], []
        for i in range(min(MONTHLY_TREND_WINDOW, len(unrate_m))):
            obs = unrate_m[i]
            d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
            labels_u.append(d.strftime("%b'%y"))
            values_u.append(round(obs['value'], 1))
        labels_u.reverse()
        values_u.reverse()
        if labels_u:
            html = _inject_const(html, 'U_MONTHLY', {
                'labels': labels_u, 'data': values_u})

    # ── HOUSING_MONTHLY (Case-Shiller YoY + monthly mortgage avg) ─────
    cs_hpi_m = data.get('cs_hpi', [])
    mortgage30_m = data.get('mortgage30', [])
    if len(cs_hpi_m) >= 25:
        cs_labels, cs_values = _monthly_yoy_series(cs_hpi_m, MONTHLY_TREND_WINDOW)
        # Get monthly-averaged mortgage rates
        mtg_labels, mtg_values = _monthly_avg_by_month(mortgage30_m, MONTHLY_TREND_WINDOW, include_mtd=True)
        # Align to Case-Shiller labels (CS has pub lag, mortgage is more current)
        if cs_labels:
            # Use CS labels as base; fill mortgage where available
            mtg_by_lbl = dict(zip(mtg_labels, mtg_values))
            # If CS is shorter than mortgage, extend with mortgage-only months
            extra_mtg_labels = [l for l in mtg_labels if l not in cs_labels]
            combined_labels = cs_labels + extra_mtg_labels
            # Mortgage-only months get null, not a copy of the last Case-Shiller
            # print: forward-filling made the tile read "Home Prices Oct'26" for
            # Aug'26 data (CS publishes ~2 months behind). MC skips nulls.
            combined_cs = cs_values + [None] * len(extra_mtg_labels)
            combined_mtg = [mtg_by_lbl.get(l, None) for l in cs_labels] + \
                           [mtg_by_lbl[l] for l in extra_mtg_labels]
            # Filter out entries where mortgage is None (alignment gap)
            all_labels, all_cs, all_mtg = [], [], []
            for lb, cs, mt in zip(combined_labels, combined_cs, combined_mtg):
                if mt is not None:
                    all_labels.append(lb)
                    all_cs.append(cs)
                    all_mtg.append(mt)
            html = _inject_const(html, 'HOUSING_MONTHLY', {
                'labels': all_labels,
                'caseShiller': all_cs,
                'mortgage30': all_mtg})

    # ── SPREADS_DATA ──────────────────────────────────────────────────
    # OAS series are stored in FRED as percent (0.81 = 81 bps); chart uses
    # basis points throughout, so scale=100 on annual aggregation matches
    # the analyzer's *100 conversion for the latest scalar.
    ig_m = data.get('ig_oas_monthly', [])
    hy_m = data.get('hy_oas_monthly', [])
    if ig_m and hy_m:
        i_labels, i_values = _annual_avg_from_monthly(ig_m, precision=0, scale=100)
        h_labels, h_values = _annual_avg_from_monthly(hy_m, precision=0, scale=100)
        common = [l for l in i_labels if l in h_labels]
        ig = [int(i_values[i_labels.index(l)]) for l in common]
        hy = [int(h_values[h_labels.index(l)]) for l in common]
        ig_latest = data.get('ig_oas')
        hy_latest = data.get('hy_oas')
        if ig_latest and hy_latest:
            common.append(today.strftime("%b'%y"))
            ig.append(round(ig_latest.get('value', 0) * 100))
            hy.append(round(hy_latest.get('value', 0) * 100))
        if common:
            html = _inject_const(html, 'SPREADS_DATA', {
                'labels': common, 'ig': ig, 'hy': hy})

    # ── OIL_ANNUAL ────────────────────────────────────────────────────
    # All annual charts share the global START_YEAR — oil's "35-year history"
    # title now flows from the constant, no hardcoded year override needed.
    wti_a = data.get('wti_annual', [])
    brent_a = data.get('brent_annual', [])
    if wti_a and brent_a:
        w_labels, w_values = _annual_from_freq(wti_a, precision=1)
        b_labels, b_values = _annual_from_freq(brent_a, precision=1)
        common = [l for l in w_labels if l in b_labels]
        wti = [w_values[w_labels.index(l)] for l in common]
        brent = [b_values[b_labels.index(l)] for l in common]
        if common:
            html = _inject_const(html, 'OIL_ANNUAL', {
                'labels': common, 'wti': wti, 'brent': brent})

    # ── OIL_MONTHLY ───────────────────────────────────────────────────
    wti_m = data.get('wti_monthly', [])
    brent_m = data.get('brent_monthly', [])
    if wti_m and brent_m:
        # Build monthly chart from FRED monthly data
        wti_by_ym = {}
        for obs in wti_m:
            yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
            if yr >= START_YEAR:
                wti_by_ym[(yr, mo)] = obs['value']
        brent_by_ym = {}
        for obs in brent_m:
            yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
            if yr >= START_YEAR:
                brent_by_ym[(yr, mo)] = obs['value']
        # Only include months where both have data, exclude current partial month
        prior_end = today.replace(day=1) - datetime.timedelta(days=1)
        all_ym = sorted(set(wti_by_ym.keys()) & set(brent_by_ym.keys()))
        all_ym = [(y, m) for y, m in all_ym if (y, m) <= (prior_end.year, prior_end.month)]
        labels, wti_vals, brent_vals = [], [], []
        for yr, mo in all_ym:
            d = datetime.date(yr, mo, 1)
            # Label: "Jan'00" for first month of year, short month otherwise
            if mo == 1:
                labels.append(d.strftime("%b'%y"))
            else:
                labels.append(d.strftime('%b'))
            wti_vals.append(round(wti_by_ym[(yr, mo)], 1))
            brent_vals.append(round(brent_by_ym[(yr, mo)], 1))
        # Current month as a month-to-date average of daily closes, so the
        # chart ends on the same month as the WTI/Brent "Latest" tiles. This
        # replaces render_oil()'s patch_array_last, which overwrote the last
        # COMPLETE month's average (e.g. Oct) with that day's spot price.
        def _mtd(daily):
            vals = [o['value'] for o in (daily or [])
                    if o.get('value') is not None
                    and (int(o['date'][:4]), int(o['date'][5:7])) == (today.year, today.month)]
            return round(sum(vals) / len(vals), 1) if vals else None
        w_mtd, b_mtd = _mtd(data.get('wti_daily')), _mtd(data.get('brent_daily'))
        if labels and w_mtd is not None and b_mtd is not None:
            labels.append(today.strftime('%b') + ' MTD')
            wti_vals.append(w_mtd)
            brent_vals.append(b_mtd)
        if labels:
            html = _inject_const(html, 'OIL_MONTHLY', {
                'labels': labels, 'wti': wti_vals, 'brent': brent_vals})
            # Panel title from the data itself (was a hand-typed
            # "Jan 2022–Feb 2026 (Prior Month)" that never moved).
            y0 = all_ym[0][0]
            end = (today.strftime('%b %Y') + ' (month-to-date)') if labels[-1].endswith('MTD') \
                else datetime.date(all_ym[-1][0], all_ym[-1][1], 1).strftime('%b %Y')
            html, _n = re.subn(r'(<div class="panel-title">WTI &amp; Brent — Monthly )[^<]*(</div>)',
                               lambda m: f'{m.group(1)}Averages, Jan {y0}–{end}{m.group(2)}', html, count=1)
            if not _n:
                warnings.append('OIL_MONTHLY panel title pattern not found')

    # ── OIL_VS_CPI ────────────────────────────────────────────────────
    cpiengsl = data.get('cpiengsl', [])
    if wti_a and len(cpiengsl) >= 60:
        w_labels, w_values = _annual_from_freq(wti_a, precision=0)
        e_labels, e_values = _dec_yoy(cpiengsl)
        common = [l for l in w_labels if l in e_labels]
        wti = [w_values[w_labels.index(l)] for l in common]
        cpi_energy = [e_values[e_labels.index(l)] for l in common]
        if common:
            html = _inject_const(html, 'OIL_VS_CPI', {
                'labels': common, 'wti': wti, 'cpiEnergy': cpi_energy})

    # ── OIL_VS_SENTIMENT ──────────────────────────────────────────────
    umcsent_a = data.get('umcsent_annual', [])
    if wti_a and umcsent_a:
        w_labels, w_values = _annual_from_freq(wti_a, precision=0)
        s_labels, s_values = _annual_from_freq(umcsent_a, precision=1)
        common = [l for l in w_labels if l in s_labels]
        wti = [w_values[w_labels.index(l)] for l in common]
        sentiment = [s_values[s_labels.index(l)] for l in common]
        if common:
            html = _inject_const(html, 'OIL_VS_SENTIMENT', {
                'labels': common, 'wti': wti, 'sentiment': sentiment})

    # ── OIL_VS_HY ─────────────────────────────────────────────────────
    # hy_oas_monthly is in percent; chart wants basis points (scale=100).
    if wti_a and hy_m:
        w_labels, w_values = _annual_from_freq(wti_a, precision=0)
        h_labels, h_values = _annual_avg_from_monthly(hy_m, precision=0, scale=100)
        common = [l for l in w_labels if l in h_labels]
        wti = [w_values[w_labels.index(l)] for l in common]
        hy_spreads = [int(h_values[h_labels.index(l)]) for l in common]
        if common:
            html = _inject_const(html, 'OIL_VS_HY', {
                'labels': common, 'wti': wti, 'hySpreads': hy_spreads})

    # ── CREDIT_GROWTH ─────────────────────────────────────────────────
    revolsl_a = data.get('revolsl_annual', [])
    nonrevsl_a = data.get('nonrevsl_annual', [])
    if revolsl_a and nonrevsl_a:
        r_vals = sorted(revolsl_a, key=lambda x: x['date'])
        n_vals = sorted(nonrevsl_a, key=lambda x: x['date'])
        r_by_yr = {int(o['date'][:4]): o['value'] for o in r_vals if int(o['date'][:4]) >= START_YEAR - 1}
        n_by_yr = {int(o['date'][:4]): o['value'] for o in n_vals if int(o['date'][:4]) >= START_YEAR - 1}
        labels, rev, nonrev = [], [], []
        for yr in sorted(set(r_by_yr) & set(n_by_yr)):
            if yr < START_YEAR or yr >= today.year:
                continue
            r_prev, n_prev = r_by_yr.get(yr - 1), n_by_yr.get(yr - 1)
            if r_prev and n_prev and r_prev != 0 and n_prev != 0:
                labels.append(str(yr))
                rev.append(round((r_by_yr[yr] - r_prev) / r_prev * 100, 1))
                nonrev.append(round((n_by_yr[yr] - n_prev) / n_prev * 100, 1))
        if labels:
            html = _inject_const(html, 'CREDIT_GROWTH', {
                'labels': labels, 'revolving': rev, 'nonrevolving': nonrev})

    # ── TDSP_HIST ────────────────────────────────────────────────────
    tdsp = data.get('tdsp', [])
    if tdsp and len(tdsp) >= 4:
        labels_t, values_t = [], []
        for obs in sorted(tdsp, key=lambda x: x['date']):
            yr = int(obs['date'][:4])
            if yr >= START_YEAR:
                qlbl = datetime.datetime.strptime(obs['date'], '%Y-%m-%d').strftime("%Y Q") + \
                       str((int(obs['date'][5:7]) - 1) // 3 + 1)
                labels_t.append(qlbl)
                values_t.append(round(obs['value'], 1))
        if labels_t:
            html = _inject_const(html, 'TDSP_HIST', {
                'labels': labels_t, 'data': values_t})

    # ── NFP_VS_ADP — both sides now auto-updated ─────────────────────
    # BLS side: derived from PAYEMS MoM changes (as before).
    # ADP side: FRED ADPMNUSNERSA via collector key 'adp_monthly' — already a
    #   MoM change in thousands (collector fetches units='chg'). Do NOT diff again.
    payems = data.get('payems', [])
    adp_raw = data.get('adp_monthly', [])  # FRED ADPMNUSNERSA, MoM change in K
    if payems and len(payems) >= 25:
        months = list(reversed(payems[:25]))  # oldest-first, 25 obs → 24 MoM changes
        nfp_labels, nfp_bls = [], []
        for i in range(1, len(months)):
            lbl = datetime.datetime.strptime(months[i]['date'], '%Y-%m-%d').strftime("%b'%y")
            chg = round(months[i]['value'] - months[i-1]['value'])
            nfp_labels.append(lbl)
            nfp_bls.append(chg)
        if nfp_labels:
            # Update NFP_BLS_MOM (24-month history)
            bls_json = json.dumps({'labels': nfp_labels, 'bls': nfp_bls}, separators=(', ', ':'))
            pattern = r'const NFP_BLS_MOM\s*=\s*\{[\s\S]*?\};'
            new_decl = f'const NFP_BLS_MOM = {bls_json};'
            new_html, n = re.subn(pattern, lambda m: new_decl, html, count=1)
            if n:
                applied.append(f'NFP_BLS_MOM rebuilt ({len(nfp_labels)} months)')
                html = new_html

            # Build aligned BLS + ADP arrays for the 13-month side-by-side chart
            bls_12 = nfp_bls[-MONTHLY_TREND_WINDOW:]
            lbl_12 = nfp_labels[-MONTHLY_TREND_WINDOW:]

            # Manually-verified ADP monthly changes (K) from ADP press releases.
            # Applied as a patch over None slots — update when new reports publish.
            # Source: https://mediacenter.adp.com / adpemploymentreport.com
            _ADP_VERIFIED = {
                "Mar'26": 62,   # Released 2026-04-01
                "Apr'26": 109,  # Released 2026-05-06
            }

            # Build ADP array aligned to lbl_12 labels.
            # adp_monthly values are already MoM changes (K) — index by label.
            if adp_raw and len(adp_raw) >= 1:
                adp_by_label = {}
                for obs in adp_raw:
                    lbl = datetime.datetime.strptime(obs['date'], '%Y-%m-%d').strftime("%b'%y")
                    adp_by_label[lbl] = round(obs['value'])
                adp_12 = [adp_by_label.get(l) for l in lbl_12]  # None where ADP not yet published
                applied.append(f'NFP_VS_ADP rebuilt — ADP from FRED ADPMNUSNERSA ({sum(1 for v in adp_12 if v is not None)}/{len(adp_12)} months)')
            else:
                # ADP fetch failed this run — keep prior values, matched BY
                # LABEL. (Position-based preservation shifted every value
                # under the wrong month each time the window advanced.)
                m_old = re.search(r'const NFP_VS_ADP\s*=\s*\{[^}]*?labels:\s*(\[[^\]]*\])[^}]*?adp:\s*(\[[^\]]*\])', html)
                prev = {}
                if m_old:
                    try:
                        prev = dict(zip(json.loads(m_old.group(1)), json.loads(m_old.group(2))))
                    except (json.JSONDecodeError, ValueError):
                        prev = {}
                adp_12 = [prev.get(l) for l in lbl_12]
                warnings.append('NFP_VS_ADP: ADP series not collected — prior values kept by month label')

            # Bootstrap values only fill gaps — never override source data
            # (they used to: "Apr'26": 109 masked ADP's revision to 105).
            adp_12 = [v if v is not None else _ADP_VERIFIED.get(l) for l, v in zip(lbl_12, adp_12)]

            # Apply live-scraped ADP value (adpemploymentreport.com/ner_production.json)
            # — overwrites any prior value for the current month with ground truth.
            adp_latest = data.get('adp_latest')
            if isinstance(adp_latest, dict) and adp_latest.get('label') in lbl_12:
                _al_lbl = adp_latest['label']
                _al_val = adp_latest['value']
                adp_12 = [_al_val if l == _al_lbl else v for l, v in zip(lbl_12, adp_12)]
                applied.append(f'NFP_VS_ADP — ADP live ({_al_lbl}={_al_val:+}K from adpemploymentreport.com)')

            new_vs = (f'const NFP_VS_ADP = {{\n'
                      f'  labels:{json.dumps(lbl_12)},\n'
                      f'  bls:   {json.dumps(bls_12)},\n'
                      f'  adp:   {json.dumps(adp_12)}')

            pattern_vs = r'const NFP_VS_ADP\s*=\s*\{[^}]*adp:\s*\[[^\]]*\]'
            new_html2, n2 = re.subn(pattern_vs, new_vs, html, count=1)
            if n2:
                html = new_html2

    # ── SECTOR_MOM (auto-rebuild from BLS sector data) ────────────
    bls_sectors = data.get('bls_sectors', {})
    # Map BLS CES series IDs to SECTOR_MOM sector names
    _SECTOR_CES = {
        'CES6562000001': 'Healthcare',
        'CES4200000001': 'Retail Trade',
        'CES9093000001': 'State & Local Govt',
        'CES6561000001': 'Education (Pvt)',
        'CES2000000001': 'Construction',
        'CES5500000001': 'Financial Activities',
        'CES1000000001': 'Mining & Energy',
        'CES5000000001': 'Information (Tech)',
        'CES4300000001': 'Transport & Warehousing',
        'CES7000000001': 'Leisure & Hospitality',
        'CES3000000001': 'Manufacturing',
        'CES6000000001': 'Prof. & Biz Services',
        'CES9091000001': 'Federal Government',
    }
    if bls_sectors:
        # Build MoM changes by sector for last 2 months
        sector_mom_data = {}
        for ces_id, sector_name in _SECTOR_CES.items():
            series = bls_sectors.get(ces_id, [])
            if len(series) >= 2:
                # BLS data is newest-first
                cur_val = round(float(series[0]['value']))
                prev_val = round(float(series[1]['value']))
                cur_period = series[0]['periodName'][:3].lower() + series[0]['year'][2:]
                prev_period = series[1]['periodName'][:3].lower() + series[1]['year'][2:]
                sector_mom_data[sector_name] = {
                    'cur_key': cur_period,
                    'prev_key': prev_period,
                    'cur_chg': cur_val - prev_val,
                }
                # Also compute prev MoM if 3+ observations
                if len(series) >= 3:
                    prev2_val = round(float(series[2]['value']))
                    sector_mom_data[sector_name]['prev_chg'] = prev_val - prev2_val

        # Read existing SECTOR_MOM sectors list from HTML
        sm_match = re.search(r'const SECTOR_MOM\s*=\s*\{', html)
        if sm_match and sector_mom_data:
            # Get the sector order from current HTML
            sectors_match = re.search(
                r'const SECTOR_MOM\s*=\s*\{[^}]*sectors:\s*\[([^\]]*)\]', html)
            if sectors_match:
                import ast
                try:
                    sector_names = ast.literal_eval('[' + sectors_match.group(1) + ']')
                except Exception:
                    sector_names = []

                if sector_names:
                    # Determine month keys from data
                    any_sector = next(iter(sector_mom_data.values()))
                    cur_key = any_sector['cur_key']
                    prev_key = any_sector.get('prev_key', cur_key)

                    cur_vals = []
                    prev_vals = []
                    updated_count = 0
                    for s in sector_names:
                        if s in sector_mom_data:
                            cur_vals.append(sector_mom_data[s]['cur_chg'])
                            prev_vals.append(sector_mom_data[s].get('prev_chg', 0))
                            updated_count += 1
                        else:
                            cur_vals.append(0)
                            prev_vals.append(0)

                    if updated_count >= 10:  # Only rebuild if we have most sectors
                        new_sm = (f'const SECTOR_MOM = {{\n'
                                  f'  sectors:{json.dumps(sector_names)},\n'
                                  f'  {prev_key}:  {json.dumps(prev_vals)},\n'
                                  f'  {cur_key}:  {json.dumps(cur_vals)}\n'
                                  f'}};')
                        pattern_sm = r'const SECTOR_MOM\s*=\s*\{[\s\S]*?\};'
                        new_html3, n3 = re.subn(pattern_sm, lambda m: new_sm, html, count=1)
                        if n3:
                            applied.append(f'SECTOR_MOM rebuilt ({updated_count} sectors, {prev_key} & {cur_key})')
                            html = new_html3

    # ── JOBS_SECTORS annual totals (auto-update latest year from BLS) ──
    if bls_sectors:
        today = datetime.date.today()
        prev_yr = today.year - 1
        yr_key = f'j{str(prev_yr)[2:]}'  # e.g. "j25" for 2025
        _SECTOR_JS_MAP = {
            'CES6562000001': 'Healthcare & Social Asst.',
            'CES7000000001': 'Leisure & Hospitality',
            'CES6000000001': 'Prof. & Biz Services',
            'CES9091000001': '→ Federal Government',
            'CES9093000001': '→ State & Local',
            'CES2000000001': 'Construction',
            'CES6561000001': 'Education (Private)',
            'CES5500000001': 'Financial Activities',
            'CES4200000001': 'Retail Trade',
            'CES4300000001': 'Transport & Warehousing',
            'CES3000000001': 'Manufacturing',
            'CES5000000001': 'Information (Tech)',
            'CES1000000001': 'Mining & Energy',
        }
        updated_sectors = 0
        for ces_id, sector_name in _SECTOR_JS_MAP.items():
            series = bls_sectors.get(ces_id, [])
            # Find Dec of prev_yr and Dec of year before that for annual change
            dec_cur, dec_prev = None, None
            for obs in series:
                yr = int(obs['year']) if 'year' in obs else int(obs['date'][:4])
                mo_name = obs.get('periodName', '')
                mo = int(obs['date'][5:7]) if 'date' in obs else (12 if mo_name == 'December' else 0)
                if yr == prev_yr and mo == 12:
                    dec_cur = round(float(obs['value']))
                elif yr == prev_yr - 1 and mo == 12:
                    dec_prev = round(float(obs['value']))
            if dec_cur is not None and dec_prev is not None:
                annual_chg = dec_cur - dec_prev
                # Update the specific sector's latest year value in JOBS_SECTORS
                esc_name = re.escape(sector_name)
                pat = rf'(\{{s:"{esc_name}"[^}}]*{re.escape(yr_key)}:)\s*-?\d+'
                new_html4, n4 = re.subn(pat, rf'\g<1>{annual_chg}', html, count=1)
                if n4:
                    updated_sectors += 1
                    html = new_html4
        if updated_sectors:
            applied.append(f'JOBS_SECTORS.{yr_key} updated ({updated_sectors} sectors)')

    # ── FC_MACRO actuals (auto-update from FRED data) ─────────────────
    # FC_MACRO.actNN = [Real GDP %, Unemployment %, CPI %, Wage Growth %, FFR %]
    # Patches every actNN key found in the declaration so historical revisions
    # (BEA/BLS commonly revise prior-year prints) flow through automatically.
    gdp_by_yr = {int(o['date'][:4]): o['value']
                 for o in (data.get('gdpc1_annual', []) or [])}
    unrate_by_ym = {(int(o['date'][:4]), int(o['date'][5:7])): o['value']
                    for o in (data.get('unrate', []) or [])}
    cpi_by_ym = {(int(o['date'][:4]), int(o['date'][5:7])): o['value']
                 for o in (data.get('cpi_all', []) or [])}
    ahe_by_ym = {(int(o['date'][:4]), int(o['date'][5:7])): o['value']
                 for o in (data.get('ahetpi', []) or [])}
    ffr_by_yr = {int(o['date'][:4]): o['value']
                 for o in (data.get('fedfunds_annual', []) or [])}

    def _fc_actuals_for_year(yr):
        """Return [GDP%, U%, CPI%, Wage%, FFR%] for calendar year `yr`, with
        None for any metric that lacks the required source data."""
        # Real GDP YoY % from chained-2017 dollar levels
        gdp = None
        if yr in gdp_by_yr and (yr - 1) in gdp_by_yr:
            gdp = round((gdp_by_yr[yr] - gdp_by_yr[yr - 1]) / gdp_by_yr[yr - 1] * 100, 1)
        # Unemployment rate, Dec of yr
        u = round(unrate_by_ym[(yr, 12)], 1) if (yr, 12) in unrate_by_ym else None
        # CPI Dec-over-Dec YoY
        cpi_dec, cpi_prev = cpi_by_ym.get((yr, 12)), cpi_by_ym.get((yr - 1, 12))
        cpi = round((cpi_dec - cpi_prev) / cpi_prev * 100, 1) if cpi_dec and cpi_prev else None
        # Wage growth, AHETPI Dec-over-Dec YoY
        ahe_dec, ahe_prev = ahe_by_ym.get((yr, 12)), ahe_by_ym.get((yr - 1, 12))
        wage = round((ahe_dec - ahe_prev) / ahe_prev * 100, 1) if ahe_dec and ahe_prev else None
        # FFR annual average
        ffr = round(ffr_by_yr[yr], 1) if yr in ffr_by_yr else None
        return [gdp, u, cpi, wage, ffr]

    # Find every actNN: [...] inside FC_MACRO and patch each
    fc_block_re = re.search(r'const FC_MACRO\s*=\s*\{[^}]+\}', html, re.DOTALL)
    if fc_block_re:
        fc_block = fc_block_re.group(0)
        for m in re.finditer(r'(act(\d{2})):\s*\[([^\]]+)\]', fc_block):
            act_key, yy, existing_str = m.group(1), m.group(2), m.group(3)
            yr = 2000 + int(yy)
            new_vals = _fc_actuals_for_year(yr)
            if sum(v is not None for v in new_vals) < 3:
                continue  # not enough data — leave seed alone
            existing_vals = [float(v.strip()) for v in existing_str.split(',')]
            final_vals = [new_vals[i] if new_vals[i] is not None else existing_vals[i]
                          for i in range(min(len(new_vals), len(existing_vals)))]
            if final_vals == existing_vals:
                continue  # no change
            new_arr = ', '.join(str(v) for v in final_vals)
            pat_fc = rf'({re.escape(act_key)}:\s*\[)[^\]]+(\])'
            new_html5, n5 = re.subn(pat_fc, rf'\g<1>{new_arr}\2', html, count=1)
            if n5:
                applied.append(f'FC_MACRO.{act_key} updated {final_vals}')
                html = new_html5

    # ── Oil tile values (auto-update from OIL_ANNUAL data) ────────────
    wti_a = data.get('wti_annual', [])
    brent_a = data.get('brent_annual', [])
    prev_yr = datetime.date.today().year - 1
    wti_prev_avg = None
    brent_prev_avg = None
    for obs in (wti_a if isinstance(wti_a, list) else []):
        if int(obs['date'][:4]) == prev_yr:
            wti_prev_avg = round(obs['value'], 1)
    for obs in (brent_a if isinstance(brent_a, list) else []):
        if int(obs['date'][:4]) == prev_yr:
            brent_prev_avg = round(obs['value'], 1)
    if wti_prev_avg is not None:
        # Update "Full Year YYYY Avg" tile value
        pat_wti_tile = rf'(lbl:"Full Year {prev_yr} Avg"[^}}]*val:")(\$[\d.]+)(")'
        new_html6, n6 = re.subn(pat_wti_tile, rf'\g<1>${wti_prev_avg}\3', html, count=1)
        if n6:
            applied.append(f'Oil tile WTI {prev_yr} avg → ${wti_prev_avg}')
            html = new_html6
    if brent_prev_avg is not None:
        pat_brent_tile = rf'(lbl:"Brent {prev_yr} Avg"[^}}]*val:")(\$[\d.]+)(")'
        new_html7, n7 = re.subn(pat_brent_tile, rf'\g<1>${brent_prev_avg}\3', html, count=1)
        if n7:
            applied.append(f'Oil tile Brent {prev_yr} avg → ${brent_prev_avg}')
            html = new_html7

    # ── Category MoM auto-rebuilders ─────────────────────────────────
    html = rebuild_u_sector_mom(html, data)
    html = rebuild_cpi_cat_mom(html, data)
    html = rebuild_pce_cat_mom(html, data)
    html = rebuild_treasury_data(html, data)
    html = rebuild_oil_prod_spread(html, data)

    return html


# ── HELPERS ───────────────────────────────────────────────────────────

# patch_array_last / patch_kpi / patch_kpi_full were removed 2026-11-20.
# They guessed at "the array's last element" or fuzzy-matched tile labels and
# silently corrupted data (FFR/MORTGAGE/STARTS/CPI/OIL last slots; a JS label
# rewritten to "Nov'26Oct'26"). Every chart const is now rebuilt in full from
# source in rebuild_charts(); tests/test_smoke.py::test_no_positional_patching
# fails if any of these names come back.

def patch_commentary(html, tab_id, text):
    marker = f'id="commentary-{tab_id}"'
    if marker not in html: return html
    pat = rf'({re.escape(marker)}[^>]*>)(.*?)(</div>)'
    new_html, n = re.subn(pat, rf'\g<1>{text}\g<3>', html, count=1, flags=re.DOTALL)
    if n: applied.append(f'commentary.{tab_id}')
    return new_html


def _patch_panel_legend_chips(html, panel_anchor, cur_label, prv_label):
    """Update the three month-token legend chips inside a single MoM panel.

    Scopes replacements to the ~1500 bytes after `panel_anchor` (a substring
    that uniquely identifies the panel title) so we don't bleed into other
    panels. Updates both the "<cur> accelerating/cooling/improved/worsened"
    chips and the prior-month baseline chip (purple swatch #8878B8bb).
    """
    idx = html.find(panel_anchor)
    if idx < 0:
        warnings.append(f'_patch_panel_legend_chips: anchor "{panel_anchor}" not found')
        return html
    end = idx + 1500
    chunk = html[idx:end]
    # Current-month chips — phrasings vary by panel
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= accelerating)", cur_label, chunk)
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= cooling)", cur_label, chunk)
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= rate rose)", cur_label, chunk)
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= rate fell)", cur_label, chunk)
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= improved vs)", cur_label, chunk)
    chunk = re.sub(r"[A-Z][a-z]+'\d+(?= worsened vs)", cur_label, chunk)
    # Prior-month baseline chip (purple swatch with no trailing word)
    chunk = re.sub(
        r"(background:#8878B8bb;display:inline-block\"></span>)[A-Z][a-z]+'\d+",
        rf"\g<1>{prv_label}", chunk, count=1)
    return html[:idx] + chunk + html[end:]


def patch_var_last_label(html, var_name, new_label):
    idx = html.find(f'const {var_name} =')
    if idx < 0: idx = html.find(f'let {var_name} =')
    if idx < 0: errors.append(f'patch_var_last_label: {var_name} not found'); return html
    # Use larger chunk to handle both compact JSON and formatted JS
    chunk = html[idx: idx + 2000]
    # Match both "labels": [...] (JSON) and labels: [...] (JS)
    new_chunk = re.sub(
        r'("?labels"?:\s*\[[^\]]*,\s*)"[^"]*"(\s*\])',
        rf'\1"{new_label}"\2', chunk, count=1, flags=re.DOTALL
    )
    if new_chunk == chunk:
        # Check if the label is already correct (not an error)
        if f'"{new_label}"]' in chunk or f"'{new_label}']" in chunk:
            applied.append(f'{var_name}.labels[-1] already={new_label}')
        else:
            errors.append(f'labels not found in {var_name}')
    else:
        applied.append(f'{var_name}.labels[-1]={new_label}')
    return html[:idx] + new_chunk + html[idx + 2000:]




def month_label(date_str):
    return datetime.datetime.strptime(date_str, '%Y-%m-%d').strftime("%b'%y")


def inject_oil_daily(html, oil_daily):
    new_data = json.dumps(oil_daily, separators=(',', ':'))
    # Match both single-line {...}; and multi-line {...\n};
    new_html, n = re.subn(
        r'(const OIL_DAILY\s*=\s*)\{[^;]*\}(\s*;)',
        lambda m: m.group(1) + new_data + m.group(2),
        html, count=1, flags=re.DOTALL
    )
    if n:
        applied.append('OIL_DAILY (%d sessions, %s)' % (
            oil_daily.get('sessions', 0), oil_daily.get('month', '')))
    else:
        errors.append('inject_oil_daily: OIL_DAILY const not found')

    # (The panel title is static now; its date-range subtitle is computed in
    # buildOilTab() from OIL_DAILY, so there is no title to patch.)

    return new_html


# ── CATEGORY MoM AUTO-REBUILDERS ─────────────────────────────────────

def _yoy_from_index(series, n=2):
    """Compute YoY % for the latest n months from a CPI/PCE index series."""
    if not series or len(series) < 13:
        return []
    results = []
    for i in range(n):
        cur = series[i]
        cur_date = cur['date']
        target = f"{int(cur_date[:4])-1}{cur_date[4:]}"
        ya = next((o for o in series if o['date'] == target), None)
        if ya and ya['value']:
            yoy = round((cur['value'] - ya['value']) / ya['value'] * 100, 1)
            # Include 2-digit year so the chart's JS can render "Feb'26" without
            # hardcoding the year. Pass 3d already truncates to the first 3 chars.
            month_key = datetime.datetime.strptime(cur_date, '%Y-%m-%d').strftime('%b%y').lower()
            results.append({'month_key': month_key, 'yoy': yoy, 'date': cur_date})
    return results


def _mom_from_index(series, n=6):
    """Month-over-month % change for the latest n obs of a SA index series.
    The prior month is matched by CALENDAR month, never by position, so a gap
    (Oct'25) yields no value instead of a 2-month change mislabelled as MoM."""
    if not series or len(series) < 2:
        return []
    by_ym = {}
    for o in series:
        if o.get('value') is not None:
            d = datetime.datetime.strptime(o['date'], '%Y-%m-%d')
            by_ym.setdefault((d.year, d.month), o['value'])
    results = []
    for o in series[:n]:
        if o.get('value') is None:
            continue
        d = datetime.datetime.strptime(o['date'], '%Y-%m-%d')
        prev = by_ym.get((d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12))
        if prev:
            results.append({'month_key': d.strftime('%b%y').lower(), 'date': o['date'],
                            'mom': round((o['value'] - prev) / prev * 100, 2)})
    return results


def _cpi_gap(data):
    """True while the newest CPI-U index month has no year-ago observation
    (Oct'26: Oct'25 was never collected, so BLS published no 12-month change).
    Every October-specific CPI treatment (index-led tiles, MoM category chart,
    caveats, commentary facts) is gated on this, so the normal YoY approach
    comes back on its own as soon as a month with a year-ago index prints."""
    ca = data.get('cpi_all') or []
    have = {(int(o['date'][:4]), int(o['date'][5:7])) for o in ca if o.get('value') is not None}
    if not have:
        return False
    y, m = max(have)
    return (y - 1, m) not in have


def _cpi_gap_stats(series):
    """Level, MoM and 3-month annualized pace (plus priors) for the newest month
    of a CPI-U index series, matched by calendar month. Used by the one-time
    gap tile and the gap note so both quote the same numbers."""
    if not series or len(series) < 3:
        return None
    vals = [o.get('value') for o in series[:3]]
    if not all(vals):
        return None

    def mom(i):
        return (series[i]['value'] / series[i + 1]['value'] - 1) * 100

    def ann3(i):
        if len(series) <= i + 3 or not series[i + 3].get('value'):
            return None
        a = datetime.datetime.strptime(series[i]['date'], '%Y-%m-%d')
        b = datetime.datetime.strptime(series[i + 3]['date'], '%Y-%m-%d')
        if (a.year - b.year) * 12 + a.month - b.month != 3:
            return None
        return ((series[i]['value'] / series[i + 3]['value']) ** 4 - 1) * 100
    return {'date': series[0]['date'], 'level': vals[0], 'mom': mom(0), 'mom_prev': mom(1),
            'ann3': ann3(0), 'ann3_prev': ann3(1)}


def rebuild_u_sector_mom(html, data):
    """Rebuild U_SECTOR_MOM from BLS CPS sector unemployment data."""
    bls_unemp = data.get('bls_unemp_sectors', {})
    if not bls_unemp:
        warnings.append('U_SECTOR_MOM rebuild SKIPPED — bls_unemp_sectors missing from raw data')
        return html

    # BLS does not publish seasonally-adjusted sector unemployment rates.
    # LNU04 (not seasonally adjusted) is the only available CPS series by
    # industry. 11 sectors — Hotel/Lodging and Restaurants consolidated
    # into Leisure & Hospitality.
    SECTOR_MAP = {
        'LNU04032231': 'Construction',
        'LNU04032232': 'Manufacturing',
        'LNU04032235': 'Wholesale & Retail Trade',
        'LNU04032236': 'Transport & Warehousing',
        'LNU04032237': 'Information/Tech',
        'LNU04032238': 'Financial Activities',
        'LNU04032239': 'Prof. & Biz Services',
        'LNU04032240': 'Healthcare & Education',
        'LNU04032241': 'Leisure & Hospitality',
        'LNU04032230': 'Agriculture & Mining',
        'LNU04028615': 'Government',
    }
    sector_names = list(SECTOR_MAP.values())

    # Extract latest 2 months from BLS data
    sector_data = {}
    for sid, sector_name in SECTOR_MAP.items():
        series = bls_unemp.get(sid, [])
        if len(series) >= 2:
            cur = series[0]
            prv = series[1]
            cur_key = cur['period'].lower().replace('m', '')
            cur_key = datetime.datetime.strptime(cur_key, '%m').strftime('%b').lower() + cur['year'][2:]
            prv_key = prv['period'].lower().replace('m', '')
            prv_key = datetime.datetime.strptime(prv_key, '%m').strftime('%b').lower() + prv['year'][2:]
            sector_data[sector_name] = {
                'cur_key': cur_key, 'prv_key': prv_key,
                'cur_val': float(cur['value']), 'prv_val': float(prv['value'])
            }

    if len(sector_data) >= 10:
        any_s = next(iter(sector_data.values()))
        cur_k = any_s['cur_key']
        prv_k = any_s['prv_key']
        cur_vals = [sector_data.get(s, {}).get('cur_val', 0) for s in sector_names]
        prv_vals = [sector_data.get(s, {}).get('prv_val', 0) for s in sector_names]

        new_obj = (f'const U_SECTOR_MOM = {{\n'
                   f'  sectors:{json.dumps(sector_names)},\n'
                   f'  {prv_k}: {json.dumps(prv_vals)},\n'
                   f'  {cur_k}: {json.dumps(cur_vals)}\n'
                   f'}};')
        pattern = r'const U_SECTOR_MOM\s*=\s*\{[\s\S]*?\};'
        new_html, n = re.subn(pattern, new_obj, html, count=1)
        if n:
            applied.append(f'U_SECTOR_MOM rebuilt ({len(sector_data)} sectors, {prv_k}/{cur_k})')
            html = new_html

            # Format display labels e.g. "apr26" → "Apr'26"
            def _mlbl(k):
                m = re.match(r'^([a-z]{3})(\d{2})$', k)
                return (m.group(1).capitalize() + "'" + m.group(2)) if m else k
            cur_l = _mlbl(cur_k)
            prv_l = _mlbl(prv_k)

            # Patch panel subtitle: "... CurMon vs PrvMon ..."
            html = re.sub(
                r'(BLS CPS · )[A-Z][a-z]+\'?\d* vs [A-Z][a-z]+\'?\d*',
                rf'\g<1>{cur_l} vs {prv_l}',
                html, count=1)

            # Patch legend labels for the three static spans
            html = re.sub(r">[A-Z][a-z]+'?\d* rate rose<", f'>{cur_l} rate rose<', html, count=1)
            html = re.sub(r">[A-Z][a-z]+'?\d* rate fell<", f'>{cur_l} rate fell<', html, count=1)
            # Prior-month legend chip (third span — matches the isolated prior label)
            html = re.sub(
                r'(background:#8878B8bb;display:inline-block"></span>)[A-Z][a-z]+\'?\d*</span>',
                rf'\g<1>{prv_l}</span>', html, count=1)

    else:
        warnings.append(
            f'U_SECTOR_MOM rebuild SKIPPED — only {len(sector_data)}/11 sectors '
            f'had >=2 obs (need >=10). Chart will display stale data.'
        )

    return html


# Reference dates of the two months rebuild_cpi_cat_mom actually used.
CPI_CAT_MONTHS = {}


def rebuild_cpi_cat_mom(html, data):
    """Rebuild CPI_CAT_MOM from FRED CPI category index series.

    Normal approach: YoY % by category for the two newest months (the chart's
    long-standing behaviour). ONE-TIME exception: while the newest index month
    has no year-ago value (_cpi_gap, Oct'26) YoY cannot reach it, so the chart
    shows true month-over-month % change instead and says so (CPI_CAT_BASIS).
    The next month with a year-ago index puts it back on YoY automatically."""
    CPI_CATS = [
        ('Shelter',              'cpi_shelter',   '#8878B8'),
        ('Food Away from Home',  'cpi_food_away', '#1A9E5A'),
        ('Transportation Services', 'cpi_transport', '#CC5DE8'),
        ('Medical Care Services', 'cpi_medical',   '#FF6B9D'),
        ('Core CPI (ex F&E)',    'cpi_core',      '#F76707'),
        ('Food at Home',         'cpi_food_home', '#51CF66'),
        ('New Vehicles',         'cpi_new_veh',   '#4DABF7'),
        ('Apparel',              'cpi_apparel',   '#FCC419'),
        ('Energy',                'cpiengsl',      '#FFB84C'),
        ('Used Cars and Trucks', 'cpi_used_cars', '#00C9A7'),
    ]

    # Per-category value by month (calendar-month matching) over the latest 6
    # obs. Then pick the two newest months that most categories can support.
    gap = _cpi_gap(data)
    basis = 'MoM' if gap else 'YoY'
    CPI_CAT_MONTHS['basis'] = basis

    def _pts(series):
        src = _mom_from_index(series, 6) if gap else _yoy_from_index(series, 6)
        return [{'month_key': p['month_key'], 'date': p['date'],
                 'v': p['mom'] if gap else p['yoy']} for p in src]

    per_cat = []
    for cat_name, data_key, color in CPI_CATS:
        series = data.get(data_key, [])
        pts = {y['month_key']: y['v'] for y in _pts(series)}
        per_cat.append((cat_name, data_key, color, pts, len(series)))
    month_counts = {}
    month_dates = {}
    for _, data_key, _, _, _ in per_cat:
        for y in _pts(data.get(data_key, [])):
            month_counts[y['month_key']] = month_counts.get(y['month_key'], 0) + 1
            month_dates[y['month_key']] = y['date']
    usable = sorted((k for k, c in month_counts.items() if c >= 8),
                    key=lambda k: month_dates[k], reverse=True)

    entries = []
    short = []
    if len(usable) >= 2:
        cur_k, prv_k = usable[0], usable[1]
        CPI_CAT_MONTHS['cur'], CPI_CAT_MONTHS['prv'] = month_dates[cur_k], month_dates[prv_k]
        for cat_name, data_key, color, pts, n in per_cat:
            if cur_k in pts and prv_k in pts:
                entries.append({'cat': cat_name, prv_k: pts[prv_k],
                                cur_k: pts[cur_k], 'color': color})
            else:
                short.append(f'{data_key}(n={n})')
    else:
        short = [f'{dk}(n={n})' for _, dk, _, _, n in per_cat]

    if len(entries) >= 8:
        new_json = json.dumps(entries, separators=(', ', ':'))
        pattern = r'const CPI_CAT_MOM\s*=\s*\[[\s\S]*?\];'
        html = re.sub(r'const CPI_CAT_BASIS\s*=\s*"\w+";\n?', '', html)
        new_html, n = re.subn(
            pattern, lambda m: f'const CPI_CAT_MOM = {new_json};\nconst CPI_CAT_BASIS = "{basis}";',
            html, count=1)
        if n:
            keys = [k for k in entries[0] if k not in ('cat', 'color')]
            applied.append(f'CPI_CAT_MOM rebuilt ({len(entries)} cats, {"/".join(keys)}, {basis})')
            html = new_html
    else:
        warnings.append(
            f'CPI_CAT_MOM rebuild SKIPPED — only {len(entries)}/10 cats had '
            f'a {basis} for the same two recent months (need >=8). Missing: {", ".join(short)}. '
            f'Chart keeps its previous data.'
        )

    return html


def rebuild_pce_cat_mom(html, data):
    """Rebuild PCE_CAT_MOM from the 4 top-level PCE component price-index
    series (Goods/Services/Food/Energy). BEA publishes these monthly; the
    detailed sub-category splits are quarterly only, which is why the chart
    used to silently skip — six of the prior IDs had no monthly equivalent."""
    PCE_CATS = [
        ('Goods',    'pce_goods'),
        ('Services', 'pce_services'),
        ('Food',     'pce_food'),
        ('Energy',   'pce_energy'),
    ]

    entries = []
    short = []
    for cat_name, data_key in PCE_CATS:
        series = data.get(data_key, [])
        yoys = _yoy_from_index(series, 2)
        if len(yoys) >= 2:
            entries.append({
                'cat': cat_name,
                yoys[1]['month_key']: yoys[1]['yoy'],
                yoys[0]['month_key']: yoys[0]['yoy'],
            })
        else:
            short.append(f'{data_key}(n={len(series)})')

    if len(entries) == len(PCE_CATS):
        new_json = json.dumps(entries, separators=(', ', ':'))
        pattern = r'const PCE_CAT_MOM\s*=\s*\[[\s\S]*?\];'
        new_html, n = re.subn(pattern, f'const PCE_CAT_MOM = {new_json};', html, count=1)
        if n:
            keys = [k for k in entries[0] if k != 'cat']
            applied.append(f'PCE_CAT_MOM rebuilt ({len(entries)} cats, {"/".join(keys)})')
            html = new_html
    else:
        warnings.append(
            f'PCE_CAT_MOM rebuild SKIPPED — only {len(entries)}/{len(PCE_CATS)} '
            f'components had >=13 obs for YoY. Insufficient: {", ".join(short)}.'
        )

    return html


def rebuild_treasury_data(html, data):
    """Rebuild TREASURY_DATA with annual DGS10/DGS2 averages + latest daily."""
    dgs10_ann = data.get('dgs10_annual', [])
    dgs2_ann = data.get('dgs2_annual', [])
    if not dgs10_ann or not dgs2_ann:
        warnings.append('TREASURY_DATA rebuild SKIPPED — dgs10_annual/dgs2_annual missing')
        return html

    today = datetime.date.today()
    t10_labels, t10_vals = _annual_from_freq(dgs10_ann, precision=2)
    t2_labels, t2_vals = _annual_from_freq(dgs2_ann, precision=2)

    if not t10_labels:
        warnings.append('TREASURY_DATA rebuild SKIPPED — _annual_from_freq returned empty for DGS10')
        return html

    # Align to common years
    common = [l for l in t10_labels if l in t2_labels]
    dgs10 = [t10_vals[t10_labels.index(l)] for l in common]
    dgs2 = [t2_vals[t2_labels.index(l)] for l in common]
    spread = [round(a - b, 2) for a, b in zip(dgs10, dgs2)]

    # Add latest daily value
    dgs10_latest = data.get('dgs10')
    dgs2_latest = data.get('dgs2')
    if dgs10_latest and dgs2_latest:
        t10_val = dgs10_latest['value'] if isinstance(dgs10_latest, dict) else dgs10_latest
        t2_val = dgs2_latest['value'] if isinstance(dgs2_latest, dict) else dgs2_latest
        latest_lbl = month_label(datetime.date.today().strftime('%Y-%m-01'))
        common.append(latest_lbl)
        dgs10.append(round(t10_val, 2))
        dgs2.append(round(t2_val, 2))
        spread.append(round(t10_val - t2_val, 2))

    # Card 90+ DPD — compute annual averages from quarterly DRCCLACBS series
    # so the red line in the Treasury/Card chart actually renders. Previously
    # this field was preserved-from-HTML, which meant it stayed all-null after
    # the seed HTML shipped with nulls.
    cc_q = data.get('cc_delinq', [])
    by_yr = {}
    for obs in cc_q:
        yr = int(obs['date'][:4])
        by_yr.setdefault(yr, []).append(obs['value'])
    # Annual avg where we have at least 2 quarters; otherwise null (line breaks
    # cleanly rather than drawing through fabricated data).
    card90_by_yr = {str(yr): round(sum(vs) / len(vs), 2)
                    for yr, vs in by_yr.items() if len(vs) >= 2}
    latest_cc = cc_q[0]['value'] if cc_q else None
    card90 = []
    for lbl in common:
        if lbl in card90_by_yr:
            card90.append(card90_by_yr[lbl])
        elif '\'' in lbl and latest_cc is not None:
            # latest-month label (e.g. "Apr'26") — use most recent quarterly reading
            card90.append(round(latest_cc, 2))
        else:
            card90.append(None)

    obj = {'labels': common, 'dgs10': dgs10, 'dgs2': dgs2, 'spread': spread, 'card90': card90}
    new_json = json.dumps(obj, separators=(', ', ':'))
    pattern = r'const TREASURY_DATA\s*=\s*\{[^;]*\};'
    new_html, n = re.subn(pattern, f'const TREASURY_DATA = {new_json};', html, count=1)
    if n:
        applied.append(f'TREASURY_DATA rebuilt ({len(common)} points, latest {common[-1]})')
        html = new_html
    return html


def rebuild_oil_prod_spread(html, data):
    """Rebuild OIL_SPREAD from existing annual WTI/Brent data."""
    wti_a = data.get('wti_annual', [])
    brent_a = data.get('brent_annual', [])
    if not wti_a or not brent_a:
        warnings.append('OIL_SPREAD rebuild SKIPPED — wti_annual/brent_annual missing')
        return html

    # OIL_SPREAD intentionally uses a shorter window than the global
    # START_YEAR — the WTI–Brent spread is structurally narrow before
    # ~2011 (pre-shale-boom) and including those years would compress
    # the recent regime visually. Hardcoded 2015 by design.
    w_labels, w_vals = _annual_from_freq(wti_a, start_year=2015, precision=1)
    b_labels, b_vals = _annual_from_freq(brent_a, start_year=2015, precision=1)
    common = [l for l in w_labels if l in b_labels]
    if not common:
        warnings.append('OIL_SPREAD rebuild SKIPPED — no overlapping years between WTI and Brent annual data')
        return html

    wti = [w_vals[w_labels.index(l)] for l in common]
    brent = [b_vals[b_labels.index(l)] for l in common]
    spread = [round(w - b, 1) for w, b in zip(wti, brent)]

    obj = {'labels': common, 'spread': spread}
    new_json = json.dumps(obj, separators=(', ', ':'))
    pattern = r'const OIL_SPREAD\s*=\s*\{[^;]*\};'
    new_html, n = re.subn(pattern, f'const OIL_SPREAD = {new_json};', html, count=1)
    if n:
        applied.append(f'OIL_SPREAD rebuilt ({len(common)} years)')
        html = new_html
    return html


# ── SECTION RENDERERS ─────────────────────────────────────────────────

def render_rates(html, data, vals, tabs):
    # FFR_DATA / TREASURY_DATA and the Fed Funds / 10Y tiles are rebuilt from
    # source in rebuild_charts() + render_kpis(). No string patching here.
    txt = tabs.get('yield', '')
    if txt: html = patch_commentary(html, 'yield', txt)
    return html


def render_spreads(html, data, vals, tabs):
    # SPREADS_DATA (incl. its current-month point) is fully rebuilt in
    # rebuild_charts(); the old unscoped patch_array_last('ig'/'hy') + label
    # overwrite were redundant and could hit any const with an "ig" key.

    txt = tabs.get('credit', '')
    if txt: html = patch_commentary(html, 'credit', txt)
    return html


def render_labor(html, data, vals, tabs):
    nfp      = vals.get('nfp_mom')
    payems_s = data.get('payems')
    icsa_s   = data.get('icsa', [])
    # U_MONTHLY / WAGE_MONTHLY and the labour KPI tiles are rebuilt from
    # source in rebuild_charts() + render_kpis(). The former last-slot patches
    # here were redundant, and the wage one could write AHETPI (a different
    # metric) into the Atlanta Fed series. Removed 2026-11-20.

    # ── Auto-update Unemployment tab month references ──────────────
    # The Unemployment-by-Sector chart panel title/chips are gated on
    # rebuild_u_sector_mom succeeding (so the panel never advertises a
    # newer month than the data const carries). Commentary updates below
    # use unrate dates directly — they're not coupled to the sector chart.
    u_rebuilt = any(s.startswith('U_SECTOR_MOM rebuilt') for s in applied)
    unrate_s = data.get('unrate', [])
    if unrate_s and len(unrate_s) >= 2:
        u_cur_d = unrate_s[0].get('date', '')
        u_prv_d = unrate_s[1].get('date', '')
        if u_cur_d and u_prv_d:
            u_cur = month_label(u_cur_d)
            u_prv = month_label(u_prv_d)
            u_prv_short = u_prv.split("'")[0]
            if u_rebuilt:
                html = re.sub(
                    r"(Change in unemployment rate vs prior month · BLS CPS · )[A-Z][a-z]+'\d+ vs [A-Z][a-z]+'\d+",
                    rf"\g<1>{u_cur} vs {u_prv}", html, count=1)
                html = _patch_panel_legend_chips(html, 'Unemployment by Sector', u_cur, u_prv)
                applied.append(f'Unemployment tab month refs updated to {u_prv}/{u_cur}')

            # ── Auto-patch commentary values when Agent 3 doesn't refresh ──
            u_cur_val = unrate_s[0].get('value')
            u_prv_val = unrate_s[1].get('value')
            u_cur_full = datetime.datetime.strptime(u_cur_d, '%Y-%m-%d').strftime('%b %Y')  # "Mar 2026"
            u_prv_full = datetime.datetime.strptime(u_prv_d, '%Y-%m-%d').strftime('%b %Y')  # "Feb 2026"
            if u_cur_val is not None and u_prv_val is not None:
                # Update "U-3 at <strong>X.X%</strong> (Mon YYYY)" in commentary
                html = re.sub(
                    r'(U-3 at <strong>)\d+\.\d+%</strong> \([A-Z][a-z]+ \d{4}\)',
                    rf'\g<1>{u_cur_val}%</strong> ({u_cur_full})',
                    html, count=1)
                # Update "up from X.X% in Mon" / "down from X.X% in Mon"
                direction = 'up' if u_cur_val > u_prv_val else 'down'
                html = re.sub(
                    r'(up|down) from \d+\.\d+% in [A-Z][a-z]+',
                    f'{direction} from {u_prv_val}% in {u_prv_full.split()[0]}',
                    html, count=1)
                applied.append(f'Commentary U-3 updated to {u_cur_val}% ({u_cur_full})')

            # Update NFP in commentary (e.g. "Feb payrolls printed <strong>-92K</strong>")
            if payems_s and len(payems_s) >= 2:
                nfp_change = round(payems_s[0]['value'] - payems_s[1]['value'])
                nfp_sign = '+' if nfp_change >= 0 else ''
                nfp_lbl = month_label(payems_s[0]['date']).split("'")[0]  # "Mar"
                # Replace "Mon payrolls printed <strong>XK</strong> — stale narrative."
                # Truncate up to next sentence boundary to remove stale context
                html = re.sub(
                    r'[A-Z][a-z]+ payrolls printed <strong>[^<]+</strong>[^<]*?(?=<strong>)',
                    f'{nfp_lbl} payrolls printed <strong>{nfp_sign}{nfp_change}K</strong>. ',
                    html, count=1)
                applied.append(f'Commentary NFP updated to {nfp_sign}{nfp_change}K ({nfp_lbl})')

            # Update weekly claims in commentary (e.g. "205K (Mar'26)")
            if icsa_s:
                icsa_v = round(float(icsa_s[0].get('value', 0)))
                # ICSA is in raw units (e.g. 205000), convert to K
                icsa_k = round(icsa_v / 1000) if icsa_v > 1000 else icsa_v
                icsa_d = icsa_s[0].get('date', '')
                if icsa_d:
                    icsa_ml = month_label(icsa_d)
                    html = re.sub(
                        r'at \d+K \([A-Z][a-z]+\'\d+\)',
                        f'at {icsa_k}K ({icsa_ml})',
                        html, count=1)

    # ── Auto-update Jobs tab month references ────────────────────────
    # The Jobs tab has hardcoded month names in titles, legends, and tiles.
    # Sector-chart updates are gated on SECTOR_MOM having been rebuilt this
    # run (rebuild_charts emits 'SECTOR_MOM rebuilt'). The Jobs metric tile
    # header rolls from PAYEMS unconditionally — it's not bound to the chart.
    sector_rebuilt = any(s.startswith('SECTOR_MOM rebuilt') for s in applied)
    payems_s = data.get('payems', [])
    if payems_s and len(payems_s) >= 2:
        cur_date = payems_s[0].get('date', '')
        prev_date = payems_s[1].get('date', '')
        if cur_date and prev_date:
            cur_lbl = month_label(cur_date)    # e.g. "Mar'26"
            prev_lbl = month_label(prev_date)  # e.g. "Feb'26"
            cur_upper = cur_lbl.upper()        # e.g. "MAR'26"

            if sector_rebuilt:
                # Update sector chart title and subtitle
                html = re.sub(
                    r'Monthly Job Change by Sector — [A-Z][a-z]+\'\d+ vs [A-Z][a-z]+\'\d+ \(thousands\)',
                    f"Monthly Job Change by Sector — {prev_lbl} vs {cur_lbl} (thousands)",
                    html, count=1)
                html = re.sub(
                    r'(BLS CES major sector breakdown · month-over-month net payroll change · sorted by )[A-Z][a-z]+\'\d+',
                    rf'\g<1>{cur_lbl}', html, count=1)

                # Update sector legend labels (current-month + prior-month chips)
                html = _patch_panel_legend_chips(html, 'Monthly Job Change by Sector', cur_lbl, prev_lbl)
                # The "improved/worsened vs Mon" trailing word is short month name
                short_prv = prev_lbl.split("'")[0]
                html = re.sub(
                    r"(improved vs )[A-Z][a-z]+", rf"\g<1>{short_prv}", html, count=1)
                html = re.sub(
                    r"(worsened vs )[A-Z][a-z]+", rf"\g<1>{short_prv}", html, count=1)

            # Update Jobs metric tile header
            html = re.sub(
                r"""FEB'26 JOBS""",
                f"{cur_upper} JOBS", html, count=1)

            # Update the metric tile value and subtitle
            if nfp is not None:
                html = re.sub(
                    r'(<div[^>]*class="panel-title[^"]*"[^>]*>📋 Jobs Market Commentary)',
                    r'\1', html, count=1)

            applied.append(f'Jobs tab month refs updated to {prev_lbl}/{cur_lbl}')

    for tab in ('jobs', 'unemp', 'wages'):
        txt = tabs.get(tab, '')
        if txt: html = patch_commentary(html, tab, txt)
    return html


def render_inflation(html, data, vals, tabs):
    cpi      = vals.get('cpi_yoy')
    core_cpi = vals.get('core_cpi_yoy')
    pce      = vals.get('pce_yoy')
    core_pce = vals.get('core_pce_yoy')
    save     = vals.get('saving_rate')

    # No patch_array_last on CPI_MONTHLY: rebuild_charts() already builds it
    # from the same index data with exact calendar-month YoY matching. The
    # weekly patch wrote the analyzer's latest value into whatever slot was
    # last — on 2026-11-20 that put a (13-month) "Oct" 4.1%/2.9% into the
    # Sep'26 slot, whose real values are 3.7%/2.6%. Same bug class as the
    # FFR/MORTGAGE/STARTS patches removed 2026-09-28. (The 'CPI All Items'
    # patch_kpi_full call targeted a tile that no longer exists.)

    # PCE_MONTHLY / SAVING_MONTHLY are rebuilt from source in rebuild_charts();
    # the Core PCE tile reads PCE_MONTHLY.core at runtime.

    # ── Auto-update CPI tab month references ────────────────────────
    # Gated on rebuild_cpi_cat_mom succeeding, so title and data always roll
    # together. If the rebuild was skipped (insufficient obs), title stays put
    # so it can't drift past the data const.
    # Months come from the rebuilt const itself (CPI_CAT_MONTHS), not from
    # cpi_all[0]/[1]: those can be newer than the latest month with a
    # publishable YoY (Oct'26 had none), which would title Sep/Aug data as
    # "Oct'26 vs Sep'26".
    cpi_rebuilt = any(s.startswith('CPI_CAT_MOM rebuilt') for s in applied)
    if cpi_rebuilt and CPI_CAT_MONTHS.get('cur') and CPI_CAT_MONTHS.get('prv'):
        cpi_cur, cpi_prev = CPI_CAT_MONTHS['cur'], CPI_CAT_MONTHS['prv']
        if cpi_cur and cpi_prev:
            c_cur = month_label(cpi_cur)
            c_prv = month_label(cpi_prev)
            c_prv_short = c_prv.split("'")[0]
            html = re.sub(
                r"CPI by Category — MoM Change \([A-Z][a-z]+'\d+ vs [A-Z][a-z]+'\d+\)",
                f"CPI by Category — MoM Change ({c_cur} vs {c_prv})", html, count=1)
            _mom_b = CPI_CAT_MONTHS.get('basis') == 'MoM'
            _sub_txt = (f"MoM % change by category · {c_cur} vs {c_prv} · sorted by {c_cur} change · BLS CPI-U"
                        if _mom_b else
                        f"YoY % by category · {c_cur} vs {c_prv} · sorted by {c_cur} rate · BLS CPI-U")
            html = re.sub(
                r"(?:YoY % by category|MoM % change by category) · [A-Z][a-z]+'\d+ vs [A-Z][a-z]+'\d+"
                r" · sorted by [A-Z][a-z]+'\d+(?: rate| change)? · BLS CPI-U",
                lambda m: _sub_txt, html, count=1)
            # Scope chip updates to the CPI by Category panel only
            html = _patch_panel_legend_chips(html, 'CPI by Category', c_cur, c_prv)
            _src_txt = (f"Monthly % change (MoM) in the seasonally adjusted index, by category. {c_cur} vs {c_prv} comparison."
                        if _mom_b else f"Monthly YoY % change by category. {c_cur} vs {c_prv} comparison.")
            html = re.sub(
                r"(?:Monthly YoY % change by category\.|Monthly % change \(MoM\) in the seasonally adjusted index, by category\.)"
                r" [A-Z][a-z]+'\d+ vs [A-Z][a-z]+'\d+ comparison\.",
                lambda m: _src_txt, html, count=1)
            applied.append(f'CPI tab month refs updated to {c_prv}/{c_cur}')

    # One-time gap explanation (see _cpi_gap). The YoY line cannot show the
    # newest index month while it has no year-ago observation (Oct'26), so a
    # short pointer sits under it; the full explanation (what the tiles show,
    # latest YoY, caveats) sits under the category chart. Both are empty — and
    # cleared on the next render — once a year-ago index exists again.
    _ca = data.get('cpi_all', [])
    _gap_short, _gap_full = '', ''
    if _cpi_gap(data):
        _nl = month_label(_ca[0]['date'])
        _gap_short = (f" {_nl} is not shown: BLS published no 12-month change for it "
                      f"(see the note under the category chart).")
        st_h, st_c = _cpi_gap_stats(_ca), _cpi_gap_stats(data.get('cpi_core', []))
        if st_h and st_c:
            def _f(x, sign=False):
                return 'n/a' if x is None else (f'{x:+.1f}%' if sign else f'{x:.1f}%')
            _yh = (_yoy_from_index(_ca, 6) or [None])[0]
            _yc = (_yoy_from_index(data.get('cpi_core', []), 6) or [None])[0]
            _yoy_txt = (f"; the latest YoY is {_yh['yoy']:.1f}% headline and {_yc['yoy']:.1f}% core "
                        f"({month_label(_yh['date'])})") if _yh and _yc else ''
            _gap_full = (
                f"{_nl} CPI: headline {_f(st_h['mom'], True)} MoM (prior {_f(st_h['mom_prev'], True)}), "
                f"core {_f(st_c['mom'], True)} (prior {_f(st_c['mom_prev'], True)}). The KPI tiles show the "
                f"3-month annualized pace — headline {_f(st_h['ann3'])} (prior {_f(st_h['ann3_prev'])}), "
                f"core {_f(st_c['ann3'])} (prior {_f(st_c['ann3_prev'])}) — with the month's change as the badge, "
                f"because BLS published no {_nl} 12-month change (the year-ago index was never collected){_yoy_txt}. "
                f"Index levels (SA, 1982-84=100): headline {st_h['level']:.1f}, core {st_c['level']:.1f}. "
                f"Notes: (1) figures are the seasonally adjusted CPI-U series from FRED (CPIAUCSL, CPILFESL) and match "
                f"BLS's SA release; (2) 3M annualized = (index now ÷ index three months ago)^4 − 1; (3) no consensus "
                f"forecast is shown — the pipeline has no sourced forecast feed; (4) single-month category moves are "
                f"noisy, so read the 3M pace for trend.")
    html = re.sub(r'(<span id="cpi-yoy-gap-note">)[^<]*(</span>)',
                  lambda m: m.group(1) + _gap_short + m.group(2), html, count=1)
    html = re.sub(r'(<p class="src" id="cpi-gap-explain"[^>]*>)[^<]*(</p>)',
                  lambda m: m.group(1) + _gap_full + m.group(2), html, count=1)

    # ── Auto-update PCE tab month references ────────────────────────
    # Gated on rebuild_pce_cat_mom succeeding so title and PCE_CAT_MOM
    # data const always roll together.
    pce_rebuilt = any(s.startswith('PCE_CAT_MOM rebuilt') for s in applied)
    pce_s = data.get('pce', [])
    if pce_rebuilt and pce_s and len(pce_s) >= 2:
        p_cur_d = pce_s[0].get('date', '')
        p_prv_d = pce_s[1].get('date', '')
        if p_cur_d and p_prv_d:
            p_cur = month_label(p_cur_d)
            p_prv = month_label(p_prv_d)
            html = re.sub(
                r"PCE by Component — YoY % \([A-Z][a-z]+'\d+ vs [A-Z][a-z]+'\d+\)",
                f"PCE by Component — YoY % ({p_cur} vs {p_prv})", html, count=1)
            html = re.sub(
                r"(PCE chain-type price index by component · sorted by )[A-Z][a-z]+'\d+",
                rf"\g<1>{p_cur}", html, count=1)
            html = _patch_panel_legend_chips(html, 'PCE by Component', p_cur, p_prv)
            applied.append(f'PCE tab month refs updated to {p_prv}/{p_cur}')

    # ── Auto-patch PCE commentary numbers ────────────────────────────
    # Mirrors the U-3/NFP commentary patches in render_labor — keeps the
    # static prose current when Agent 3 (briefing) hasn't refreshed it.
    pce_core_s = data.get('pce_core', [])
    if pce_core_s and len(pce_core_s) >= 14:
        yoy_cur, yoy_prev = None, None
        # Reuse the same calendar-month YoY logic as rebuild_kpi_strip
        def _find_yoy(series, idx):
            if len(series) <= idx: return None
            d = datetime.datetime.strptime(series[idx]['date'], '%Y-%m-%d')
            for o in series:
                od = datetime.datetime.strptime(o['date'], '%Y-%m-%d')
                if od.year == d.year - 1 and od.month == d.month and o['value']:
                    return round((series[idx]['value'] - o['value']) / o['value'] * 100, 1)
            return None
        yoy_cur = _find_yoy(pce_core_s, 0)
        yoy_prev = _find_yoy(pce_core_s, 1)
        cur_full = datetime.datetime.strptime(pce_core_s[0]['date'], '%Y-%m-%d').strftime("%b'%y")
        prv_full = datetime.datetime.strptime(pce_core_s[1]['date'], '%Y-%m-%d').strftime("%b'%y")
        if yoy_cur is not None and yoy_prev is not None:
            direction = 'up' if yoy_cur > yoy_prev else 'down'
            # "Core PCE re-accelerated to <strong>+X.X% YoY</strong> (Mon'YY), up from +X.X% in Mon'YY"
            html = re.sub(
                r"(Core PCE [a-z\-]+ to <strong>)\+\d+\.\d+% YoY</strong> \([A-Z][a-z]+'\d+\), (?:up|down) from \+\d+\.\d+% in [A-Z][a-z]+'\d+",
                rf"\g<1>+{yoy_cur:.1f}% YoY</strong> ({cur_full}), {direction} from +{yoy_prev:.1f}% in {prv_full}",
                html, count=1)
            applied.append(f'Commentary Core PCE updated to +{yoy_cur:.1f}% ({cur_full})')

    psv = data.get('psavert', [])
    if psv and len(psv) >= 2:
        sav_cur = round(float(psv[0]['value']), 1)
        sav_prev = round(float(psv[1]['value']), 1)
        sav_cur_lbl = datetime.datetime.strptime(psv[0]['date'], '%Y-%m-%d').strftime("%b'%y")
        sav_prv_short = datetime.datetime.strptime(psv[1]['date'], '%Y-%m-%d').strftime("%b")
        direction = 'up' if sav_cur > sav_prev else 'down'
        # "Saving rate X.X%</strong> (Mon'YY) — ticking up/down from Mon's X.X%"
        new_h, n = re.subn(
            r"(Saving rate )\d+\.\d+%</strong> \([A-Z][a-z]+'\d+\) — ticking (?:up|down) from [A-Z][a-z]+'s \d+\.\d+%",
            rf"\g<1>{sav_cur}%</strong> ({sav_cur_lbl}) — ticking {direction} from {sav_prv_short}'s {sav_prev}%",
            html, count=1)
        if n:
            html = new_h
            applied.append(f'Commentary saving rate updated to {sav_cur}% ({sav_cur_lbl})')

    for tab in ('cpi', 'pce'):
        txt = tabs.get(tab, '')
        if txt: html = patch_commentary(html, tab, txt)
    return html


def render_housing(html, data, vals, tabs):
    mtg    = vals.get('mortgage30')
    starts = vals.get('housing_starts')

    if mtg is not None:
        mtg_s = data.get('mortgage30')
        mtg_date = mtg_s[0].get('date','') if mtg_s else ''
        # No patch_kpi_full here: the Housing tile label is built in JS
        # ("30yr Mortgage "+_hLbl). That call's fuzzy base-prefix match found
        # the JS string literal and rewrote it to "30yr Mortgage Nov'26"+_hLbl,
        # so the tile rendered "30yr Mortgage Nov'26Oct'26" (fixed 2026-11-20).
        # No patch_array_last('rate30', ...) here anymore -- rebuild_charts()
        # already sets MORTGAGE_DATA's current-year bucket correctly and
        # fresh every render. This weekly patch used to be actively
        # HARMFUL, not just redundant: MORTGAGE_DATA's forecast slot
        # ("2027F") holds a real hardcoded number (6.0), not null, so
        # patch_array_last's "last numeric value in the array" heuristic
        # kept landing on the forecast placeholder instead of any real
        # year -- silently overwriting the intended 6.0 forecast with
        # that week's live current rate, every single run (found 2026-09,
        # confirmed via a July archive showing that slot drift from 6.51
        # to 7.03 over two months -- never once the intended 6.0).

    # No patch_array_last('sf', ...) here anymore either -- rebuild_charts()
    # now sets STARTS_DATA's current-year bucket correctly (single-family
    # value from 'houst1f'). This call used to patch the WRONG metric in
    # (vals['housing_starts'] is TOTAL starts from 'houst', not
    # single-family) on top of landing on the wrong ("2025") year -- see
    # the STARTS_DATA construction above for the full writeup.

    txt = tabs.get('housing', '')
    if txt: html = patch_commentary(html, 'housing', txt)
    return html


def render_oil(html, data, vals, tabs):
    wti   = vals.get('wti')
    brent = vals.get('brent')

    # WTI/Brent tiles are derived in buildOilTab() from OIL_DAILY at render time.

    oil_daily = data.get('oil_daily_chart')
    if oil_daily:
        html = inject_oil_daily(html, oil_daily)

    # ── Auto-update SHOCK_TRACKER with latest values ────────────────
    html = update_shock_tracker(html, data, vals)

    txt = tabs.get('oil', '')
    if txt: html = patch_commentary(html, 'oil', txt)
    return html


def update_shock_tracker(html, data, vals):
    """Update SHOCK_TRACKER with latest values from signals and raw data."""
    shock_date = datetime.date(2026, 3, 1)
    today = datetime.date.today()
    weeks = round((today - shock_date).days / 7)
    wti_pre = 65.4  # 2025 annual avg (pre-shock baseline)
    wti_now = vals.get('wti', wti_pre)
    wti_chg = round((wti_now / wti_pre - 1) * 100)

    # Gather latest values for each phase
    gas = data.get('gasoline', [])
    gas_now = gas[0]['value'] if gas else None
    # Gas pre-shock: find last value before March 2026
    gas_pre = 2.89  # default pre-shock baseline
    for obs in (gas or []):
        if obs['date'] < '2026-03-01':
            gas_pre = obs['value']; break
    # No estimates — only use real GASREGW data for status decisions

    # Compute YoY on a monthly CPI index series: latest obs vs same month prior year.
    # Returns (yoy_pct, latest_date) or (None, None) when history is insufficient.
    def _yoy_from_index_series(series):
        if not series or len(series) < 13:
            return None, None
        cur = series[0]
        target_mo = f"{int(cur['date'][:4])-1}{cur['date'][4:7]}"
        ya = next((o for o in series if o['date'][:7] == target_mo), None)
        if not ya or not ya['value']:
            return None, None
        return round((cur['value'] - ya['value']) / ya['value'] * 100, 1), cur['date']

    cpi_energy_yoy, _       = _yoy_from_index_series(data.get('cpiengsl', []))
    cpi_trans_yoy, cpi_trans_date = _yoy_from_index_series(data.get('cpi_transport', []))
    food_away_yoy, food_away_date = _yoy_from_index_series(data.get('cpi_food_away', []))

    # Pre-shock baselines: YoY reading from the last observation before the shock.
    def _pre_shock_yoy(series, shock_iso='2026-03-01'):
        pre_obs = next((o for o in series if o['date'] < shock_iso), None)
        if not pre_obs:
            return None
        target_mo = f"{int(pre_obs['date'][:4])-1}{pre_obs['date'][4:7]}"
        ya = next((o for o in series if o['date'][:7] == target_mo), None)
        if not ya or not ya['value']:
            return None
        return round((pre_obs['value'] - ya['value']) / ya['value'] * 100, 1)

    cpi_trans_pre = _pre_shock_yoy(data.get('cpi_transport', [])) or 5.8
    food_away_pre = _pre_shock_yoy(data.get('cpi_food_away', [])) or 3.4

    # ── MMA-based confirmation (post-shock 3mo annualized vs pre-shock 6-MMA) ──
    # Macro-standard methodology for shock pass-through. Immune to the YoY
    # base-effect contamination (e.g. Mar'25 Transport trough inflated YoY).
    def _latest_mom_ann(series, months=3):
        """N-month (default 3) compound run-rate, annualized — the same
        convention as the "3-month annualized core CPI/PCE" figure the Fed
        and most sell-side economists cite. Deliberately NOT a single
        month's MoM annualized: that was tried first and proved too noisy
        — one volatile print (CPI Energy's Jun'26 decline) flipped a
        phase's status even though the multi-month trend hadn't reversed.
        Formula: (V[t] / V[t-months]) ** (12/months) - 1.
        Returns (ann_pct, latest_date, latest_value, value_N_months_ago) —
        the raw values let the UI show the exact formula, not just the
        final percentage."""
        if not series or len(series) < months + 1: return None, None, None, None
        cur, prior = series[0], series[months]
        if not prior['value']: return None, None, None, None
        ann = ((cur['value'] / prior['value']) ** (12 / months) - 1) * 100
        return round(ann, 1), cur['date'], cur['value'], prior['value']

    def _pre_shock_6mom_ann(series, shock_iso='2026-03-01'):
        """6-month trailing compound MoM, annualized, ending in last pre-shock
        observation. Formula: (V[pre] / V[pre+6]) ** 2 − 1.
        Returns (pct, pre_date, pre_value, prior_date, prior_value) or
        (None, None, None, None, None) — raw endpoints included so the UI
        can show the exact formula, not just the final percentage."""
        if not series: return None, None, None, None, None
        pre_idx = next((i for i, o in enumerate(series) if o['date'] < shock_iso), None)
        if pre_idx is None or len(series) < pre_idx + 7: return None, None, None, None, None
        pre_obs, prior_obs = series[pre_idx], series[pre_idx + 6]
        cur, prior = pre_obs['value'], prior_obs['value']
        if not prior: return None, None, None, None, None
        pct = round(((cur / prior) ** 2 - 1) * 100, 1)
        return pct, pre_obs['date'], cur, prior_obs['date'], prior

    def _mma_status(post_mma, pre_mma, expected_weeks, data_is_post_shock):
        """Returns (status, reason). Confirmation rule: latest post-shock MoM
        (annualized) vs pre-shock 6-MMA (annualized). Uses signed diff —
        inflation phases only confirm on acceleration (diff > 0)."""
        win = f'weeks {expected_weeks[0]}\u2013{expected_weeks[1]}'
        if post_mma is None:
            return 'awaiting_data', 'Insufficient post-shock history to compute MMA.'
        if pre_mma is None:
            return 'not_yet', 'Cannot compute pre-shock 6-MMA baseline (needs 7+ obs).'
        if not data_is_post_shock:
            return 'not_yet', f'Latest reading predates the Mar 2026 shock. Expected window: {win}.'
        diff = post_mma - pre_mma
        in_window     = expected_weeks[0] <= weeks <= expected_weeks[1]
        past_window   = weeks > expected_weeks[1]
        before_window = weeks < expected_weeks[0]
        if diff > 0.5 and before_window:
            return 'ahead', f'Moved +{diff:.1f}pp earlier than the expected window ({win}).'
        if diff > 1.5 and (in_window or past_window):
            return 'confirmed', (f'Post-shock pace {post_mma:+.1f}% ann. exceeds pre-shock 6-MMA {pre_mma:+.1f}% by +{diff:.1f}pp (>1.5pp threshold). '
                                 f'We are {"in" if in_window else "past"} the expected window ({win}).')
        if diff > 0.5 and (in_window or past_window):
            return 'emerging', (f'Early signal: +{diff:.1f}pp above pre-shock pace. '
                                f'Between 0.5 and 1.5pp = emerging. Window: {win}.')
        if diff < -0.5 and (in_window or past_window):
            return 'not_yet', (f'Decelerating vs pre-shock pace ({post_mma:.1f}% < {pre_mma:.1f}%). '
                               'Inflation phases only confirm on acceleration.')
        if in_window:
            return 'on_schedule', f'In expected window ({win}) but monthly pace matches pre-shock — no material move yet.'
        if before_window:
            return 'not_yet', f'Too early — expected window starts {win.split()[1]}.'
        return 'not_yet', f'Monthly pace matches pre-shock baseline. Window: {win}.'

    trans_mom_ann, trans_latest, trans_cur_val, trans_3mo_val = _latest_mom_ann(data.get('cpi_transport', []))
    trans_pre_mma, trans_mma_date, trans_mma_val, trans_mma_prior_date, trans_mma_prior_val = _pre_shock_6mom_ann(data.get('cpi_transport', []))
    food_mom_ann,  food_latest,  food_cur_val,  food_3mo_val  = _latest_mom_ann(data.get('cpi_food_away', []))
    food_pre_mma,  food_mma_date,  food_mma_val,  food_mma_prior_date,  food_mma_prior_val  = _pre_shock_6mom_ann(data.get('cpi_food_away', []))
    energy_mom_ann, energy_latest, energy_cur_val, energy_3mo_val = _latest_mom_ann(data.get('cpiengsl', []))
    energy_pre_mma, energy_mma_date, energy_mma_val, energy_mma_prior_date, energy_mma_prior_val = _pre_shock_6mom_ann(data.get('cpiengsl', []))

    def _mo_lbl(d):
        return datetime.datetime.strptime(d, '%Y-%m-%d').strftime("%b'%y") if d else ''

    def _base_effect_note(series, pre_yoy, cur_yoy, pre_mma, post_mma):
        """Compose a base-effect callout when the YoY change is big but the
        monthly pace hasn't actually accelerated above pre-shock. Looks up the
        year-ago index by DATE (not position) to dodge missing-month gaps."""
        if not series or pre_yoy is None or cur_yoy is None:
            return None
        if pre_mma is None or post_mma is None:
            return None
        yoy_delta = cur_yoy - pre_yoy
        mma_delta = post_mma - pre_mma
        if yoy_delta <= 1.5 or mma_delta >= 1.0:
            return None  # YoY isn't inflated relative to actual monthly pace
        cur_date = series[0]['date']  # e.g. '2026-03-01'
        target_mo = f"{int(cur_date[:4]) - 1}{cur_date[4:7]}"
        ya_obs = next((o for o in series if o['date'][:7] == target_mo), None)
        if not ya_obs:
            return None
        return (f"YoY jumped {pre_yoy}% \u2192 {cur_yoy}% (+{round(yoy_delta,1)}pp), "
                f"but this is largely a base effect: {_mo_lbl(ya_obs['date'])} index "
                f"{ya_obs['value']} was a local dip. Monthly pace is what matters.")

    core_cpi = vals.get('core_cpi_yoy', 2.5)
    umcsent = vals.get('umcsent', 56.6)
    saving = vals.get('saving_rate', 4.5)
    cc_del = vals.get('cc_delinq', 2.94)

    def _status(now, pre, expected_weeks, data_is_post_shock=False, move_threshold=0.15):
        """Determine phase status. Only confirm/emerge if data is post-shock.
        chg is SIGNED — positive = shock-consistent direction. Callers for drop-
        expected phases (sentiment, savings) negate both inputs. Opposite-direction
        moves never confirm (METHODOLOGY.md §1.4).

        move_threshold is the noise floor for the metric's natural units (pp for
        YoY series, $/gal for gasoline, index points for sentiment). Pass an
        explicit value per phase — the 0.15 default is only appropriate for
        $/gal-scale series; YoY % and index series have wider noise floors."""
        if now is None:
            return 'awaiting_data'
        if pre is None:
            return 'not_yet'
        if not data_is_post_shock:
            return 'not_yet'  # pre-shock data = baseline, can't confirm
        chg = now - pre
        in_window = expected_weeks[0] <= weeks <= expected_weeks[1]
        past_window = weeks > expected_weeks[1]
        before_window = weeks < expected_weeks[0]
        moved = chg > move_threshold
        if moved and before_window:
            return 'ahead'
        if moved and (in_window or past_window):
            # Confirmation gate stays an absolute floor (0.5 in natural units)
            # so phases with higher move_thresholds still confirm at the same
            # level the narrative copy advertises ($0.50/gal, 0.5pt UMich, etc.)
            return 'confirmed' if chg > 0.5 else 'emerging'
        return 'on_schedule' if in_window else 'not_yet'

    # Check which data readings are post-shock (date >= Mar 2026)
    shock = '2026-03-01'
    def _latest_date(key):
        s = data.get(key, [])
        return s[0].get('date', '') if s else ''

    gas_post     = _latest_date('gasoline') >= shock
    cpi_post     = _latest_date('cpi_all') >= shock
    umcsent_post = _latest_date('umcsent') >= shock
    saving_post  = _latest_date('psavert') >= shock

    # Now that `shock` is defined, resolve the MMA-phase statuses + reasons.
    trans_status, trans_reason = _mma_status(trans_mom_ann, trans_pre_mma, [4, 6],
                                             data_is_post_shock=(trans_latest or '') >= shock)
    energy_status, energy_reason = _mma_status(energy_mom_ann, energy_pre_mma, [6, 14],
                                               data_is_post_shock=(energy_latest or '') >= shock)
    food_status, food_reason = _mma_status(food_mom_ann, food_pre_mma, [12, 20],
                                           data_is_post_shock=(food_latest or '') >= shock)
    cc_post      = _latest_date('cc_delinq') >= shock

    def _threshold_math(pre_val, now_val, move_threshold, unit, inverted=False, confirm_threshold=0.5):
        """'math' block for _status()-style threshold phases, so the click-
        to-expand UI can render the exact formula (chg = now - pre vs
        threshold) with the real numbers that drove the status, not just
        the final status label."""
        if pre_val is None or now_val is None:
            return None
        return {
            "type": "threshold",
            "pre_val": pre_val, "now_val": now_val, "chg": round(now_val - pre_val, 4),
            "move_threshold": move_threshold, "confirm_threshold": confirm_threshold,
            "unit": unit, "inverted": inverted,
        }

    def _mma_math(cur_date, cur_val, val_3mo_ago, post_ann, mma_date, mma_val, mma_prior_date, mma_prior_val, pre_ann):
        """'math' block for _mma_status()-style phases — exposes both raw
        index values behind each compounding formula (post-shock 3-month
        annualized, pre-shock 6-month annualized) so the UI can show real
        numbers, not just the two final percentages."""
        if post_ann is None or pre_ann is None:
            return None
        return {
            "type": "mma",
            "cur_date": _mo_lbl(cur_date), "cur_val": cur_val, "val_3mo_ago": val_3mo_ago, "post_ann": post_ann,
            "mma_date": _mo_lbl(mma_date), "mma_val": mma_val,
            "mma_prior_date": _mo_lbl(mma_prior_date), "mma_prior_val": mma_prior_val, "pre_ann": pre_ann,
            "diff": round(post_ann - pre_ann, 1), "confirm_threshold": 1.5,
        }

    phases = [
        {"phase": "Pump Prices Spike", "expected": "Days 1\u201314", "expected_weeks": [0, 2],
         "metric": "Gasoline $/gal", "pre": gas_pre, "now": gas_now,
         "chg": round(gas_now - gas_pre, 2) if gas_now and gas_pre else None,
         "status": _status(gas_now, gas_pre, [0, 2], data_is_post_shock=gas_post,
                           move_threshold=0.15),  # $/gal \u2014 ~$0.05-0.10 weekly noise
         "source": "FRED GASREGW \u00b7 EIA weekly retail gasoline",
         "status_reason": (
             (f'Gasoline +${round(gas_now-gas_pre,2)}/gal (+{((gas_now-gas_pre)/gas_pre*100):.0f}%) vs pre-shock baseline — well beyond $0.50 confirmation threshold. Expected window: weeks 0\u20132.'
              ) if gas_now and gas_post and gas_pre else 'Awaiting weekly GASREGW release.'
         ),
         "note": f"FRED GASREGW: ${gas_pre:.2f} \u2192 ${gas_now:.2f}/gal (+{((gas_now-gas_pre)/gas_pre*100):.0f}%)" if gas_now and gas_post else "Awaiting FRED GASREGW weekly retail gasoline data",
         "commentary": (
             (f"Retail pumps moved within ~2 weeks of the WTI spike; +${round(gas_now-gas_pre,2)}/gal pass-through is roughly in line with the $0.24/gal-per-$10/bbl rule-of-thumb."
              ) if gas_now and gas_post and gas_pre else "Awaiting weekly GASREGW release."
         ),
         "math": _threshold_math(gas_pre, gas_now, 0.15, "$/gal"),
        },
        {"phase": "Transport & Freight Costs", "expected": "Weeks 4\u20136", "expected_weeks": [4, 6],
         "metric": "CPI Transportation Services YoY", "pre": cpi_trans_pre, "now": cpi_trans_yoy,
         "chg": round(cpi_trans_yoy - cpi_trans_pre, 1) if cpi_trans_yoy is not None else None,
         "status": trans_status, "status_reason": trans_reason,
         "source": "FRED CUSR0000SAS4 \u00b7 BLS CPI Transportation Services (monthly)",
         "base_effect_note": _base_effect_note(
             data.get('cpi_transport', []), cpi_trans_pre, cpi_trans_yoy,
             trans_pre_mma, trans_mom_ann
         ),
         "post_mom_ann": trans_mom_ann, "pre_6mma": trans_pre_mma,
         "detail": (f"{_mo_lbl(trans_latest)} {data.get('cpi_transport',[{}])[0].get('value','?')} vs {trans_3mo_val} 3mo ago \u00b7 post-shock {trans_mom_ann:+}% ann. \u00b7 pre-shock 6-MMA {trans_pre_mma:+}%"
                    if trans_mom_ann is not None and trans_pre_mma is not None else
                    "Awaiting CPI Transport Services history"),
         "note": (f"CPI Transportation Services at {cpi_trans_yoy}% YoY ({_mo_lbl(cpi_trans_date)})"
                  if cpi_trans_yoy is not None else "Awaiting CPI Transport Services data"),
         "commentary": (
             ("Airfare + auto insurance renewals + shipping passing through. "
              "Part of the YoY jump is base effect (Mar'25 trough); post-shock monthly pace is the cleaner signal."
             ) if trans_mom_ann is not None and trans_pre_mma is not None and trans_mom_ann > trans_pre_mma + 0.5 else
             ("Transport Services running at pre-shock pace \u2014 oil shock not yet visible in the monthly cadence."
              if trans_mom_ann is not None else
              "Needs 24 obs of CUSR0000SAS4 to compute post-shock vs pre-shock MMA.")),
         "math": _mma_math(trans_latest, trans_cur_val, trans_3mo_val, trans_mom_ann,
                            trans_mma_date, trans_mma_val, trans_mma_prior_date, trans_mma_prior_val, trans_pre_mma),
        },
        {"phase": "CPI Energy Prints", "expected": "Weeks 6\u201314", "expected_weeks": [6, 14],
         "metric": "CPI Energy YoY", "pre": 0.4, "now": cpi_energy_yoy,
         "chg": round(cpi_energy_yoy - 0.4, 1) if cpi_energy_yoy is not None else None,
         "status": energy_status, "status_reason": energy_reason,
         "source": "FRED CPIENGSL \u00b7 BLS CPI Energy (monthly)",
         "base_effect_note": _base_effect_note(
             data.get('cpiengsl', []), 0.4, cpi_energy_yoy,
             energy_pre_mma, energy_mom_ann
         ),
         "post_mom_ann": energy_mom_ann, "pre_6mma": energy_pre_mma,
         "detail": (f"{_mo_lbl(energy_latest)} vs 3mo ago \u00b7 post-shock {energy_mom_ann:+}% ann. \u00b7 pre-shock 6-MMA {energy_pre_mma:+}%"
                    if energy_mom_ann is not None and energy_pre_mma is not None else
                    "Awaiting CPI Energy history"),
         "note": f"CPI Energy at {cpi_energy_yoy:+}% YoY" if cpi_energy_yoy is not None else "Awaiting post-shock CPI release",
         "commentary": (
             ("Headline energy print absorbing the full WTI + gasoline spike \u2014 "
              "single largest monthly move in the tracker. Feeds directly into April headline CPI."
             ) if energy_mom_ann is not None and energy_pre_mma is not None and energy_mom_ann > energy_pre_mma + 5 else
             ("CPI Energy tracking oil gently \u2014 passthrough slower than expected."
              if energy_mom_ann is not None else
              "No post-shock CPI Energy release yet.")),
         "math": _mma_math(energy_latest, energy_cur_val, energy_3mo_val, energy_mom_ann,
                            energy_mma_date, energy_mma_val, energy_mma_prior_date, energy_mma_prior_val, energy_pre_mma),
        },
        {"phase": "Food & Services Inflation", "expected": "Months 3\u20135", "expected_weeks": [12, 20],
         "metric": "CPI Food Away YoY", "pre": food_away_pre, "now": food_away_yoy,
         "chg": round(food_away_yoy - food_away_pre, 1) if food_away_yoy is not None else None,
         "status": food_status, "status_reason": food_reason,
         "source": "FRED CUSR0000SEFV \u00b7 BLS CPI Food Away from Home (monthly)",
         "base_effect_note": _base_effect_note(
             data.get('cpi_food_away', []), food_away_pre, food_away_yoy,
             food_pre_mma, food_mom_ann
         ),
         "post_mom_ann": food_mom_ann, "pre_6mma": food_pre_mma,
         "detail": (f"{_mo_lbl(food_latest)} vs 3mo ago \u00b7 post-shock {food_mom_ann:+}% ann. \u00b7 pre-shock 6-MMA {food_pre_mma:+}%"
                    if food_mom_ann is not None and food_pre_mma is not None else
                    "Awaiting CPI Food Away history"),
         "note": (f"CPI Food Away at {food_away_yoy}% YoY ({_mo_lbl(food_away_date)})"
                  if food_away_yoy is not None else "Awaiting CPI Food Away data"),
         "commentary": (
             ("Restaurant prices decelerating slightly \u2014 menu changes typically lag oil by 3\u20135 months, "
              "so the first real test will be May\u2013June prints."
             ) if food_mom_ann is not None and food_pre_mma is not None and food_mom_ann < food_pre_mma + 0.5 else
             ("Food Away accelerating above pre-shock pace \u2014 menu pass-through arriving earlier than expected."
              if food_mom_ann is not None else
              "Needs CPI Food Away history for the MMA comparison.")),
         "math": _mma_math(food_latest, food_cur_val, food_3mo_val, food_mom_ann,
                            food_mma_date, food_mma_val, food_mma_prior_date, food_mma_prior_val, food_pre_mma),
        },
        {"phase": "Core Goods Inflation", "expected": "Months 5\u20138", "expected_weeks": [20, 32],
         "metric": "Core CPI YoY", "pre": 2.5, "now": core_cpi, "chg": round(core_cpi - 2.5, 1),
         "status": _status(core_cpi, 2.5, [20, 32], data_is_post_shock=cpi_post,
                           # Was 0.5 -- silently equal to _status()'s own hardcoded 0.5
                           # "confirmed" floor a few lines up, which made 'emerging'
                           # mathematically unreachable for this phase (moved implies
                           # chg>0.5, so the chg<=0.5 emerging branch could never be
                           # true). 0.3 matches BOTH this comment's own stated noise
                           # floor AND the project's canonical data/known_normal.json
                           # noise_floor_pp.core_cpi_yoy value -- found 2026-09-28 via
                           # a statistician review, confirmed by tracing the exact
                           # arithmetic, not just code smell.
                           move_threshold=0.3),  # pp YoY \u2014 Core CPI wiggles \u00b10.2-0.3pp month-to-month
         "source": "FRED CPILFESL \u00b7 BLS CPI ex-Food & Energy (monthly)",
         "status_reason": (
             f'Latest Core CPI reading predates the shock. First post-shock print will land within ~1 month of release.'
             if not cpi_post else
             (f'Core CPI {core_cpi}% vs 2.5% pre-shock ({round(core_cpi-2.5,1):+.1f}pp) \u2014 within the \u00b10.3pp noise floor for Core CPI YoY. Expected window: weeks 20\u201332 (months 5\u20138 post-shock), currently at week {weeks}.'
              if abs(core_cpi - 2.5) < 0.3 else
              f'Core CPI {core_cpi}% vs 2.5% pre-shock ({round(core_cpi-2.5,1):+.1f}pp) \u2014 beyond \u00b10.3pp noise floor{" but below the 0.5pp confirmation floor (emerging)" if abs(core_cpi - 2.5) < 0.5 else ""}. Expected window: weeks 20\u201332 (months 5\u20138), currently at week {weeks}.')
         ),
         "note": f"Core CPI at {core_cpi}% \u2014 {'data predates shock' if not cpi_post else 'energy input costs tracking'}",
         "commentary": "Manufacturing/chemicals absorb input costs over 5\u20138 months. Too early for this phase \u2014 energy input costs only began passing through in Mar'26 PPI.",
         "math": _threshold_math(2.5, core_cpi, 0.3, "pp"),
        },
        {"phase": "Consumer Sentiment Falls", "expected": "Weeks 2\u20136", "expected_weeks": [2, 6],
         "metric": "UMich Sentiment", "pre": 56.6, "now": umcsent, "chg": round(umcsent - 56.6, 1),
         "status": _status(-umcsent, -56.6, [2, 6], data_is_post_shock=umcsent_post,
                           move_threshold=0.5),  # index points \u2014 confirmation threshold cited in reason text below
         "source": "UMich Survey of Consumers (direct) \u00b7 prelim mid-month, final end-of-month",
         "status_reason": (
             f'UMich dropped from 56.6 to {umcsent} ({round(umcsent-56.6,1):+.1f}pt). Confirmation threshold: 0.5pt move. Expected window: weeks 2\u20136, currently at week {weeks}.'
             if umcsent_post else
             'Latest UMich reading predates the shock. Next prelim typically ~mid-month.'
         ),
         "note": f"UMich at {umcsent} \u2014 {'pre-shock baseline, awaiting Mar+ reading' if not umcsent_post else 'post-shock reading' + (' confirms decline' if umcsent < 55 else ', watching')}",
         "commentary": (
             ("Sharp drop in visible-inflation-sensitive households. Pump pain + media cycle around oil shock drove the print. "
              "UMich often overshoots relative to actual spending changes."
             ) if umcsent_post and umcsent is not None and umcsent < 55 else
             ("Sentiment holding relative to pre-shock \u2014 consumer psychology not yet reflecting the spike."
              if umcsent_post else
              "Awaiting first post-shock sentiment reading.")),
         "math": _threshold_math(56.6, umcsent, 0.5, "pt", inverted=True),
        },
        {"phase": "Savings Drawdown", "expected": "Months 2\u20134", "expected_weeks": [8, 16],
         "metric": "Personal Saving Rate", "pre": 4.5, "now": saving, "chg": round(saving - 4.5, 1),
         "status": _status(-saving, -4.5, [8, 16], data_is_post_shock=saving_post,
                           move_threshold=0.3),  # pp \u2014 saving rate moves \u00b10.2-0.3pp month-to-month
         "source": "FRED PSAVERT \u00b7 BEA Personal Saving Rate (monthly, ~1-mo lag)",
         "status_reason": (
             f'Latest PSAVERT reading ({_latest_date("psavert")}) is pre-shock. BEA releases with ~1-month lag, so the first post-shock print lands in ~May.'
             if not saving_post else
             f'Saving rate {saving}% vs 4.5% pre-shock ({round(saving-4.5,1):+.1f}pp). Expected window: weeks 8\u201316.'
         ),
         "note": f"Saving rate at {saving}% \u2014 {'pre-shock baseline' if not saving_post else 'stable so far' if saving >= 4.2 else 'declining'}",
         "commentary": (
             "PSAVERT lags ~1 month so current data is still pre-shock. The fuel-cost bite on take-home pay won't show until May\u2013Jun prints."
             if not saving_post else
             ("Saving rate compressing as expected \u2014 liquid buffer erosion underway."
              if saving < 4.2 else "Saving rate stable despite the pump hit; either absorbed via discretionary spending or income strong.")),
         "math": _threshold_math(4.5, saving, 0.3, "pp", inverted=True),
        },
        {"phase": "Delinquencies Climb", "expected": "Months 5\u201310", "expected_weeks": [20, 40],
         "metric": "CC 90+ DPD Rate", "pre": 2.94, "now": cc_del, "chg": round(cc_del - 2.94, 2),
         "status": _status(cc_del, 2.94, [20, 40], data_is_post_shock=cc_post,
                           move_threshold=0.15),  # pp \u2014 quarterly series, slow-moving, 0.1-0.2pp is signal
         "source": "NY Fed Household Debt & Credit Report \u00b7 CC 90+ DPD (quarterly)",
         "status_reason": (
             f'Latest CC 90+ DPD is quarterly (NY Fed HHDC), reading {_latest_date("cc_delinq")}. Pre-shock. Expected window: months 5\u201310 (weeks 20\u201340). First post-shock look is Q3\'26 release (~Nov\'26).'
             if not cc_post else
             f'CC delinquency {cc_del}% vs 2.94% pre-shock ({round(cc_del-2.94,2):+.2f}pp).'
         ),
         "note": f"CC delinquency at {cc_del}% \u2014 {'pre-shock data, too early' if not cc_post else 'monitoring for oil impact'}",
         "commentary": (
             "90+ DPD is quarterly (NY Fed HHDC) and lags 2\u20133 quarters. Current reading is pre-shock; first real look is Q3'26 release (Nov'26)."
             if not cc_post else
             "Credit stress surfacing earlier than typical; watch subprime segments first."),
         "math": _threshold_math(2.94, cc_del, 0.15, "pp"),
        },
    ]

    tracker = {
        "shock_date": "2026-03-01",
        "weeks_elapsed": weeks,
        "wti_pre": wti_pre, "wti_now": round(wti_now, 1), "wti_chg_pct": wti_chg,
        "phases": phases
    }

    new_json = json.dumps(tracker, separators=(', ', ':'), ensure_ascii=False)
    new_decl = f'const SHOCK_TRACKER = {new_json};'
    # Match the full declaration whether the current HTML has it on a single
    # line (typical — renderer writes single-line JSON) or multi-line.
    # Anchor on the trailing '// OIL_DAILY' comment that always follows.
    pattern = r'const SHOCK_TRACKER\s*=\s*\{[\s\S]*?\};(?=\s*\n\s*//\s*OIL_DAILY)'
    # Use lambda to avoid regex interpreting \u escapes in replacement string
    new_html, n = re.subn(pattern, lambda m: new_decl, html, count=1)
    if n:
        applied.append(f'SHOCK_TRACKER updated ({weeks} weeks, WTI ${wti_now:.0f})')
        html = new_html
    else:
        warnings.append('update_shock_tracker: SHOCK_TRACKER const not matched')
    return html


def render_outlook(html, ana):
    kpis    = ana.get('kpi_updates', {})
    posture = kpis.get('risk_posture', 'Neutral')
    regime  = kpis.get('macro_regime', 'Expansion')
    fed     = kpis.get('fed_bias',     'On Hold')

    # Posture/regime/bias are rendered from the briefing agent's output in
    # the page itself; the old patch_kpi targets no longer exist.

    # NB: outlook_body is generated by the briefing agent but no longer patched
    # onto the dashboard. The only class="stk-lead" element is the architecture
    # page hero (How the Dashboard Works) and patching it there clobbered the
    # static infra description every render. The Outlook tab's narrative comes
    # from tabs.gdp → patch_commentary below.

    txt = ana.get('tabs', {}).get('gdp', '')
    if txt: html = patch_commentary(html, 'gdp', txt)

    banks_txt = ana.get('tabs', {}).get('banks', '')
    if banks_txt: html = patch_commentary(html, 'banks', banks_txt)
    return html


def rebuild_kpi_strip(html, data, vals):
    """Rebuild the top-level KPIS array with latest values and MoM deltas."""

    def _mlbl(date_str):
        return datetime.datetime.strptime(date_str, '%Y-%m-%d').strftime("%b'%y")

    def _qlbl(date_str):
        """Quarter label for start-of-quarter dates (FRED convention).
        e.g. '2025-10-01' → "Q4'25", '2025-07-01' → "Q3'25"."""
        y, m = int(date_str[:4]), int(date_str[5:7])
        q = (m - 1) // 3 + 1
        return f"Q{q}'{y % 100:02d}"

    def _mom(series, precision=1, pct=False):
        """Return (current, prior, delta_str, delta_num) from newest-first monthly series."""
        if not series or len(series) < 2:
            return None, None, '', 0
        cur, prev = series[0]['value'], series[1]['value']
        if pct:
            # Both are already YoY %, compute the delta in pp
            d = round(cur - prev, precision)
        else:
            d = round(cur - prev, precision)
        sign = '+' if d > 0 else ''
        return cur, prev, f'{sign}{d}', d

    def _yoy_points(series, n=2, max_scan=6):
        """Newest-first list of {date, yoy} for the first n months (within
        the latest max_scan obs) that have a REAL year-ago observation,
        matched by calendar month. No positional fallback: when a year-ago
        month is missing (Oct 2025 CPI was never collected), comparing
        against series[12] gives a 13-month change mislabelled as YoY —
        exactly what put a fake "Headline CPI Oct'26 4.1%" on the strip
        (BLS published no Oct'26 12-month change). Fixed 2026-11-20."""
        if not series or len(series) < 13:
            return []
        by_ym = {}
        for obs in series:
            if obs.get('value') is None:
                continue
            od = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
            by_ym.setdefault((od.year, od.month), obs['value'])
        out = []
        for obs in series[:max_scan]:
            od = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
            ya = by_ym.get((od.year - 1, od.month))
            if ya and obs.get('value') is not None:
                out.append({'date': obs['date'],
                            'yoy': round((obs['value'] - ya) / ya * 100, 2)})
                if len(out) == n:
                    break
        return out

    def _yoy_pair(series):
        """(latest_yoy, prior_yoy) over months that have real year-ago data."""
        pts = _yoy_points(series, 2)
        if len(pts) < 2:
            return None, None
        return pts[0]['yoy'], pts[1]['yoy']

    def _gap_note(series, anchor_date):
        """Sub-line note when the newest index month has no publishable YoY."""
        if not series or series[0]['date'] == anchor_date:
            return ''
        mom = None
        if len(series) >= 2 and series[1]['value']:
            mom = (series[0]['value'] - series[1]['value']) / series[1]['value'] * 100
        m = _mlbl(series[0]['date'])
        mom_s = f"{m}: {mom:+.2f}% MoM, " if mom is not None else f"{m}: "
        return f"{mom_s}12-mo change not published (no year-ago index) · "

    def _mom_lead(series, anchor_date, name, yoy_cur, yoy_prev, prev_yoy_date):
        """ONE-TIME tile for a CPI series whose newest index month has no
        publishable YoY (Oct'26): shows only the ratio — the 3-month annualized
        pace (the trend number the missing YoY would have given) as the big
        number, the newest month's MoM as the up/down badge, no sub-line. All
        explanation lives in the note under the category chart (#cpi-gap-explain).
        Returns None when the newest month does have a YoY (or the 3M pace cannot
        be computed), so the caller builds the normal YoY-led tile — the strip
        reverts by itself. MoM at 1dp like BLS's release (0.35% -> +0.4%).
        metric 'cpiann': the validator keys on it; thresholds = the YoY ones."""
        if not series or series[0]['date'] == anchor_date:
            return None
        st = _cpi_gap_stats(series)
        if not st or st['ann3'] is None:
            return None
        cur = round(st['mom'], 1)
        return {'lbl': f"{name} {_mlbl(series[0]['date'])} · 3M Ann.", 'val': f"{st['ann3']:.1f}%",
                'metric': 'cpiann', 'delta': cur, 'chg': f'{cur:+.1f}% MoM',
                'inv': True, 'sub': ''}

    cards = []

    # Card order mirrors tab nav (Jobs → Wages → CPI → Consumer & PCE → Fed
    # Rates) so the strip reads top-to-bottom of the dashboard. Initial Claims
    # sits next to Jobs since both are labor-market timeliness signals.

    # 1. NFP Jobs (MoM change)  (up = good)
    payems = data.get('payems', [])
    if payems and len(payems) >= 3:
        cur_chg = round(payems[0]['value'] - payems[1]['value'])
        prev_chg = round(payems[1]['value'] - payems[2]['value'])
        d = cur_chg - prev_chg
        sign = '+' if d > 0 else ''
        lbl = f"Jobs {_mlbl(payems[0]['date'])}"
        cards.append({'lbl': lbl, 'val': f'{cur_chg:+.0f}K', 'metric': 'jobs',
                      'delta': d, 'chg': f'{sign}{d:.0f}K',
                      'sub': f"Prior: {prev_chg:+.0f}K ({_mlbl(payems[1]['date'])})"})

    # 2. Initial Claims (weekly)  (up = bad) — paired with Jobs
    icsa = data.get('icsa', [])
    if icsa and len(icsa) >= 2:
        cur, prev = icsa[0]['value'], icsa[1]['value']
        d = round(cur - prev)
        sign = '+' if d > 0 else ''
        lbl = f"Initial Claims {_mlbl(icsa[0]['date'])}"
        cards.append({'lbl': lbl, 'val': f'{cur/1000:.0f}K', 'metric': 'claims',
                      'delta': d, 'chg': f'{sign}{d/1000:.0f}K', 'inv': True,
                      'sub': f"Prior wk: {prev/1000:.0f}K ({_mlbl(icsa[1]['date'])})"})

    # 3. Unemployment  (up = bad)
    unrate = data.get('unrate', [])
    if unrate and len(unrate) >= 2:
        cur, prev, chg, d = _mom(unrate)
        lbl = f"Unemployment {_mlbl(unrate[0]['date'])}"
        cards.append({'lbl': lbl, 'val': f'{cur:.1f}%', 'metric': 'unemp',
                      'delta': d, 'chg': f'{chg}pp', 'inv': True,
                      'sub': f"Prior: {prev:.1f}% ({_mlbl(unrate[1]['date'])})"})

    # 3b. Sahm Rule — computed here, appended at end of strip (moved to tail
    # so the primary labor signals stay together at the front).
    _sahm_card = None
    if unrate and len(unrate) >= 15:
        recent3 = sum(o['value'] for o in unrate[:3]) / 3
        rolling = []
        for i in range(1, 13):
            window = unrate[i:i + 3]
            if len(window) == 3:
                rolling.append(sum(o['value'] for o in window) / 3)
        if rolling:
            min_prior = min(rolling)
            sahm = round(recent3 - min_prior, 2)
            sign = '+' if sahm > 0 else ''
            triggered = sahm >= 0.5
            _sahm_card = {'lbl': f"Sahm Rule {_mlbl(unrate[0]['date'])}",
                          'val': f'{sign}{sahm:.2f}pp',
                          'metric': 'unemp',
                          'delta': sahm, 'chg': 'TRIGGERED' if triggered else 'OK',
                          'inv': True,
                          'sub': f"3M avg {recent3:.2f}% − 12M low {min_prior:.2f}% · trigger ≥ +0.5pp"}

    # 4. Wages — Atlanta Fed Wage Growth Tracker 3MMA (up = good). Value is
    # already YoY % for continuously-employed workers. Falls back to AHETPI-YoY
    # only when the new series hasn't been collected yet.
    atl_wgt = data.get('wage_growth_atl', [])
    ahetpi = data.get('ahetpi', [])
    if atl_wgt and len(atl_wgt) >= 2:
        cur, prev = atl_wgt[0]['value'], atl_wgt[1]['value']
        d = round(cur - prev, 2)
        sign = '+' if d > 0 else ''
        lbl = f"Wage Growth {_mlbl(atl_wgt[0]['date'])}"
        cards.append({'lbl': lbl, 'val': f'{cur:.1f}%', 'metric': 'wages',
                      'delta': d, 'chg': f'{sign}{d:.1f}pp',
                      'sub': f"Prior: {prev:.1f}% ({_mlbl(atl_wgt[1]['date'])}) · Atlanta Fed WGT 3MMA"})
    elif ahetpi and len(ahetpi) >= 14:
        yoy_cur, yoy_prev = _yoy_pair(ahetpi)
        if yoy_cur is not None and yoy_prev is not None:
            d = round(yoy_cur - yoy_prev, 2)
            sign = '+' if d > 0 else ''
            lbl = f"Wage Growth {_mlbl(ahetpi[0]['date'])}"
            cards.append({'lbl': lbl, 'val': f'{yoy_cur:.1f}%', 'metric': 'wages',
                          'delta': d, 'chg': f'{sign}{d:.1f}pp',
                          'sub': f"Prior: {yoy_prev:.1f}% ({_mlbl(ahetpi[1]['date'])}) · BLS AHETPI"})

    # 5. CPI YoY — anchored to the latest month with a real year-ago value.
    # If the newest index month has none (Oct'26: Oct'25 never collected),
    # the tile shows the latest publishable YoY under ITS month and notes the
    # newer month's MoM instead of inventing a 12-month figure.
    cpi = data.get('cpi_all', [])
    if cpi and len(cpi) >= 14:
        pts = _yoy_points(cpi, 3)
        if len(pts) >= 2:
            yoy_cur, yoy_prev = pts[0]['yoy'], pts[1]['yoy']
            anchor = pts[0]['date']
            ai = next(i for i, o in enumerate(cpi) if o['date'] == anchor)
            mom_pct = None
            if ai + 1 < len(cpi) and cpi[ai + 1]['value']:
                mom_pct = round((cpi[ai]['value'] - cpi[ai + 1]['value']) / cpi[ai + 1]['value'] * 100, 2)
            avg3m = round(sum(p['yoy'] for p in pts) / len(pts), 1) if len(pts) == 3 else None
            d = round(yoy_cur - yoy_prev, 2)
            sign = '+' if d > 0 else ''
            lbl = f"Headline CPI {_mlbl(anchor)}"
            gap = _gap_note(cpi, anchor)
            # With a gap note the newest month's MoM is already shown; a second
            # (anchor-month) MoM would just be confusing.
            mom_str = f"MoM: {mom_pct:+.2f}% · " if (mom_pct is not None and not gap) else ""
            avg3m_str = f" · 3M avg: {avg3m:.1f}%" if avg3m is not None else ""
            _lead = _mom_lead(cpi, anchor, 'Headline CPI', yoy_cur, yoy_prev, pts[1]['date'])
            if _lead:
                cards.append(_lead)
            else:
                cards.append({'lbl': lbl, 'val': f'{yoy_cur:.1f}%', 'metric': 'cpi',
                              'delta': d, 'chg': f'{sign}{d:.1f}pp', 'inv': True,
                              'sub': f"{gap}{mom_str}YoY: {yoy_cur:.1f}%{avg3m_str} · Prior: {yoy_prev:.1f}% ({_mlbl(pts[1]['date'])})"})

    # 6. Core CPI YoY (ex Food & Energy, FRED CPILFESL)  (up = bad)
    # Replaced Core PCE here: Core CPI prints ~30 days earlier than Core PCE
    # and uses the same reference month as the Headline CPI tile above it,
    # making the headline/core split immediately comparable on the strip.
    cpi_core = data.get('cpi_core', [])
    if cpi_core and len(cpi_core) >= 14:
        pts = _yoy_points(cpi_core, 2)
        if len(pts) >= 2:
            yoy_cur, yoy_prev = pts[0]['yoy'], pts[1]['yoy']
            d = round(yoy_cur - yoy_prev, 2)
            sign = '+' if d > 0 else ''
            lbl = f"Core CPI {_mlbl(pts[0]['date'])}"
            _lead = _mom_lead(cpi_core, pts[0]['date'], 'Core CPI', yoy_cur, yoy_prev, pts[1]['date'])
            if _lead:
                cards.append(_lead)
            else:
                cards.append({'lbl': lbl, 'val': f'{yoy_cur:.1f}%', 'metric': 'cpi',
                              'delta': d, 'chg': f'{sign}{d:.1f}pp', 'inv': True,
                              'sub': f"{_gap_note(cpi_core, pts[0]['date'])}Ex Food & Energy · Prior: {yoy_prev:.1f}% ({_mlbl(pts[1]['date'])})"})

    # 7. Core PCE YoY (FRED PCEPILFE — Fed's 2% target gauge)  (up = bad)
    # Both core measures shown side-by-side: CPI (slot 6) prints faster;
    # PCE (slot 7) is what the Fed actually targets. Headline PCE moved to PCE tab.
    pce_core = data.get('pce_core', [])
    if pce_core and len(pce_core) >= 14:
        yoy_cur, yoy_prev = _yoy_pair(pce_core)
        if yoy_cur is not None and yoy_prev is not None:
            d = round(yoy_cur - yoy_prev, 2)
            sign = '+' if d > 0 else ''
            lbl = f"Core PCE {_mlbl(pce_core[0]['date'])}"
            cards.append({'lbl': lbl, 'val': f'{yoy_cur:.1f}%', 'metric': 'pce',
                          'delta': d, 'chg': f'{sign}{d:.1f}pp', 'inv': True,
                          'sub': f"Fed 2% target · Prior: {yoy_prev:.1f}% ({_mlbl(pce_core[1]['date'])})"  })

    # 8. Consumer Sentiment (UMich)  (up = good)
    umcsent = data.get('umcsent', [])
    if umcsent and len(umcsent) >= 2:
        cur_s, prev_s, chg_s, d_s = _mom(umcsent)
        # Year-ago by calendar month, never umcsent[12] (a gap shifts rows).
        _ya_d = f"{int(umcsent[0]['date'][:4]) - 1}{umcsent[0]['date'][4:7]}"
        _ya = next((o for o in umcsent if o['date'][:7] == _ya_d and o.get('value') is not None), None)
        yoy_s = round(cur_s - _ya['value'], 1) if _ya else None
        lbl = f"UMich Sentiment {_mlbl(umcsent[0]['date'])}"
        yoy_str = f" · YoY: {yoy_s:+.1f}" if yoy_s is not None else ""
        # Surface prelim/final flag from UMich direct feed so the KPI can badge it.
        badge = 'PRELIM' if umcsent[0].get('status') == 'preliminary' else None
        cards.append({'lbl': lbl, 'val': f'{cur_s:.1f}', 'metric': 'umcsent',
                      'delta': d_s, 'chg': f'{chg_s}', 'badge': badge,
                      'sub': f"MoM: {chg_s}{yoy_str} · Prior: {prev_s:.1f} ({_mlbl(umcsent[1]['date'])})"})

    # 9. Debt Service Ratio (TDSP)  (up = bad). TDSP is QUARTERLY (FRED
    # stores with start-of-quarter date — 2025-10-01 = Q4 2025), so use
    # _qlbl here instead of _mlbl.
    tdsp = data.get('tdsp', [])
    if tdsp and len(tdsp) >= 2:
        cur_t, prev_t, chg_t, d_t = _mom(tdsp)
        lbl = f"Debt Service Ratio {_qlbl(tdsp[0]['date'])}"
        cards.append({'lbl': lbl, 'val': f'{cur_t:.1f}%', 'metric': 'dsr',
                      'delta': d_t, 'chg': f'{chg_t}pp', 'inv': True,
                      'sub': f"% of disp. income · Prior: {prev_t:.1f}% ({_qlbl(tdsp[1]['date'])})"})

    # 10. Fed Funds Rate
    ffr = data.get('ffr')
    if ffr and isinstance(ffr, dict):
        v = ffr['value']
        # Derive FOMC target range from effective rate (round down to nearest 0.25)
        lower = math.floor(v * 4) / 4
        upper = lower + 0.25
        lbl = f"Fed Funds {_mlbl(ffr['date'])}"
        cards.append({'lbl': lbl, 'val': f'{v:.2f}%', 'metric': 'rate',
                      'delta': 0, 'chg': '',
                      'sub': f"FOMC range: {lower:.2f}–{upper:.2f}% · Effective rate"})

    # 11. 10Y Treasury
    dgs10 = data.get('dgs10')
    dgs2 = data.get('dgs2')
    if dgs10 and isinstance(dgs10, dict):
        spr = ''
        if dgs2 and isinstance(dgs2, dict):
            bp = round((dgs10['value'] - dgs2['value']) * 100)
            spr = f" · 2Y: {dgs2['value']:.2f}% · Spread: {bp:+d}bp"
        lbl = f"10Y Treasury {_mlbl(dgs10['date'])}"
        cards.append({'lbl': lbl, 'val': f'{dgs10["value"]:.2f}%', 'metric': 'rate',
                      'delta': 0, 'chg': '',
                      'sub': f"Daily{spr}"})

    # Sahm Rule appended last — it's a derived recession-watch signal, not a
    # primary data point, so it sits at the tail rather than interrupting the
    # core labor cluster (Jobs / Claims / Unemployment).
    if _sahm_card is not None:
        cards.append(_sahm_card)

    if not cards:
        return html

    # Inject as JS
    cards_json = json.dumps(cards, separators=(', ', ':'))
    pattern = r'const KPIS\s*=\s*\[[\s\S]*?\];'
    new_decl = f'const KPIS = {cards_json};'
    new_html, n = re.subn(pattern, lambda m: new_decl, html, count=1)
    if n:
        applied.append(f'KPIS rebuilt ({len(cards)} cards with MoM deltas)')
        return new_html
    else:
        warnings.append('rebuild_kpi_strip: KPIS array not matched')
        return html


# Field order for the JS literal inside BANK_COMMENTARY —
# must match the consumption pattern in index.html's bank-card template.
_BANK_JS_FIELDS = ('bank', 'ceo', 'ticker', 'color', 'date', 'quote',
                   'economy', 'lending', 'cards_loans', 'macro', 'src',
                   'tech_ai', 'credit', 'outlook')


def update_bank_cards(html):
    """Rebuild BANK_COMMENTARY from data/bank_earnings.json.

    Pending gating: banks with status=='pending' or no actual_report_date
    get a '(pending)' suffix on the displayed date. Field contents are written
    verbatim from the JSON — per CLAUDE.md's factuality rule, whoever edits
    bank_earnings.json is responsible for sourcing every quoted string.
    """
    if not BANK_FILE.exists():
        warnings.append('update_bank_cards: data/bank_earnings.json not found — skipping')
        return html

    bank_data = json.loads(BANK_FILE.read_text(encoding='utf-8'))
    today = datetime.date.today().isoformat()

    new_entries = []
    reported = 0
    for b in bank_data.get('banks', []):
        actual = b.get('actual_report_date', '')
        expected = b.get('expected_report_date', '')
        status = (b.get('status') or '').lower()
        is_pending = (status == 'pending') or not actual or (expected > today and not actual)
        if not is_pending:
            reported += 1

        date_display = b.get('date') or expected or ''
        if is_pending and '(pending)' not in date_display.lower():
            date_display = f'{expected} (pending)' if expected else 'pending'

        entry = {}
        for k in _BANK_JS_FIELDS:
            if k == 'date':
                entry[k] = date_display
            elif k in b:
                entry[k] = b[k]
        new_entries.append(entry)

    new_json = json.dumps(new_entries, ensure_ascii=False, separators=(',', ':'))
    new_decl = f'const BANK_COMMENTARY = {new_json};'
    # Match both multi-line original and single-line renderer output.
    pattern = re.compile(r'const BANK_COMMENTARY\s*=\s*\[[\s\S]*?\n?\];')
    # Lambda replacement avoids regex backref interpretation of \u escapes.
    new_html, n = re.subn(pattern, lambda m: new_decl, html, count=1)
    if n:
        applied.append(f'BANK_COMMENTARY rebuilt ({len(new_entries)} banks, {reported} reported)')
        return new_html
    warnings.append('update_bank_cards: BANK_COMMENTARY pattern not matched')
    return html


def update_meta(html):
    today = datetime.date.today().strftime('%B %d, %Y')
    utc   = datetime.datetime.utcnow().strftime('%H:%M UTC')
    new_h = re.sub(
        r'(GitHub Actions — Cron trigger: ).*?(?=</span>|<)',
        rf'\g<1>Weekly Sat 8am ET + Monthly 2nd Sat — Last run: {today} {utc}',
        html, count=1
    )
    if new_h != html: applied.append('trigger_timestamp'); html = new_h
    return html


# ── MAIN ──────────────────────────────────────────────────────────────

def render():
    print('[Agent 4 — Renderer] Starting...')

    for f in (HTML_FILE, RAW_FILE, SIG_FILE):
        if not f.exists(): print(f'ERROR: {f.name} missing'); sys.exit(1)

    html = HTML_FILE.read_text(encoding='utf-8')
    raw  = json.loads(RAW_FILE.read_text())
    sig  = json.loads(SIG_FILE.read_text())
    ana  = json.loads(ANA_FILE.read_text()) if ANA_FILE.exists() else {}

    data = raw.get('data', {})
    vals = sig.get('values', {})
    tabs = ana.get('tabs', {})

    # Merge manual overrides (for data not yet on FRED). Shared with the
    # validator so both see identical inputs.
    from _overrides import apply_overrides
    for key, n in apply_overrides(data, OVR_FILE).items():
        print(f'  ✅ Override: added {n} entry(ies) to {key}')

    # Rebuild all chart arrays from historical data (2000+)
    try:
        html = rebuild_charts(html, data)
        print('  \u2705 Chart history rebuild')
    except Exception as e:
        errors.append(f'rebuild_charts: {e}')
        print(f'  \u274c Chart history rebuild: {e}')

    # Rebuild top KPI strip with MoM comparisons
    try:
        html = rebuild_kpi_strip(html, data, vals)
        print('  \u2705 KPI strip (MoM deltas)')
    except Exception as e:
        errors.append(f'rebuild_kpi_strip: {e}')
        print(f'  \u274c KPI strip: {e}')

    sections = [
        ('Rates/Yields', render_rates),
        ('Spreads',      render_spreads),
        ('Labor',        render_labor),
        ('Inflation',    render_inflation),
        ('Housing',      render_housing),
        ('Oil',          render_oil),
    ]
    for name, fn in sections:
        try:
            html = fn(html, data, vals, tabs)
            print(f'  \u2705 {name}')
        except Exception as e:
            errors.append(f'{name}: {e}')
            print(f'  \u274c {name}: {e}')

    if ana:
        try:
            html = render_outlook(html, ana)
            print('  \u2705 Outlook/KPIs')
        except Exception as e:
            errors.append(f'Outlook: {e}')

    try:
        html = update_bank_cards(html)
        print('  \u2705 Bank Earnings Cards')
    except Exception as e:
        errors.append(f'Bank Earnings: {e}')
        print(f'  \u274c Bank Earnings: {e}')

    html = update_meta(html)

    # Write version.json and sync BUILD_V in index.html for cache-busting
    build_v = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_file = ROOT / 'version.json'
    ver_file.write_text(json.dumps({"v": build_v}), encoding='utf-8')
    html = re.sub(r'var BUILD_V\s*=\s*"[^"]*"', f'var BUILD_V = "{build_v}"', html)

    # VALIDATION_REPORT is no longer inlined — dashboard fetches
    # data/validation_report.json at runtime (see METHODOLOGY.md §5).

    HTML_FILE.write_text(html, encoding='utf-8')

    # ── Revision detection: flag when source data changed key values ──
    revisions = []
    def _check_revision(label, computed, html_pattern):
        """Compare computed value against what's in the HTML after patching."""
        m = re.search(html_pattern, html)
        if m and computed is not None:
            in_html = float(m.group(1))
            if abs(in_html - computed) > 0.15:
                revisions.append(f'{label}: HTML={in_html}, Source={computed} (Δ={computed-in_html:+.1f})')

    # Check key indicators for revision drift.
    # Unemployment's raw series value IS the KPI-displayed percent, so it
    # compares directly. CPI's raw series (cpi_all) is the index level
    # (~332), not a percent — comparing it to a "X%" KPI tile always fires
    # a false positive regardless of real data (Δ is always ~328pp). Use
    # the already-computed YoY percent (vals['cpi_yoy']) instead, which is
    # the same unit the KPI tile actually displays.
    # [^{}]*? (not .*?) keeps the match inside one KPI tile object — the
    # lazy .*? previously crossed object boundaries and paired a "val" from
    # an unrelated tile with the next "metric":"cpi"/"unem" it found anywhere
    # later in the HTML, regardless of which tile that metric actually
    # belonged to (root cause of the 328pp-off false positive above).
    s = data.get('unrate', [])
    if s:
        _check_revision('Unemployment latest', s[0]['value'],
                       r'"val":"([\d.]+)%"[^{}]*?"metric":"unem"')
    if vals.get('cpi_yoy') is not None:
        _check_revision('CPI latest', vals['cpi_yoy'],
                       r'"val":"([\d.]+)%"[^{}]*?"metric":"cpi"')
    prev_yr = datetime.date.today().year - 1
    wti_a = data.get('wti_annual', [])
    for obs in (wti_a if isinstance(wti_a, list) else []):
        if int(obs['date'][:4]) == prev_yr:
            _check_revision(f'WTI {prev_yr} avg', round(obs['value'], 1),
                           rf'Full Year {prev_yr} Avg[^}}]*val:"\$([\d.]+)"')

    if revisions:
        print(f'  🔄 REVISIONS DETECTED ({len(revisions)}):')
        for r in revisions:
            print(f'     → {r}')

    print(f'[Agent 4] Done — {len(applied)} patches, {len(errors)} errors, {len(warnings)} warnings | {HTML_FILE.stat().st_size:,} bytes')
    for a in applied:  print(f'  ✅ {a}')
    for e in errors:   print(f'  ⚠  {e}')
    for w in warnings: print(f'  ℹ  {w}')

    # Exit 1 only on hard errors, not on missing KPI labels
    hard_errors = [e for e in errors if 'missing' in e.lower() or 'ERROR' in e]
    return len(hard_errors) == 0


if __name__ == '__main__':
    sys.exit(0 if render() else 1)
