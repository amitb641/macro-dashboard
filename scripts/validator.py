#!/usr/bin/env python3
"""
Agent 6 — VALIDATOR (unified data + visual quality)
Independent quality agent. Runs after the renderer (Agent 4).
Four-pass validation:
  1. Internal consistency — compares index.html values vs raw_data.json
  2. Source verification — fresh API spot-checks against FRED/BLS
  3. Staleness detection — flags data beyond expected publication lags
  4. Visual QA — DOM-based checks via headless Chromium (if available)
Outputs: data/validation_report.json
Exit code: 0 = pass, 1 = critical divergences found
"""

import os, json, re, datetime, sys, time
from pathlib import Path

try:
    import requests
except ImportError:
    print("pip install requests"); sys.exit(1)

ROOT      = Path(__file__).parent.parent
HTML_FILE = ROOT / 'index.html'
RAW_FILE  = ROOT / 'data' / 'raw_data.json'
SIG_FILE  = ROOT / 'data' / 'signals.json'
RPT_FILE  = ROOT / 'data' / 'validation_report.json'

FRED_KEY  = os.environ.get('FRED_API_KEY', '')
BLS_KEY   = os.environ.get('BLS_API_KEY', '')

# Offline smoke tests set this so validate() doesn't spin up a real
# Playwright/Chromium session against the live index.html and repo-root
# data/screenshots + data/visual_qa_report.json (visual_qa.py and
# visual_review.py resolve their own paths from repo ROOT, independent
# of this module's ROOT/HTML_FILE, so redirecting those isn't enough —
# skip the passes entirely instead). Full visual coverage still runs via
# the dedicated visual_qa.py / visual_review.py CI steps.
SKIP_VISUAL_CHECKS = os.environ.get('MACRO_SKIP_VISUAL_QA', '') == '1'

# ── Tolerance thresholds ──────────────────────────────────────────────
# How much divergence to allow before flagging (accounts for rounding)
TOLERANCES = {
    'rate':       0.05,   # percentage points (e.g. unemployment, CPI YoY)
    'index':      0.5,    # index level (CPI, PCE indices)
    'jobs':       5,      # thousands (payroll MoM)
    'price':      0.5,    # dollars (oil)
    'default':    0.2,    # catch-all
}

# Severity: how many checks must fail for exit code 1
CRITICAL_THRESHOLD = 3


# ═══════════════════════════════════════════════════════════════════════
# PASS 1: INTERNAL CONSISTENCY
#   Compare index.html rendered values against raw_data.json source
# ═══════════════════════════════════════════════════════════════════════

def _extract_js_const(html, var_name):
    """Extract a JS const object/array from HTML as a Python object."""
    pattern = rf'const {var_name}\s*=\s*(\{{[\s\S]*?\}}|\[[\s\S]*?\]);'
    m = re.search(pattern, html)
    if not m:
        return None
    raw = m.group(1)
    # Try parsing as-is first (already valid JSON from renderer's _inject_const)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    # Fallback: Convert JS to JSON-ish: handle unquoted keys, trailing commas
    raw = re.sub(r'(?<=[{,\n])\s*([a-zA-Z_]\w*)\s*:', r'"\1":', raw)
    raw = re.sub(r',\s*([}\]])', r'\1', raw)
    # Only replace single quotes if no double-quoted strings contain them
    if "\"" not in raw or "'" not in raw:
        raw = raw.replace("'", '"')
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _yoy_from_index(series, n=1):
    """Compute YoY % for the nth most recent month from index series (newest-first).
    Uses calendar-month matching to handle data gaps."""
    if not series or len(series) < 13 + n:
        return None
    obs = series[n - 1]
    d = datetime.datetime.strptime(obs['date'], '%Y-%m-%d')
    # Find same month, year ago
    for prev in series:
        pd = datetime.datetime.strptime(prev['date'], '%Y-%m-%d')
        if pd.year == d.year - 1 and pd.month == d.month:
            if prev['value'] == 0:
                return None
            return round((obs['value'] - prev['value']) / prev['value'] * 100, 1)
    return None


def check_internal(html, data, sig_vals):
    """Compare dashboard HTML against raw_data.json. Returns list of findings."""
    findings = []

    def _check(label, html_val, source_val, tol_key='default', severity='warning'):
        if html_val is None or source_val is None:
            return
        tol = TOLERANCES.get(tol_key, TOLERANCES['default'])
        diff = abs(float(html_val) - float(source_val))
        if diff > tol:
            findings.append({
                'check': label,
                'html_value': html_val,
                'source_value': source_val,
                'difference': round(diff, 3),
                'tolerance': tol,
                'severity': severity if diff > tol * 3 else 'warning',
                'pass': False,
            })
        else:
            findings.append({
                'check': label,
                'html_value': html_val,
                'source_value': source_val,
                'difference': round(diff, 3),
                'tolerance': tol,
                'severity': 'ok',
                'pass': True,
            })

    # ── CPI_MONTHLY vs raw CPI index ──
    cpi_monthly = _extract_js_const(html, 'CPI_MONTHLY')
    cpi_all = data.get('cpi_all', [])
    if cpi_monthly and cpi_all and len(cpi_all) >= 14:
        html_headline = cpi_monthly.get('headline', [])
        if html_headline:
            source_yoy = _yoy_from_index(cpi_all, 1)
            _check('CPI headline YoY (latest)', html_headline[-1], source_yoy, 'rate')

    cpi_core = data.get('cpi_core', [])
    if cpi_monthly and cpi_core and len(cpi_core) >= 14:
        html_core = cpi_monthly.get('core', [])
        if html_core:
            source_core = _yoy_from_index(cpi_core, 1)
            _check('CPI core YoY (latest)', html_core[-1], source_core, 'rate')

    # ── PCE_MONTHLY vs raw PCE index ──
    pce_monthly = _extract_js_const(html, 'PCE_MONTHLY')
    pce = data.get('pce', [])
    pce_core = data.get('pce_core', [])
    if pce_monthly and pce and len(pce) >= 14:
        html_pce_hl = pce_monthly.get('headline', [])
        if html_pce_hl:
            source_pce = _yoy_from_index(pce, 1)
            _check('PCE headline YoY (latest)', html_pce_hl[-1], source_pce, 'rate')
    if pce_monthly and pce_core and len(pce_core) >= 14:
        html_pce_core = pce_monthly.get('core', [])
        if html_pce_core:
            source_pce_core = _yoy_from_index(pce_core, 1)
            _check('PCE core YoY (latest)', html_pce_core[-1], source_pce_core, 'rate')

    # ── U_MONTHLY vs raw unemployment ──
    u_monthly = _extract_js_const(html, 'U_MONTHLY')
    unrate = data.get('unrate', [])
    if u_monthly and unrate:
        html_u = u_monthly.get('data', [])
        if html_u:
            _check('Unemployment rate (latest)', html_u[-1], unrate[0]['value'], 'rate')

    # ── NFP_VS_ADP BLS vs PAYEMS ──
    nfp_vs_adp = _extract_js_const(html, 'NFP_VS_ADP')
    payems = data.get('payems', [])
    if nfp_vs_adp and payems and len(payems) >= 2:
        html_bls = nfp_vs_adp.get('bls', [])
        if html_bls:
            source_nfp = round(payems[0]['value'] - payems[1]['value'])
            _check('NFP BLS MoM (latest)', html_bls[-1], source_nfp, 'jobs')

        # ── ADP history vs source, matched by month label ──
        # NFP_VS_ADP's ADP values were once preserved by array position, so
        # each month the window advanced they slid under the wrong month
        # (found 2026-11-20). Check every month against FRED ADPMNUSNERSA.
        html_adp = nfp_vs_adp.get('adp', [])
        html_lbl = nfp_vs_adp.get('labels', [])
        adp_src = {datetime.datetime.strptime(o['date'], '%Y-%m-%d').strftime("%b'%y"): o['value']
                   for o in data.get('adp_monthly', []) if o.get('value') is not None}
        if html_adp and html_lbl and adp_src:
            for lbl, v in zip(html_lbl, html_adp):
                if lbl in adp_src:
                    _check(f'ADP {lbl}', v, adp_src[lbl], 'jobs')
        elif html_adp and not adp_src:
            findings.append({
                'check': 'ADP source (ADPMNUSNERSA)',
                'html_value': f'{sum(1 for v in html_adp if v is not None)}/{len(html_adp)} months populated',
                'source_value': 'adp_monthly missing from raw_data',
                'severity': 'warning',
                'pass': False,
                'note': 'ADP not collected this run; renderer kept prior values by label',
            })

    # ── KPI strip values ──
    kpis_match = re.search(r'const KPIS\s*=\s*(\[[\s\S]*?\]);', html)
    if kpis_match and sig_vals:
        # Check unemployment KPI
        unemp_kpi = re.search(r'"metric":"unemp"[^}]*"val":"([\d.]+)%"', html)
        if unemp_kpi and 'unrate' in sig_vals:
            _check('KPI Unemployment', float(unemp_kpi.group(1)), sig_vals['unrate'], 'rate')

        # Check CPI KPI
        cpi_kpi = re.search(r'"metric":"cpi"[^}]*"val":"([\d.]+)%"', html)
        if cpi_kpi and 'cpi_yoy' in sig_vals:
            _check('KPI CPI YoY', float(cpi_kpi.group(1)), sig_vals['cpi_yoy'], 'rate')

        # Check Core PCE KPI
        pce_kpi = re.search(r'"metric":"pce"[^}]*"val":"[+]?([\d.]+)%"', html)
        if pce_kpi and 'core_pce_yoy' in sig_vals:
            _check('KPI Core PCE', float(pce_kpi.group(1)), sig_vals['core_pce_yoy'], 'rate')

    # ── Oil tiles vs OIL_ANNUAL ──
    oil_annual = _extract_js_const(html, 'OIL_ANNUAL')
    wti_annual = data.get('wti_annual', [])
    if oil_annual and wti_annual:
        html_wti_vals = oil_annual.get('wti', [])
        if html_wti_vals:
            # Check last completed year
            prev_yr = datetime.date.today().year - 1
            for obs in wti_annual:
                if isinstance(obs, dict) and int(obs['date'][:4]) == prev_yr:
                    _check(f'OIL_ANNUAL WTI {prev_yr}', html_wti_vals[-1],
                           round(obs['value'], 1), 'price')
                    break

    # ── HOUSING_MONTHLY Case-Shiller vs raw ──
    housing = _extract_js_const(html, 'HOUSING_MONTHLY')
    cs_hpi = data.get('cs_hpi', [])
    if housing and cs_hpi and len(cs_hpi) >= 14:
        # Mortgage-only trailing months are null (Case-Shiller lags ~2 months;
        # renderer stopped forward-filling 2026-11-20) — compare the last real point.
        html_cs = [v for v in housing.get('caseShiller', []) if v is not None]
        if html_cs:
            source_cs = _yoy_from_index(cs_hpi, 1)
            _check('Case-Shiller YoY (latest)', html_cs[-1], source_cs, 'rate')

    # ── FC_MACRO actuals ──
    fc_match = re.search(r'const FC_MACRO\s*=\s*\{[\s\S]*?\};', html)
    if fc_match and unrate:
        prev_yr = datetime.date.today().year - 1
        # Check unemployment actual
        act_match = re.search(rf'act{str(prev_yr)[2:]}:\s*\[([^\]]+)\]', fc_match.group(0))
        if act_match:
            vals = [float(v.strip()) for v in act_match.group(1).split(',')]
            if len(vals) >= 2:
                # vals[1] = unemployment
                for obs in unrate:
                    yr, mo = int(obs['date'][:4]), int(obs['date'][5:7])
                    if yr == prev_yr and mo == 12:
                        _check(f'FC_MACRO unemployment {prev_yr}', vals[1], obs['value'], 'rate')
                        break

    # ── Chart data completeness — catch sparse/empty series ──
    # ALL chart constants injected by renderer — comprehensive coverage
    CHART_CONSTS = [
        # Monthly charts
        'CPI_MONTHLY', 'PCE_MONTHLY', 'U_MONTHLY', 'NFP_VS_ADP',
        'HOUSING_MONTHLY', 'OIL_MONTHLY', 'SAVING_MONTHLY', 'UMCSENT_MONTHLY',
        # Annual charts
        'U_ANNUAL', 'CPI_ANNUAL', 'PCE_ANNUAL', 'WAGE_ANNUAL',
        'JOBS_ANNUAL', 'SAVING_ANNUAL', 'OIL_ANNUAL',
        # Daily / weekly
        'OIL_DAILY', 'CLAIMS_WEEKLY',
        # Rates & spreads
        'GDP_TOTAL_DATA', 'FFR_DATA', 'MORTGAGE_DATA', 'SPREADS_DATA',
        'TREASURY_DATA', 'OIL_SPREAD',
        # Housing
        'STARTS_DATA', 'HPI_DATA',
        # Oil correlation
        'OIL_VS_CPI', 'OIL_VS_SENTIMENT', 'OIL_VS_HY',
        # Credit
        'CREDIT_GROWTH', 'TDSP_HIST',
    ]
    for const_name in CHART_CONSTS:
        obj = _extract_js_const(html, const_name)
        if not obj:
            continue
        labels = obj.get('labels', [])
        n_labels = len(labels)
        if n_labels == 0:
            continue

        # Fields where sparse values (mostly null) are intentional — forecasts,
        # annotation overlays, etc. Structured as {const.key: min_pct_filled}.
        # Default threshold is 50%; overrides let us reflect design intent.
        SPARSE_OK = {
            'FFR_DATA.dots': 10,          # Fed dot plot: only forecast years populated
            'OIL_DAILY.notes': 0,         # big-move annotations are sparse by design
        }

        # Collect data arrays for sync check
        data_arrays = {}
        for key, arr in obj.items():
            if key == 'labels' or not isinstance(arr, list):
                continue
            data_arrays[key] = arr
            n_total = len(arr)
            n_nulls = sum(1 for v in arr if v is None or v == '' or v == 'null')
            pct_filled = round((n_total - n_nulls) / n_total * 100) if n_total > 0 else 0
            min_threshold = SPARSE_OK.get(f'{const_name}.{key}', 50)
            is_ok = pct_filled >= min_threshold
            findings.append({
                'check': f'{const_name}.{key} completeness',
                'html_value': f'{n_total - n_nulls}/{n_total} filled',
                'source_value': f'{pct_filled}% (min {min_threshold}%)',
                'difference': n_nulls,
                'tolerance': n_total // 2,
                'severity': 'ok' if is_ok else 'warning',
                'pass': is_ok,
            })
            # Interior nulls: gaps between valid data points = broken chart lines.
            # Skip sparse-by-design fields (annotation overlays, forecasts).
            if f'{const_name}.{key}' not in SPARSE_OK:
                interior = 0
                for i in range(1, n_total - 1):
                    if arr[i] is None or arr[i] == '' or arr[i] == 'null':
                        has_before = any(arr[j] is not None and arr[j] != '' for j in range(i))
                        has_after = any(arr[j] is not None and arr[j] != '' for j in range(i + 1, n_total))
                        if has_before and has_after:
                            interior += 1
                if interior > 0:
                    findings.append({
                        'check': f'{const_name}.{key} line continuity',
                        'html_value': f'{interior} interior gap(s)',
                        'source_value': '0 gaps expected',
                        'difference': interior,
                        'tolerance': 0,
                        'severity': 'warning',
                        'pass': False,
                    })
            # Labels vs data array length mismatch
            if n_total != n_labels:
                findings.append({
                    'check': f'{const_name}.{key} label sync',
                    'html_value': f'{n_total} values',
                    'source_value': f'{n_labels} labels',
                    'difference': abs(n_total - n_labels),
                    'tolerance': 0,
                    'severity': 'warning',
                    'pass': False,
                })

        # Multi-series sync: all data arrays should have same length
        if len(data_arrays) > 1:
            lengths = {k: len(v) for k, v in data_arrays.items()}
            unique_lens = set(lengths.values())
            if len(unique_lens) > 1:
                findings.append({
                    'check': f'{const_name} series length sync',
                    'html_value': str(lengths),
                    'source_value': 'All series same length',
                    'difference': max(unique_lens) - min(unique_lens),
                    'tolerance': 0,
                    'severity': 'warning',
                    'pass': False,
                })

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 2: SOURCE VERIFICATION
#   Fresh API spot-checks against FRED/BLS to verify raw_data.json
# ═══════════════════════════════════════════════════════════════════════

def _fred_latest(series_id):
    """Fetch single latest observation from FRED. Returns (date, value) or None."""
    if not FRED_KEY:
        return None
    try:
        r = requests.get('https://api.stlouisfed.org/fred/series/observations',
                         params={'series_id': series_id, 'api_key': FRED_KEY,
                                 'file_type': 'json', 'sort_order': 'desc', 'limit': 1},
                         timeout=10)
        r.raise_for_status()
        obs = [o for o in r.json().get('observations', []) if o['value'] != '.']
        if obs:
            return obs[0]['date'], float(obs[0]['value'])
    except Exception:
        pass
    return None


def _bls_latest(series_id):
    """Fetch latest month from BLS. Returns (period_label, value) or None."""
    if not BLS_KEY:
        return None
    yr = datetime.date.today().year
    try:
        r = requests.post('https://api.bls.gov/publicAPI/v2/timeseries/data/', json={
            'seriesid': [series_id], 'startyear': str(yr - 1), 'endyear': str(yr),
            'registrationkey': BLS_KEY}, timeout=15)
        r.raise_for_status()
        body = r.json()
        if body.get('status') == 'REQUEST_SUCCEEDED':
            series = body['Results']['series'][0]['data']
            if series:
                latest = series[0]
                return f"{latest['periodName']} {latest['year']}", round(float(latest['value']))
    except Exception:
        pass
    return None


def check_sources(data):
    """Spot-check raw_data.json against fresh API calls. Returns list of findings."""
    findings = []
    apis_checked = 0

    def _verify(label, raw_val, api_result, tol_key='default'):
        nonlocal apis_checked
        if api_result is None:
            findings.append({
                'check': label, 'severity': 'skipped',
                'reason': 'API unavailable (key missing or timeout)',
                'pass': True,
            })
            return
        apis_checked += 1
        _, api_val = api_result if isinstance(api_result, tuple) else (None, api_result)
        tol = TOLERANCES.get(tol_key, TOLERANCES['default'])
        diff = abs(float(raw_val) - float(api_val))
        is_pass = diff <= tol
        severity = 'ok' if is_pass else ('critical' if diff > tol * 5 else 'divergence')
        findings.append({
            'check': label,
            'raw_data_value': raw_val,
            'fresh_api_value': api_val,
            'difference': round(diff, 3),
            'tolerance': tol,
            'severity': severity,
            'pass': is_pass,
        })
        if not is_pass:
            print(f'  🔴 SOURCE DIVERGENCE: {label} — raw={raw_val}, API={api_val} (Δ={diff:.2f})')

    # ── FRED spot-checks ──
    # Unemployment rate
    unrate = data.get('unrate', [])
    if unrate:
        result = _fred_latest('UNRATE')
        _verify('FRED UNRATE (latest)', unrate[0]['value'], result, 'rate')

    # CPI All Items
    cpi = data.get('cpi_all', [])
    if cpi:
        result = _fred_latest('CPIAUCSL')
        _verify('FRED CPIAUCSL (latest index)', cpi[0]['value'], result, 'index')

    # Core CPI
    cpi_core = data.get('cpi_core', [])
    if cpi_core:
        result = _fred_latest('CPILFESL')
        _verify('FRED CPILFESL (core CPI index)', cpi_core[0]['value'], result, 'index')

    # PCE
    pce = data.get('pce', [])
    if pce:
        result = _fred_latest('PCEPI')
        _verify('FRED PCEPI (PCE index)', pce[0]['value'], result, 'index')

    # Core PCE
    pce_core = data.get('pce_core', [])
    if pce_core:
        result = _fred_latest('PCEPILFE')
        _verify('FRED PCEPILFE (core PCE index)', pce_core[0]['value'], result, 'index')

    # 10Y Treasury
    dgs10 = data.get('dgs10')
    if dgs10 and isinstance(dgs10, dict):
        result = _fred_latest('DGS10')
        _verify('FRED DGS10 (10Y yield)', dgs10['value'], result, 'rate')

    # Fed Funds Rate
    ffr = data.get('ffr')
    if ffr and isinstance(ffr, dict):
        # 'ffr' aliases the daily DFF series (not the monthly FEDFUNDS
        # average) since 2026-09-28 -- see collector.py's comment at the
        # data['ffr'] assignment. Verify against the same series it's
        # actually sourced from; checking against FEDFUNDS here would
        # permanently fail every run (different series, different values).
        result = _fred_latest('DFF')
        _verify('FRED DFF', ffr['value'], result, 'rate')

    # Payrolls (PAYEMS)
    payems = data.get('payems', [])
    if payems:
        result = _fred_latest('PAYEMS')
        _verify('FRED PAYEMS (latest level, 000s)', payems[0]['value'], result, 'jobs')

    # Mortgage rate
    mtg = data.get('mortgage30', [])
    if mtg:
        result = _fred_latest('MORTGAGE30US')
        _verify('FRED MORTGAGE30US', mtg[0]['value'], result, 'rate')

    # ── BLS spot-check: Total Nonfarm ──
    bls_sectors = data.get('bls_sectors', {})
    total_nfp = bls_sectors.get('CES0000000001', [])
    if total_nfp:
        result = _bls_latest('CES0000000001')
        if result:
            _, api_val = result
            _verify('BLS Total Nonfarm (latest)', round(float(total_nfp[0]['value'])), (None, api_val), 'jobs')

    if apis_checked == 0:
        print('  ⚠  No API keys available — source verification skipped')
    else:
        print(f'  ✅ Source verification: {apis_checked} API spot-checks completed')

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 3: STALENESS CHECK
#   Flag data that hasn't been updated within expected windows
# ═══════════════════════════════════════════════════════════════════════

_MONTH_NAME_TO_NUM = {
    'January': 1, 'February': 2, 'March': 3, 'April': 4, 'May': 5, 'June': 6,
    'July': 7, 'August': 8, 'September': 9, 'October': 10, 'November': 11, 'December': 12,
}

def _staleness_latest_date(series):
    """Extract an ISO date string for the most recent observation in `series`,
    or None if the shape isn't recognized.

    The collector produces (at least) four distinct shapes depending on which
    helper wrote the value, and this function existed for a long time only
    handling the first one — meaning every series fetched via fv()/bls_fetch()/
    the custom ADP shape was SILENTLY skipped by an `isinstance(series, list)`
    guard regardless of whether it had an EXPECTED_LAGS entry: no finding, no
    warning, just permanently unmonitored. Found 2026-08 auditing why
    icsa/ccsa staleness went undetected for a month (a related but separate
    bug from this one — icsa/ccsa simply had no EXPECTED_LAGS entry at all;
    this function's shape-blindness would have hidden ~20 *other* series'
    staleness the same way even if they'd had one). Handles:
      - list of {date, value} newest-first          — fred_obs()
      - single {date, value} dict                    — fv()
      - {'month': 'April', 'year': '2026', ...} dict  — adp_latest
      - {series_id: [{'year','period','value'}, ...]} — bls_fetch() composite
    """
    if isinstance(series, list) and series and isinstance(series[0], dict):
        d = series[0].get('date')
        if d:
            return d
    elif isinstance(series, dict):
        if 'date' in series:
            return series['date']
        if 'month' in series and 'year' in series and series.get('month') in _MONTH_NAME_TO_NUM:
            try:
                return f"{int(series['year']):04d}-{_MONTH_NAME_TO_NUM[series['month']]:02d}-01"
            except (TypeError, ValueError):
                return None
        # BLS composite dict: take the newest monthly (M01-M12, skip the
        # M13 annual-average pseudo-period) observation across every
        # series ID in the payload.
        best = None
        for obs_list in series.values():
            if not isinstance(obs_list, list) or not obs_list:
                continue
            first = obs_list[0]
            if not isinstance(first, dict):
                continue
            period, year = first.get('period', ''), first.get('year')
            if not (period.startswith('M') and period != 'M13' and year):
                continue
            try:
                d = f"{int(year):04d}-{int(period[1:]):02d}-01"
            except (TypeError, ValueError):
                continue
            if best is None or d > best:
                best = d
        return best
    return None


def check_staleness(data, collected_at):
    """Check if any data series are stale beyond expected lag."""
    findings = []
    today = datetime.date.today()

    # Expected max lag (in days) from today for each series
    # Thresholds calibrated to actual release cadences, not reference-month
    # arithmetic: BLS drops NFP/UNRATE on the first Friday of the *following*
    # month (so ~35-40d after ref-month start is typical, with reporting
    # slippage adding ~2 weeks). Case-Shiller has a ~70d HPI lag + release
    # around the last Tuesday of the following month.
    #
    # Audited 2026-08 (the icsa/ccsa freeze that started this): of ~80 raw
    # series the collector fetches, only 9 had ANY staleness coverage before
    # this pass — every other live (non-`_annual`/`_pinned`/`_hist`) series
    # could go stale forever with zero signal. Expanded to cover every
    # regularly-refreshed series; see data/playbook.md §2.2 for the
    # per-source lag table these thresholds are derived from. Deliberately
    # excluded: `*_annual`/`*_pinned`/`*_hist` (long-run/ALFRED-vintage
    # backing arrays, refreshed quarterly by design — see `vintages` dict),
    # `oil_daily_chart` (derived from wti_daily/brent_daily, not a raw
    # fetch), `brent_monthly`/`wti_monthly` (multi-year chart-history
    # arrays, not "latest price" — wti_daily/brent_daily cover that), and
    # (`adp_nppttl` was dropped 2026-11-20 — NPPTTL discontinued 2022-05;
    # ADP history now comes from `adp_monthly` = FRED ADPMNUSNERSA.)
    EXPECTED_LAGS = {
        # BLS Employment Situation: published 1st Fri of following month.
        # FRED reference date = 1st of reference month, so age at Saturday
        # CI run can reach 56-58d. 65d gives ~1 week slack before next cycle.
        'unrate':    65,
        'cpi_all':   75,   # Monthly, ~2-3 week lag; can span 2 release cycles
        'cpi_core':  75,
        'pce':       95,   # Monthly, ~4 week lag; can span 2 release cycles
        'pce_core':  95,
        'payems':    65,   # BLS NFP, same release as UNRATE — same 65d reasoning
        'cs_hpi':   120,   # S&P CoreLogic Case-Shiller — ~70d data lag + release window
        'mortgage30': 10,  # Weekly
        # UMich Consumer Sentiment: prelim ~mid-month, final ~end-of-month.
        # Collector pulls UMich direct (tbcics.csv) which exposes the prelim
        # before FRED's 1-month embargo. 35d covers both release windows.
        'umcsent':   35,

        # ── Same-release BLS Employment Situation family as unrate/payems ──
        'u6rate':            65,
        'bls_sectors':       65,
        'bls_unemp_sectors': 65,
        'ahetpi':            65,   # Average Hourly Earnings — same NFP release

        # ── Weekly DOL/EIA/FHFA — FRED publish lag 0-3d per playbook §2.2 ──
        # (the bug that started this audit: icsa/ccsa had NO entry here at
        # all, so a months-long freeze produced zero validator signal)
        'icsa':       14,
        # CCSA's reference week is structurally ~1wk behind ICSA's (DOL
        # tabulates continued claims for the week ending one week prior to
        # the initial-claims reference week) — live-verified against FRED
        # 2026-08-26: actual latest observation was 18 days old and was
        # genuinely the current release (next release the following day).
        # 14d would false-positive on every healthy run.
        'ccsa':       21,
        'gasoline':   14,
        'mortgage15': 14,   # mirrors mortgage30's existing 10d, +buffer

        # ── Daily Treasury / Fed funds / credit-spread series — FRED ──
        # updates every business day; 12d covers weekends + a holiday.
        'dff':      12,
        'dgs2':     12,
        'dgs5':     12,
        'dgs10':    12,
        'dgs30':    12,
        'ig_oas':   12,
        'hy_oas':   12,
        'wti_daily':   12,
        'brent_daily': 12,

        # 'ffr' now aliases the daily DFF series (fixed 2026-09-28 — a
        # user report that the Fed Funds tile "wasn't updating" traced to
        # data['ffr'] sourcing FEDFUNDS, the *monthly* average, which can
        # legitimately lag ~55-60d behind the same-day DGS2/DGS10 tiles it
        # sits next to; the headline showed a stale pre-hike rate while
        # the real daily rate had already moved 25bp). Threshold matches
        # dff's own 12d daily-cadence ceiling now, not the old
        # monthly-average reasoning (kept below on jolts/adp_latest/etc.
        # for the series that are genuinely still monthly/quarterly).
        'ffr': 12,

        # JOLTS — live-verified against FRED 2026-08-26: actual latest was
        # 86 days old and was genuinely current (next release Sep 1, which
        # would make the *ceiling* ~92-95d). 70d would false-positive on
        # every healthy run in the back half of each JOLTS cycle.
        'jolts': 95,

        # ADP National Employment Report — released the Wednesday before
        # NFP; reference-month-start dating means the same "age ceiling
        # right before next release" reasoning as ffr applies.
        'adp_latest': 60,
        'adp_monthly': 65,   # ADP NER, 1st Wed of next month; dated to 1st of ref month

        # Atlanta Fed Wage Growth Tracker — monthly, 3-month moving average.
        'wage_growth_atl': 60,

        # Personal saving rate — same BEA release as PCE.
        'psavert': 95,

        # CPI sub-components — released simultaneously with headline CPI.
        'cpiengsl':     75,
        'cpi_shelter':  75,
        'cpi_food_away':75,
        'cpi_transport':75,
        'cpi_medical':  75,
        'cpi_food_home':75,
        'cpi_new_veh':  75,
        'cpi_apparel':  75,
        'cpi_used_cars':75,

        # PCE sub-components — released simultaneously with headline PCE.
        'pce_goods':    95,
        'pce_services': 95,
        'pce_food':     95,
        'pce_energy':   95,

        # Census Bureau housing starts/permits — released ~mid-month for
        # the prior month, faster cadence than Employment Situation.
        'houst':   60,
        'houst1f': 60,
        'permit':  60,

        # BEA GDP — quarterly, dated to quarter-*start* (e.g. a Q2 2026
        # observation is dated 2026-04-01). ~30d lag after quarter end gets
        # the advance estimate published, but the value then holds — aging
        # from that reference date — for the full next quarter (~92 more
        # days) until the *following* quarter's advance estimate arrives.
        # Live-verified against FRED 2026-08-26: actual latest was Q2 2026
        # (2026-04-01), 147 days old, and was exactly current — "Next
        # Release Date" shown as today. Worst-case ceiling is ~120+92=212d;
        # 120d would false-positive for most of every quarter.
        'gdpc1':      220,
        'gdp_growth': 220,

        # NY Fed Household Debt & Credit Report — quarterly, ~45d lag
        # after quarter end per playbook §2.2. Live-verified cc_delinq
        # (DRCCLACBS) against FRED 2026-08-26: 150d held with real margin.
        'cc_delinq':  150,
        'mtg_delinq': 150,
        # TDSP is a *different* source than cc_delinq/mtg_delinq (Federal
        # Reserve Board, not NY Fed) with a genuinely irregular release
        # cadence — live-verified 2026-08-26: FRED itself shows "Next
        # Release Date: Not Available" for this series (i.e. even the
        # source doesn't commit to a schedule), and the actual latest
        # observation was 237 days old and still the current value. Not
        # comparable to the NY Fed series above despite being in the same
        # "household debt" category — don't merge its threshold with theirs.
        'tdsp': 270,

        # Monthly-aggregated OAS spreads — separate fetch from the daily
        # ig_oas/hy_oas above, feeds a different (trend) chart. Same
        # reference-month-start aging pattern as ffr/jolts/adp_latest.
        'ig_oas_monthly': 65,
        'hy_oas_monthly': 65,
    }

    for key, max_lag in EXPECTED_LAGS.items():
        series = data.get(key)
        if not series:
            findings.append({
                'check': f'Staleness: {key}',
                'severity': 'warning',
                'reason': 'Series missing from raw_data',
                'pass': False,
            })
            continue

        latest_str = _staleness_latest_date(series)
        if latest_str is None:
            findings.append({
                'check': f'Staleness: {key}',
                'severity': 'warning',
                'reason': f'Could not determine latest date from series shape ({type(series).__name__})',
                'pass': False,
            })
            continue

        latest_date = datetime.date.fromisoformat(latest_str)
        age_days = (today - latest_date).days
        is_stale = age_days > max_lag
        findings.append({
            'check': f'Staleness: {key}',
            'latest_date': latest_str,
            'age_days': age_days,
            'max_lag_days': max_lag,
            'severity': 'stale' if is_stale else 'ok',
            'pass': not is_stale,
        })
        if is_stale:
            print(f'  ⏰ STALE: {key} — last update {latest_str} ({age_days}d ago, max {max_lag}d)')

    # UMich release-status notice: prelim prints are subject to revision in
    # the end-of-month final. Informational finding so consumers of the
    # validation report know the latest sentiment point is not finalized.
    umcsent = data.get('umcsent', [])
    if umcsent and isinstance(umcsent, list):
        latest = umcsent[0] if isinstance(umcsent[0], dict) else {}
        status = latest.get('status')
        if status:
            findings.append({
                'check': 'UMich Sentiment release status',
                'latest_date': latest.get('date'),
                'release_status': status,
                'severity': 'info' if status == 'preliminary' else 'ok',
                'pass': True,
                'note': ('Preliminary — subject to revision in end-of-month final release'
                         if status == 'preliminary' else 'Final release'),
            })
            if status == 'preliminary':
                print(f'  ℹ️  UMich Sentiment {latest.get("date")} is PRELIMINARY — final expected end of month')

    # Check collection timestamp itself
    if collected_at:
        try:
            coll_dt = datetime.datetime.fromisoformat(collected_at.replace('Z', '+00:00'))
            age_hrs = (datetime.datetime.now(datetime.timezone.utc) - coll_dt).total_seconds() / 3600
            findings.append({
                'check': 'Collection recency',
                'collected_at': collected_at,
                'age_hours': round(age_hrs, 1),
                'severity': 'stale' if age_hrs > 168 else 'ok',  # >7 days
                'pass': age_hrs <= 168,
            })
        except Exception:
            pass

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS: SHOCK TRACKER STRUCTURE + CONSISTENCY
#   Oil Impact Chain is the most consequential analytical surface we have,
#   yet before this check it was only verified implicitly by the renderer
#   writing it back. A silent regex break (which we've hit twice) froze
#   the whole table at pre-shock baselines and no agent noticed.
# ═══════════════════════════════════════════════════════════════════════

def _extract_shock_tracker(html):
    """Extract SHOCK_TRACKER JSON, anchored on trailing '// OIL_DAILY' comment
    (the const is single-line nested JSON, so naive non-greedy regex fails)."""
    m = re.search(r'const SHOCK_TRACKER\s*=\s*(\{[\s\S]*?\});(?=\s*\n\s*//\s*OIL_DAILY)', html)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def check_shock_tracker(html):
    """Validate SHOCK_TRACKER structure + per-phase required fields +
    status-vs-MMA consistency. Emits one finding per phase so the
    validation report shows exactly which row is misbehaving."""
    findings = []
    tracker = _extract_shock_tracker(html)

    if tracker is None:
        findings.append({
            'check': 'SHOCK_TRACKER extractable',
            'severity': 'critical',
            'pass': False,
            'reason': 'Cannot parse SHOCK_TRACKER from index.html (regex mismatch or malformed JSON)',
        })
        print('  🔴 SHOCK_TRACKER not extractable from HTML — likely regex break')
        return findings

    findings.append({'check': 'SHOCK_TRACKER extractable', 'severity': 'ok', 'pass': True})

    phases = tracker.get('phases', [])
    expected_n = 8
    findings.append({
        'check': 'SHOCK_TRACKER phase count',
        'actual': len(phases),
        'expected': expected_n,
        'severity': 'ok' if len(phases) == expected_n else 'warning',
        'pass': len(phases) == expected_n,
    })

    required = ['phase', 'status', 'status_reason', 'source', 'expected_weeks']
    for i, p in enumerate(phases):
        name = p.get('phase', f'phase[{i}]')

        # Required fields non-empty
        missing = [f for f in required if not p.get(f)]
        findings.append({
            'check': f'SHOCK_TRACKER[{i}] {name} required fields',
            'missing': missing or None,
            'severity': 'ok' if not missing else 'warning',
            'pass': not missing,
        })
        if missing:
            print(f'  ⚠  {name}: missing {missing}')

        # MMA-phase consistency: status must match the post-vs-pre delta
        post = p.get('post_mom_ann')
        pre = p.get('pre_6mma')
        status = p.get('status')
        if post is not None and pre is not None:
            diff = post - pre
            if diff > 1.5:
                ok = status in ('confirmed', 'ahead')
            elif diff > 0.5:
                ok = status in ('emerging', 'ahead')
            elif diff < -0.5:
                ok = status in ('not_yet', 'on_schedule', 'awaiting_data')
            else:
                ok = status in ('not_yet', 'on_schedule')
            findings.append({
                'check': f'SHOCK_TRACKER[{i}] {name} status consistent with MMA delta',
                'status': status,
                'post_minus_pre_pp': round(diff, 2),
                'severity': 'ok' if ok else 'divergence',
                'pass': ok,
            })
            if not ok:
                print(f'  🔴 {name}: status={status} inconsistent with MMA Δ={diff:+.2f}pp')

        # Sanity: if base-effect callout is set, we shouldn't be showing 'confirmed'
        if p.get('base_effect_note') and status == 'confirmed':
            findings.append({
                'check': f'SHOCK_TRACKER[{i}] {name} base-effect/confirmed conflict',
                'severity': 'warning',
                'pass': False,
                'note': 'base_effect_note is set but status=confirmed — these should not coexist',
            })

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS: EARNINGS COMMENTARY VERBATIM CHECK
#   Enforces CLAUDE.md's Earnings Commentary factuality rule:
#   every quoted string in BANK_COMMENTARY must appear verbatim in the
#   bank's archived transcript (when one exists). Catches paraphrases
#   presented as direct quotes — the exact failure mode we hit in Q1 2026
#   before the factuality rule was written down.
# ═══════════════════════════════════════════════════════════════════════

BANK_FILE = Path(__file__).parent.parent / 'data' / 'bank_earnings.json'
TRANSCRIPTS_DIR = Path(__file__).parent.parent / 'data' / 'transcripts'
_QUOTED_FIELDS = ('quote', 'economy', 'lending', 'cards_loans',
                  'macro', 'tech_ai', 'credit', 'outlook')


def _norm_for_match(s):
    """Normalize whitespace + smart quotes so verbatim matching tolerates
    common transcript encoding differences (straight vs curly quotes, line wraps)."""
    s = s.replace('“', '"').replace('”', '"')
    s = s.replace('‘', "'").replace('’', "'")
    s = s.replace('—', '--').replace('–', '-')
    # Collapse all whitespace runs to single space
    return ' '.join(s.split())


def check_earnings_verbatim():
    """Validate data/bank_earnings.json and enforce verbatim quotes when
    transcripts are archived.

    Tiers:
      1. JSON file parses and has required top-level fields.
      2. Each bank has required identity fields (id, ticker, CEO, dates).
      3. Reported banks with an archived transcript at
         data/transcripts/<quarter>/<TICKER>.txt must have every "..."
         substring in their fields appear in the transcript. Mismatches
         are CRITICAL (build-blocking).
      4. Reported banks WITHOUT an archived transcript get a warning only
         — enables gradual adoption of the archive.
    """
    findings = []

    if not BANK_FILE.exists():
        findings.append({
            'check': 'bank_earnings.json present',
            'severity': 'skipped',
            'pass': True,
            'reason': 'data/bank_earnings.json not yet created (pre-refactor state)',
        })
        return findings

    try:
        data = json.loads(BANK_FILE.read_text(encoding='utf-8'))
    except json.JSONDecodeError as e:
        findings.append({
            'check': 'bank_earnings.json parse',
            'severity': 'critical',
            'pass': False,
            'reason': f'JSON decode error: {e}',
        })
        return findings

    banks = data.get('banks', [])
    if not banks:
        findings.append({'check': 'bank_earnings.json has banks',
                         'severity': 'critical', 'pass': False,
                         'reason': 'empty or missing banks[]'})
        return findings
    findings.append({'check': f'bank_earnings.json ({len(banks)} banks)',
                     'severity': 'ok', 'pass': True})

    # Quarter-scoped transcripts directory (e.g., "Q1 2026" -> "Q1_2026")
    quarter = data.get('quarter', '').replace(' ', '_')
    transcripts_qdir = TRANSCRIPTS_DIR / quarter if quarter else None

    # Per-bank checks
    required = ('id', 'bank', 'ticker', 'ceo', 'expected_report_date')
    quoted_re = re.compile(r'"([^"]{15,})"')

    for b in banks:
        ticker = b.get('ticker', '?')

        missing = [k for k in required if not b.get(k)]
        if missing:
            findings.append({
                'check': f'{ticker}: required fields',
                'severity': 'critical', 'pass': False,
                'missing': missing,
            })
            continue

        # Skip pending banks — by definition no transcript to verify against
        if (b.get('status') or '').lower() == 'pending':
            findings.append({
                'check': f'{ticker}: pending (reports {b.get("expected_report_date")})',
                'severity': 'skipped', 'pass': True,
            })
            continue

        # Verbatim check only if transcript archive exists
        if transcripts_qdir is None:
            continue
        transcript_path = transcripts_qdir / f'{ticker}.txt'
        if not transcript_path.exists():
            findings.append({
                'check': f'{ticker}: transcript archived for verbatim check',
                'severity': 'warning', 'pass': False,
                'reason': f'no file at {transcript_path.relative_to(Path(__file__).parent.parent)} — enforcement skipped for this bank',
            })
            continue

        transcript_norm = _norm_for_match(transcript_path.read_text(encoding='utf-8'))
        mismatches = []
        for field in _QUOTED_FIELDS:
            val = b.get(field, '')
            if not val:
                continue
            for quoted in quoted_re.findall(val):
                if _norm_for_match(quoted) not in transcript_norm:
                    mismatches.append({'field': field, 'quote_excerpt': quoted[:100]})

        if mismatches:
            findings.append({
                'check': f'{ticker}: verbatim quotes in transcript',
                'severity': 'critical', 'pass': False,
                'mismatches': mismatches[:5],
                'total_mismatches': len(mismatches),
                'reason': f'{len(mismatches)} quoted span(s) not found verbatim in {transcript_path.name}',
            })
        else:
            findings.append({
                'check': f'{ticker}: verbatim quotes in transcript',
                'severity': 'ok', 'pass': True,
            })

    return findings


# ═══════════════════════════════════════════════════════════════════════
# REPORT GENERATION
# ═══════════════════════════════════════════════════════════════════════

def check_visual():
    """Run DOM-based visual QA checks if Playwright is available.
    Also captures screenshots for Agent 8 visual review.
    Returns list of findings from the visual QA agent."""
    if SKIP_VISUAL_CHECKS:
        return [{
            'check': 'Visual QA',
            'severity': 'skipped',
            'pass': True,
            'reason': 'MACRO_SKIP_VISUAL_QA=1 (offline smoke test)',
        }]
    try:
        # Add scripts dir to path for visual_qa import
        scripts_dir = str(Path(__file__).parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        import visual_qa
        # Reset visual_qa state
        visual_qa.PASS = 0
        visual_qa.FAIL = 0
        visual_qa.findings = []

        # Run visual QA with screenshots (needed for Agent 8 visual review)
        import io
        old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            visual_qa.run_visual_qa(take_screenshots=True)
        except SystemExit:
            pass
        finally:
            sys.stdout = old_stdout

        # Convert visual QA findings to our format
        results = []
        for f in visual_qa.findings:
            results.append({
                'check': f'Visual: {f["category"]} — {f["check"]}',
                'severity': f.get('severity', 'warning'),
                'pass': f.get('pass', False),
                'detail': f.get('detail', ''),
            })
        return results
    except (ImportError, SystemExit):
        # visual_qa.py does sys.exit(1) at import time when Playwright is
        # missing; treat that as a skip so the validator can still write its
        # report (CI has Playwright; this matters for local dev).
        return [{
            'check': 'Visual QA',
            'severity': 'skipped',
            'pass': True,
            'reason': 'Playwright not installed (pip install playwright)',
        }]
    except Exception as e:
        return [{
            'check': 'Visual QA',
            'severity': 'skipped',
            'pass': True,
            'reason': f'Visual QA error: {e}',
        }]


def check_visual_review():
    """Run vision-based review using Claude's multimodal capability (Agent 8).
    Analyzes screenshots for pixel-level visual defects.
    Returns list of findings."""
    if SKIP_VISUAL_CHECKS:
        return [{
            'check': 'Visual Review (Agent 8)',
            'severity': 'skipped',
            'pass': True,
            'reason': 'MACRO_SKIP_VISUAL_QA=1 (offline smoke test)',
        }]
    try:
        scripts_dir = str(Path(__file__).parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        import visual_review
        return visual_review.get_findings_for_validator()
    except ImportError:
        return [{
            'check': 'Visual Review (Agent 8)',
            'severity': 'skipped',
            'pass': True,
            'reason': 'visual_review.py not found',
        }]
    except Exception as e:
        return [{
            'check': 'Visual Review (Agent 8)',
            'severity': 'skipped',
            'pass': True,
            'reason': f'Visual review error: {e}',
        }]


# ═══════════════════════════════════════════════════════════════════════
# PASS 3d: PANEL TITLE ↔ DATA MONTH CONSISTENCY
#   Catches the failure mode where the renderer's title-update regex
#   succeeds (rolling "Mar'26 vs Feb'26") but the underlying JS data const
#   (e.g. CPI_CAT_MOM) silently failed to rebuild — leaving the chart
#   plotting last month's data under this month's title. Same drift can hit
#   hardcoded legend chips (purple #8878B8bb prior-month swatch).
# ═══════════════════════════════════════════════════════════════════════

# Each entry: (panel_anchor, js_const_name, key_extractor)
# key_extractor returns the list of month tokens (e.g. ['feb','mar']) found
# in the data const. If empty, the const isn't month-keyed and the check is
# skipped for that const.
_PANEL_DATA_MAP = [
    ('CPI by Category — MoM Change', 'CPI_CAT_MOM',
     lambda obj: [k for k in (obj[0] if obj else {}) if k not in ('cat', 'color')]),
    ('PCE by Component — YoY %', 'PCE_CAT_MOM',
     lambda obj: [k for k in (obj[0] if obj else {}) if k not in ('cat', 'color')]),
    ('Monthly Job Change by Sector', 'SECTOR_MOM',
     lambda obj: [k for k in (obj or {}) if k != 'sectors']),
    ('Unemployment by Sector — Monthly MoM Change (pp)', 'U_SECTOR_MOM',
     lambda obj: [k for k in (obj or {}) if k != 'sectors']),
]

_MONTH_LBL_RE = re.compile(r"([A-Z][a-z]+)'(\d{2})")
_MONTH_TO_KEY = {'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,
                 'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}


def _extract_panel_title_months(html, anchor):
    """Find the panel-title containing `anchor` and return its month tokens
    (ordered as written, e.g. [('Mar','26'), ('Feb','26')]).
    Scans both the panel-title and the panel-sub line (some panels keep the
    month pair in the subtitle — e.g. Unemployment by Sector)."""
    idx = html.find(anchor)
    if idx < 0:
        return None
    # Cover panel-title + panel-sub: skip 2 closing </div> tags.
    end = html.find('</div>', idx)
    if end < 0:
        return None
    end = html.find('</div>', end + 6)
    if end < 0:
        end = idx + 600
    return _MONTH_LBL_RE.findall(html[idx:end])


def _extract_panel_chip_months(html, anchor):
    """Return month tokens found inside legend chips in the ~1500 bytes
    after the panel anchor (covers panel-title + sub + legend row)."""
    idx = html.find(anchor)
    if idx < 0:
        return None
    chunk = html[idx: idx + 1500]
    # Pull only the legend-chip area (inside flex span)
    return _MONTH_LBL_RE.findall(chunk)


def check_panel_data_consistency(html):
    """Pass 3d: verify each MoM panel's title month tokens match the months
    encoded in the underlying JS data const + the prior-month legend chip."""
    findings = []
    for anchor, var_name, key_fn in _PANEL_DATA_MAP:
        title_months = _extract_panel_title_months(html, anchor)
        if not title_months:
            findings.append({
                'check': f'Panel anchor "{anchor}" present',
                'severity': 'warning',
                'pass': False,
                'reason': 'Panel not found in HTML — anchor may have changed',
            })
            continue

        # Title months as lowercase short keys, ordered current-first then prior
        # Convention varies: CPI/PCE titles read "Cur vs Prv"; Sector reads "Prv vs Cur"
        # Normalize: pick the two month tokens; assume the LATER calendar month is "current"
        if len(title_months) < 2:
            findings.append({
                'check': f'{anchor}: title has 2 month tokens',
                'severity': 'warning',
                'pass': False,
                'reason': f'Title only has {len(title_months)} month tokens',
            })
            continue
        m1, m2 = title_months[0], title_months[1]
        keys = {m1[0].lower(), m2[0].lower()}

        # Data const month keys
        const_obj = _extract_js_const(html, var_name)
        if const_obj is None:
            findings.append({
                'check': f'{anchor}: data const {var_name} extractable',
                'severity': 'warning',
                'pass': False,
                'reason': f'Could not parse const {var_name} from HTML',
            })
            continue
        data_keys = set(k.lower()[:3] for k in (key_fn(const_obj) or []))
        if not data_keys:
            # Const not month-keyed (e.g. SECTOR_MOM uses different shape)
            findings.append({
                'check': f'{anchor}: {var_name} month-keyed',
                'severity': 'skipped',
                'pass': True,
                'reason': 'data const not month-keyed in this schema',
            })
        else:
            ok = keys == data_keys
            findings.append({
                'check': f'{anchor}: title months match {var_name} keys',
                'title_months': sorted(keys),
                'data_keys': sorted(data_keys),
                'severity': 'ok' if ok else 'divergence',
                'pass': ok,
            })
            if not ok:
                print(f'  🔴 {anchor}: title={sorted(keys)} vs data={sorted(data_keys)} — title-data drift')

        # Prior-month legend chip — should equal the EARLIER calendar month
        chip_months = _extract_panel_chip_months(html, anchor)
        if chip_months:
            # Determine the earlier of the two title months by year+month
            def to_int(tok):
                return int(tok[1]) * 12 + _MONTH_TO_KEY.get(tok[0].lower()[:3], 0)
            prv_token = m1 if to_int(m1) < to_int(m2) else m2
            prv_str = f"{prv_token[0]}'{prv_token[1]}"
            # Last chip in the legend row is the prior-month baseline
            chip_strs = [f"{m}'{y}" for m, y in chip_months]
            ok = prv_str in chip_strs
            findings.append({
                'check': f'{anchor}: prior-month chip matches title',
                'expected_prior': prv_str,
                'chips_found': chip_strs,
                'severity': 'ok' if ok else 'divergence',
                'pass': ok,
            })
            if not ok:
                print(f'  🔴 {anchor}: prior-month chip "{prv_str}" not found in legend chips {chip_strs}')

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 3e: CROSS-SURFACE METRIC CONSISTENCY
#   Same metric (e.g. NFP MoM Mar'26) gets rendered on multiple surfaces:
#   the top KPI strip, a tab-specific tile, the chart's data const, and
#   commentary prose. Each surface used to derive its value independently,
#   so any one of them could drift from the source-of-truth raw series
#   and show a different number than the others. (We hit this with the
#   Jobs tile reading SECTOR_MOM sum = 188K while everything else read
#   PAYEMS = 178K.) This pass picks the raw series as truth and checks
#   every surface agrees within a small tolerance.
# ═══════════════════════════════════════════════════════════════════════

def _kpi_value(html, label_substring):
    """Find a KPIS entry whose lbl contains `label_substring` and return the
    numeric portion of its `val` (e.g. '+178K' -> 178, '4.3%' -> 4.3)."""
    kpis = _extract_js_const(html, 'KPIS')
    if not isinstance(kpis, list):
        return None
    for k in kpis:
        lbl = (k.get('lbl') or '')
        if label_substring.lower() in lbl.lower():
            val = (k.get('val') or '').replace(',', '').replace('$', '')
            m = re.search(r'-?\d+\.?\d*', val)
            if m:
                return float(m.group(0))
    return None


def _commentary_match(html, tab_id, pattern, group=1):
    """Find regex `pattern` inside the commentary block for `tab_id` and
    return the matched group as float (or None)."""
    marker = f'id="commentary-{tab_id}"'
    idx = html.find(marker)
    if idx < 0:
        return None
    end = html.find('</div>', idx)
    chunk = html[idx:end] if end > idx else html[idx:idx + 3000]
    m = re.search(pattern, chunk)
    if not m:
        return None
    try:
        return float(m.group(group))
    except (ValueError, IndexError):
        return None


def _const_array_last(html, var_name, key):
    """Return the last numeric element of `const VAR.key` (for object-shape
    consts) or `const VAR[-1]` (for array-shape consts)."""
    obj = _extract_js_const(html, var_name)
    if obj is None:
        return None
    if isinstance(obj, dict):
        arr = obj.get(key)
    elif isinstance(obj, list) and key is None:
        arr = obj
    else:
        return None
    if not isinstance(arr, list) or not arr:
        return None
    return arr[-1]


def check_metric_consistency(html, data, sig_vals):
    """Pass 3e: cross-surface numeric consistency for canonical metrics.

    Compares values rendered on multiple surfaces (KPI strip, JS data
    const, commentary text) against each other. Catches the bug class
    where one surface derives a metric independently and drifts from the
    others (e.g. Jobs tile summing SECTOR_MOM = 188K while everything
    else read PAYEMS = 178K). Raw-data-vs-rendered drift is a separate
    concern handled by Pass 1 (check_internal).

    Each metric lists 2+ surfaces; the first non-None is treated as the
    reference and the rest must agree within `tol`.
    """
    findings = []

    metrics = [
        ('NFP MoM latest (K)',
         [
             ('NFP_BLS_MOM.bls[-1]',  _const_array_last(html, 'NFP_BLS_MOM', 'bls')),
             ('KPIS Jobs tile',       _kpi_value(html, 'Jobs')),
             ('Commentary payrolls',  _commentary_match(
                 html, 'unemp', r'payrolls printed <strong>([+-]?\d+)K')),
         ],
         5),  # ±5K — tile rounding tolerance

        ('Unemployment rate (%)',
         [
             ('U_MONTHLY.data[-1]',  _const_array_last(html, 'U_MONTHLY', 'data')),
             ('KPIS Unemployment',   _kpi_value(html, 'Unemployment')),
             ('Commentary U-3',      _commentary_match(
                 html, 'unemp', r'U-3 at <strong>(\d+\.\d+)%</strong>')),
         ],
         0.1),

        ('CPI YoY latest (%)',
         [
             ('CPI_MONTHLY.headline[-1]', _const_array_last(html, 'CPI_MONTHLY', 'headline')),
             ('KPIS CPI YoY',             _kpi_value(html, 'CPI YoY')),
         ],
         0.15),

        ('Core PCE YoY latest (%)',
         [
             ('PCE_MONTHLY.core[-1]',  _const_array_last(html, 'PCE_MONTHLY', 'core')),
             ('KPIS Core PCE',         _kpi_value(html, 'Core PCE')),
         ],
         0.15),

        ('UMich sentiment latest',
         [
             ('UMCSENT_MONTHLY.data[-1]', _const_array_last(html, 'UMCSENT_MONTHLY', 'data')),
             ('KPIS UMich Sentiment',     _kpi_value(html, 'UMich Sentiment')),
         ],
         0.5),

        # Fed Funds + 10Y: yield-tab tiles read from KPIS at runtime, so the
        # KPIS value vs raw data is the single thing to keep aligned. We
        # compare KPIS to the source-of-truth data series here as a single
        # surface check (raw is the second surface).
        ('Fed Funds latest (%)',
         [
             ('KPIS Fed Funds',  _kpi_value(html, 'Fed Funds')),
             ('data["ffr"]',     (data.get('ffr') or {}).get('value') if isinstance(data.get('ffr'), dict) else None),
         ],
         0.05),

        ('10Y Treasury latest (%)',
         [
             ('KPIS 10Y Treasury', _kpi_value(html, '10Y Treasury')),
             ('data["dgs10"]',     (data.get('dgs10') or {}).get('value') if isinstance(data.get('dgs10'), dict) else None),
         ],
         0.05),
    ]

    for name, surfaces, tol in metrics:
        # Coerce to floats; skip MISSING surfaces.
        parsed = []
        surface_vals = {}
        for sname, sval in surfaces:
            if sval is None:
                surface_vals[sname] = 'MISSING'
                continue
            try:
                sv = float(sval)
            except (TypeError, ValueError):
                surface_vals[sname] = f'unparseable: {sval}'
                continue
            surface_vals[sname] = sv
            parsed.append((sname, sv))

        if len(parsed) < 2:
            findings.append({
                'check': f'{name}: ≥2 surfaces extractable',
                'surfaces': surface_vals,
                'severity': 'skipped',
                'pass': True,
                'reason': f'only {len(parsed)} surface(s) extractable; cross-check needs ≥2',
            })
            continue

        ref_name, ref_val = parsed[0]
        diverged = [(s, v) for s, v in parsed[1:] if abs(v - ref_val) > tol]

        ok = not diverged
        findings.append({
            'check': f'{name}: surfaces agree within ±{tol} (ref: {ref_name})',
            'reference': ref_val,
            'surfaces': surface_vals,
            'severity': 'ok' if ok else 'divergence',
            'pass': ok,
        })
        if not ok:
            for s, v in diverged:
                print(f'  🔴 {name}: {s}={v} vs {ref_name}={ref_val} (Δ={v - ref_val:+.2f}, tol±{tol})')

    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 3f: SCHEMA CONTRACT (static analysis)
#   Verify every key the renderer reads from raw_data is written by the
#   collector. Catches renamed-key drift like the gdp_real_annual /
#   gdpc1_annual mismatch where the renderer silently fell back to [].
# ═══════════════════════════════════════════════════════════════════════

# Keys the renderer reads from sources other than raw_data.json (so absence
# from collector writes is expected, not a bug).
_NON_COLLECTOR_KEYS = {
    'banks',  # Comes from data/bank_earnings.json (Agent 9)
}


def check_schema_contract():
    """Pass 3f — Static-analyze collector + renderer for key contract drift."""
    findings = []
    scripts_dir = Path(__file__).resolve().parent
    coll_src = (scripts_dir / 'collector.py').read_text(encoding='utf-8')
    rend_src = (scripts_dir / 'renderer.py').read_text(encoding='utf-8')

    # Writes: data['xxx'] = ...   |   data["xxx"] = ...
    coll_writes = set(re.findall(r"data\[['\"]([a-z_0-9]+)['\"]\]\s*=", coll_src))
    # Reads: data.get('xxx', ...) AND data['xxx']<not-equals-sign>
    rend_reads = set(re.findall(r"data\.get\(\s*['\"]([a-z_0-9]+)['\"]", rend_src))
    rend_reads |= set(re.findall(r"data\[['\"]([a-z_0-9]+)['\"]\][^=]", rend_src))

    for key in sorted(rend_reads):
        if key in _NON_COLLECTOR_KEYS:
            continue
        ok = key in coll_writes
        finding = {
            'check': f'Schema contract: data[{key!r}]',
            'pass': ok,
            'severity': 'ok' if ok else 'critical',
        }
        if not ok:
            finding['note'] = (
                f"renderer reads data['{key}'] but collector never writes it; "
                f"renderer will silently fall back to [] and any chart sourced "
                f"from this key will hold its static seed forever"
            )
            print(f'  🔴 Schema contract: data[{key!r}] — no collector writer')
        findings.append(finding)
    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 3g: SEED DRIFT
#   For every static seed in index.html that has a known recompute path
#   from raw_data, recompute and compare. Catches the FC_MACRO act24
#   historical drift bug — values seeded at write time and never refreshed
#   by a renderer rebuild. Surface narrows over time as more seeds get
#   wired to live recompute paths.
# ═══════════════════════════════════════════════════════════════════════

# Drift tolerance per metric type, in the metric's native units.
# Pp = percentage points; values smaller than tolerance don't trip the check.
_FC_DRIFT_TOLERANCE = {
    'GDP':  0.15,   # rounding + revision noise
    'U':    0.10,   # unemployment is reported to 0.1pp
    'CPI':  0.15,
    'Wage': 0.20,   # AHETPI revisions a bit larger
    'FFR':  0.10,
}


def _fc_macro_expected(data, yr):
    """Recompute the 5-element FC_MACRO.actNN array for calendar year `yr`
    from raw_data, mirroring update_fc_macro in renderer.py exactly."""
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

    gdp = None
    if yr in gdp_by_yr and (yr - 1) in gdp_by_yr:
        gdp = round((gdp_by_yr[yr] - gdp_by_yr[yr - 1]) / gdp_by_yr[yr - 1] * 100, 1)
    u = round(unrate_by_ym[(yr, 12)], 1) if (yr, 12) in unrate_by_ym else None
    cd, cp = cpi_by_ym.get((yr, 12)), cpi_by_ym.get((yr - 1, 12))
    cpi = round((cd - cp) / cp * 100, 1) if cd and cp else None
    ad, ap = ahe_by_ym.get((yr, 12)), ahe_by_ym.get((yr - 1, 12))
    wage = round((ad - ap) / ap * 100, 1) if ad and ap else None
    ffr = round(ffr_by_yr[yr], 1) if yr in ffr_by_yr else None
    return [gdp, u, cpi, wage, ffr]


def check_seed_drift(html, data):
    """Pass 3g — Compare static seeds in index.html against fresh recompute."""
    findings = []
    labels = ['GDP', 'U', 'CPI', 'Wage', 'FFR']

    # FC_MACRO.actNN — historical actuals; revised by BEA/BLS over time
    fc_block = re.search(r'const FC_MACRO\s*=\s*\{[^}]+\}', html, re.DOTALL)
    if not fc_block:
        findings.append({
            'check': 'FC_MACRO block present',
            'pass': False, 'severity': 'warning',
            'note': 'const FC_MACRO not found in index.html',
        })
        return findings

    for m in re.finditer(r'(act(\d{2})):\s*\[([^\]]+)\]', fc_block.group(0)):
        act_key, yy = m.group(1), m.group(2)
        yr = 2000 + int(yy)
        try:
            seed = [float(v.strip()) for v in m.group(3).split(',')]
        except ValueError:
            continue
        expected = _fc_macro_expected(data, yr)

        diverged = []
        for i, (s, e) in enumerate(zip(seed, expected)):
            if e is None:
                continue  # No source data for this metric — can't verify
            tol = _FC_DRIFT_TOLERANCE.get(labels[i], 0.15)
            if abs(s - e) > tol:
                diverged.append(f'{labels[i]}: seed={s} expected={e} (Δ{e - s:+.2f}, tol±{tol})')

        if diverged:
            sev = 'critical' if len(diverged) >= 2 else 'warning'
            findings.append({
                'check': f'Seed drift: FC_MACRO.{act_key} (yr={yr})',
                'pass': False, 'severity': sev,
                'seed': seed, 'expected': expected,
                'diverged': diverged,
                'note': '; '.join(diverged),
            })
            for d in diverged:
                print(f'  🔴 FC_MACRO.{act_key} ({yr}): {d}')
        else:
            findings.append({
                'check': f'Seed drift: FC_MACRO.{act_key} (yr={yr})',
                'pass': True, 'severity': 'ok',
                'seed': seed, 'expected': expected,
            })
    return findings


# ═══════════════════════════════════════════════════════════════════════
# PASS 3h: COLLECTOR ERRORS (runtime fetch failures)
#   Surface FRED/BLS 400-class errors as critical findings. The collector
#   already records these in raw_data['errors']; without this pass they
#   sat unread for months while charts silently rendered partial data.
# ═══════════════════════════════════════════════════════════════════════

def check_collector_errors(raw):
    """Pass 3h — Surface API errors recorded by the collector during fetch."""
    findings = []
    errs = raw.get('errors', []) or []
    if not errs:
        findings.append({
            'check': 'Collector errors: none recorded',
            'pass': True, 'severity': 'ok',
        })
        return findings

    for err in errs:
        # Match patterns like 'FRED <id>: 400 Client Error' / 'BLS <id>: ...'
        m = re.match(r'^(FRED|BLS|EIA)\s+([A-Z0-9_]+):\s*(\d+)?\s*(.+)$', err)
        if m:
            api, sid, code, msg = m.group(1), m.group(2), m.group(3), m.group(4)
            sev = 'critical' if code and code.startswith('4') else 'warning'
            findings.append({
                'check': f'{api} fetch: {sid}',
                'pass': False, 'severity': sev,
                'note': f'{code or ""} {msg}'.strip(),
            })
            print(f'  🔴 {api} {sid}: {code or ""} {msg[:80]}')
        else:
            findings.append({
                'check': 'Collector error',
                'pass': False, 'severity': 'warning',
                'note': err[:240],
            })
    return findings


# ════════════════════════════════════════════════════════════════════════
# PASS 3j: CHART CONTRACTS — every monthly chart point recomputed from source
# ════════════════════════════════════════════════════════════════════════
# Added 2026-11-20 after a run of silent corruption that every earlier pass
# missed because they only compared the LAST value against the analyzer's
# scalar (which shared the same bug):
#   * a 13-month change published as "Oct'26 CPI YoY" (Oct'25 never collected)
#     and written into the Sep'26 slot;
#   * Case-Shiller forward-filled two months past its last real print;
#   * Oct oil average overwritten with a November spot price;
#   * ADP history shifted onto the wrong months by positional carry-forward.
# Each contract names a chart series, its raw_data source and the transform
# the renderer is supposed to apply. Every labelled point is recomputed by
# calendar month. Failures are CRITICAL (they block publishing): a published
# number that does not match its source is worse than a late page.

_MON = {m: i for i, m in enumerate(
    ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], 1)}

# (const, key, raw_data source, transform, decimals, MTD source or None)
# A label ending in "MTD" is checked as the month-to-date average of the MTD
# source, and that contract then expects the chart to reach the current month.
CHART_CONTRACTS = [
    ('CPI_MONTHLY',     'headline',    'cpi_all',         'yoy',   1, False),
    ('CPI_MONTHLY',     'core',        'cpi_core',        'yoy',   1, False),
    ('PCE_MONTHLY',     'headline',    'pce',             'yoy',   1, False),
    ('PCE_MONTHLY',     'core',        'pce_core',        'yoy',   1, False),
    ('U_MONTHLY',       'data',        'unrate',          'level', 1, False),
    ('WAGE_MONTHLY',    'nominal',     'wage_growth_atl', 'level', 1, False),
    ('SAVING_MONTHLY',  'data',        'psavert',         'level', 1, False),
    ('UMCSENT_MONTHLY', 'data',        'umcsent',         'level', 1, False),
    ('NFP_BLS_MOM',     'bls',         'payems',          'diff',  0, False),
    ('NFP_VS_ADP',      'bls',         'payems',          'diff',  0, False),
    ('NFP_VS_ADP',      'adp',         'adp_monthly',     'level', 0, False),
    ('HOUSING_MONTHLY', 'caseShiller', 'cs_hpi',          'yoy',   1, False),
    ('HOUSING_MONTHLY', 'mortgage30',  'mortgage30',      'avg',   2, 'mortgage30'),
    ('OIL_MONTHLY',     'wti',         'wti_monthly',     'level', 1, 'wti_daily'),
    ('OIL_MONTHLY',     'brent',       'brent_monthly',   'level', 1, 'brent_daily'),
]

# Category bar charts → headline chart whose last two months they must show.
CATEGORY_LINKS = [('CPI_CAT_MOM', 'CPI_MONTHLY'), ('PCE_CAT_MOM', 'PCE_MONTHLY')]

# Tile prefix → raw_data key, for MoM-led CPI tiles ("Headline CPI MoM Oct'26").
TILE_MOM_SOURCE = {'Headline CPI': 'cpi_all', 'Core CPI': 'cpi_core'}

# CPI_CAT_MOM row label → raw_data key (same mapping the renderer builds from).
CPI_CAT_SOURCES = {
    'Shelter': 'cpi_shelter', 'Food Away from Home': 'cpi_food_away',
    'Transportation Services': 'cpi_transport', 'Medical Care Services': 'cpi_medical',
    'Core CPI (ex F&E)': 'cpi_core', 'Food at Home': 'cpi_food_home',
    'New Vehicles': 'cpi_new_veh', 'Apparel': 'cpi_apparel',
    'Energy': 'cpiengsl', 'Used Cars and Trucks': 'cpi_used_cars',
}

# KPI strip tile (label prefix) → chart series whose LAST point it must equal.
TILE_CHART_LINKS = [
    ('Headline CPI',    'CPI_MONTHLY',     'headline'),
    ('Core CPI',        'CPI_MONTHLY',     'core'),
    ('Core PCE',        'PCE_MONTHLY',     'core'),
    ('Unemployment',    'U_MONTHLY',       'data'),
    ('Wage Growth',     'WAGE_MONTHLY',    'nominal'),
    ('UMich Sentiment', 'UMCSENT_MONTHLY', 'data'),
    ('Jobs',            'NFP_BLS_MOM',     'bls'),
]


def _label_ym(label, today):
    """"Sep'26" → (2026, 9); "Nov'26 MTD" / "Nov MTD" → current (y, m);
    "Oct" (no year) → most recent such month on or before today."""
    if not isinstance(label, str):
        return None
    m = re.match(r"^([A-Z][a-z]{2})(?:'(\d{2}))?", label.strip())
    if not m or m.group(1) not in _MON:
        return None
    mo = _MON[m.group(1)]
    if m.group(2):
        return (2000 + int(m.group(2)), mo)
    return (today.year if mo <= today.month else today.year - 1, mo)


def _by_month(series):
    out = {}
    for o in series or []:
        if not isinstance(o, dict) or o.get('value') is None or not o.get('date'):
            continue
        y, mo = int(o['date'][:4]), int(o['date'][5:7])
        out.setdefault((y, mo), []).append(float(o['value']))
    return out


def _contract_value(bym, ym, transform, mtd_ok):
    """Expected value for month ym, or None if the source cannot support it."""
    prev = (ym[0], ym[1] - 1) if ym[1] > 1 else (ym[0] - 1, 12)
    if transform == 'level':
        return bym[ym][0] if ym in bym else None
    if transform == 'avg':
        return sum(bym[ym]) / len(bym[ym]) if ym in bym else None
    if transform == 'yoy':
        ya = (ym[0] - 1, ym[1])
        if ym in bym and ya in bym and bym[ya][0]:
            return (bym[ym][0] - bym[ya][0]) / bym[ya][0] * 100
        return None
    if transform == 'diff':
        if ym in bym and prev in bym:
            return bym[ym][0] - bym[prev][0]
        return None
    return None


def _latest_supported(bym, transform, today, expects_mtd):
    """Newest COMPLETE (y, m) the source can support under this transform
    (the in-progress month is covered separately by the MTD point)."""
    for ym in sorted(bym, reverse=True):
        if transform == 'avg' and ym == (today.year, today.month):
            continue
        if _contract_value(bym, ym, transform, expects_mtd) is not None:
            return ym
    return None


def check_chart_contracts(html, data, today=None):
    findings = []
    today = today or datetime.date.today()

    def fail(check, note, **kw):
        findings.append({'check': check, 'pass': False, 'severity': 'critical', 'note': note, **kw})

    for const, key, src, transform, dp, mtd_src in CHART_CONTRACTS:
        expects_mtd = bool(mtd_src)
        name = f'Chart contract: {const}.{key}'
        obj = _extract_js_const(html, const)
        series = data.get(src)
        if not isinstance(obj, dict) or key not in obj or 'labels' not in obj:
            fail(name, f'{const}.{key} not found in index.html')
            continue
        if not isinstance(series, list) or not series:
            findings.append({'check': name, 'pass': True, 'severity': 'skipped',
                             'note': f"source '{src}' not in raw_data — not checkable this run"})
            continue
        bym = _by_month(series)
        if src == 'adp_monthly':
            # The renderer writes the live-scraped ADP headline into its month;
            # on a run between ADP's release and FRED's update that month is
            # not in FRED yet, so accept the scrape as its source.
            al = data.get('adp_latest')
            if isinstance(al, dict) and al.get('label') and al.get('value') is not None:
                ym = _label_ym(al['label'], today)
                if ym and ym not in bym:
                    bym[ym] = [float(al['value'])]
        mtd_bym = _by_month(data.get(mtd_src)) if mtd_src else {}
        labels, vals = obj['labels'], obj[key]
        # Year-less labels ("Oct", "Nov MTD"): check the trailing 13 points and
        # infer each year by walking back from the last label (month number
        # rising while walking back means the year rolled over).
        yms = None
        if labels and not re.search(r"'\d{2}", str(labels[-2] if len(labels) > 1 else labels[-1])):
            labels, vals = labels[-13:], vals[-13:]
            yms, nxt = [], None
            for lbl in reversed(labels):
                ym = _label_ym(lbl, today)
                if ym and nxt:
                    y = nxt[0] if ym[1] < nxt[1] else nxt[0] - 1
                    ym = (y, ym[1])
                yms.append(ym); nxt = ym or nxt
            yms.reverse()
        tol = 0.6 * 10 ** (-dp) if dp else 1.0
        bad, unsupported = [], []
        for i, (lbl, v) in enumerate(zip(labels, vals)):
            if v is None:
                continue
            ym = yms[i] if yms else _label_ym(lbl, today)
            if ym is None:
                bad.append(f'{lbl}: unparseable label')
                continue
            if str(lbl).rstrip().endswith('MTD'):
                cur = (today.year, today.month)
                exp = (sum(mtd_bym[cur]) / len(mtd_bym[cur])) if (mtd_src and cur in mtd_bym and ym == cur) else None
            else:
                exp = _contract_value(bym, ym, transform, expects_mtd)
            if exp is None:
                unsupported.append(f'{lbl}={v}')
            elif abs(float(v) - exp) > tol:
                bad.append(f'{lbl}: chart {v} vs source {exp:.{max(dp, 1)}f}')
        if unsupported:
            fail(name + ' — values without source data', 
                 'chart shows values for months the source cannot support '
                 '(forward-fill, positional year-ago, or a carried-forward array): '
                 + ', '.join(unsupported[:6]))
        if bad:
            fail(name + ' — values disagree with source', '; '.join(bad[:6]))
        # Chart must reach the newest month the source supports.
        newest = _latest_supported(bym, transform, today, expects_mtd)
        last_ym = next(((yms[i] if yms else _label_ym(labels[i], today))
                        for i in range(len(labels) - 1, -1, -1) if vals[i] is not None), None)
        cur = (today.year, today.month)
        if mtd_src and cur in mtd_bym:
            newest = cur          # current month has data → an MTD point is expected
        behind = bool(newest and last_ym and last_ym < newest)
        if behind:
            fail(name + ' — chart behind source',
                 f'last charted month {last_ym[0]}-{last_ym[1]:02d}, source supports '
                 f'{newest[0]}-{newest[1]:02d}')
        if not unsupported and not bad and not behind:
            findings.append({'check': name, 'pass': True, 'severity': 'ok',
                             'note': f'{sum(v is not None for v in vals)} points match {src} ({transform})'})

    # Category charts must show the same two months as their headline chart
    # (a skipped rebuild used to leave last month's categories in place).
    for cat_const, head_const in CATEGORY_LINKS:
        cats, head = _extract_js_const(html, cat_const), _extract_js_const(html, head_const)
        name = f'Category months: {cat_const} ↔ {head_const}'
        if not isinstance(cats, list) or not cats or not isinstance(head, dict):
            fail(name, 'const not found')
            continue
        basis_m = re.search(r'const CPI_CAT_BASIS\s*=\s*"(\w+)"', html)
        basis = basis_m.group(1) if basis_m else 'YoY'
        is_mom = cat_const == 'CPI_CAT_MOM' and basis == 'MoM'
        want = set()
        if cat_const == 'CPI_CAT_MOM':
            bym_all = _by_month(data.get('cpi_all'))
            gap_now = bool(bym_all) and ((max(bym_all)[0] - 1, max(bym_all)[1]) not in bym_all)
            if is_mom and not gap_now:
                # The MoM basis is a one-time patch for a month with no year-ago
                # index. If it is still on once YoY exists again, the chart has
                # silently stayed on the exception instead of reverting.
                fail('Category basis: CPI_CAT_MOM',
                     'chart is on the one-time MoM basis but the newest CPI month has a year-ago '
                     'index again — it must be back on the YoY basis')
        if is_mom:
            # True MoM chart: it must end at the newest month whose prior month
            # exists in the index (Oct'26), which can be newer than the YoY
            # headline chart (that one has no Oct'26 year-ago value).
            ok_m = [ym for ym in sorted(bym_all, reverse=True)
                    if ((ym[0], ym[1] - 1) if ym[1] > 1 else (ym[0] - 1, 12)) in bym_all]
            for ym in ok_m[:2]:
                want.add(datetime.date(ym[0], ym[1], 1).strftime('%b%y').lower())
        else:
            for l in head['labels'][-2:]:
                ym = _label_ym(l, today)
                if ym:
                    want.add(datetime.date(ym[0], ym[1], 1).strftime('%b%y').lower())
        have = {k for k in cats[0] if re.fullmatch(r'[a-z]{3}\d{2}', k)}
        if have == want:
            findings.append({'check': name, 'pass': True, 'severity': 'ok',
                             'note': f'{sorted(have)}'})
        else:
            fail(name, f'{cat_const} months {sorted(have)} vs {head_const} last two {sorted(want)}')
        if is_mom:
            vname = 'Category values: CPI_CAT_MOM = month-over-month change of the source index'
            bad = []
            for row in cats:
                bym = _by_month(data.get(CPI_CAT_SOURCES.get(row.get('cat'))))
                for k, v in row.items():
                    if not re.fullmatch(r'[a-z]{3}\d{2}', k):
                        continue
                    ym = (2000 + int(k[3:]), _MONTH_TO_KEY[k[:3]])
                    pm = (ym[0], ym[1] - 1) if ym[1] > 1 else (ym[0] - 1, 12)
                    if ym in bym and pm in bym and bym[pm][0]:
                        exp = (bym[ym][0] - bym[pm][0]) / bym[pm][0] * 100
                        if abs(exp - float(v)) > 0.011:
                            bad.append(f"{row.get('cat')} {k}: chart {v} vs source MoM {exp:.2f}")
                    else:
                        bad.append(f"{row.get('cat')} {k}: source cannot support a MoM for this month")
            if bad:
                fail(vname, '; '.join(bad[:6]))
            else:
                findings.append({'check': vname, 'pass': True, 'severity': 'ok',
                                 'note': f'{len(cats)} categories match source MoM'})

    # KPI tile month + value must equal the last point of its chart.
    kpis = _extract_js_const(html, 'KPIS') or []
    for prefix, const, key in TILE_CHART_LINKS:
        tile = next((t for t in kpis if isinstance(t, dict)
                     and str(t.get('lbl', '')).startswith(prefix + ' ')), None)
        obj = _extract_js_const(html, const)
        name = f'Tile↔chart: {prefix} ↔ {const}.{key}'
        if not tile or not isinstance(obj, dict) or key not in obj:
            fail(name, 'tile or chart series not found')
            continue
        pts = [(l, v) for l, v in zip(obj['labels'], obj[key]) if v is not None]
        if not pts:
            fail(name, 'chart series empty')
            continue
        c_lbl, c_val = pts[-1]
        if tile.get('metric') == 'cpiidx':
            # Index-led tile (newest month has no YoY): big number = newest
            # CPI-U index level, badge = its MoM change, sub-line carries the
            # latest YoY. Level and MoM must match the source index; the quoted
            # YoY must equal the YoY chart's last point.
            mname = f'Tile↔source: {prefix} index + MoM'
            bym = _by_month(data.get(TILE_MOM_SOURCE.get(prefix)))
            m_lbl = re.search(r"[A-Z][a-z]{2}'\d{2}", tile['lbl'])
            t_ym = _label_ym(m_lbl.group(0), today) if m_lbl else None
            newest = max(bym) if bym else None
            prev_ym = (t_ym[0], t_ym[1] - 1) if t_ym and t_ym[1] > 1 else ((t_ym[0] - 1, 12) if t_ym else None)
            tn = re.search(r'[-+]?\d+(?:\.\d+)?', str(tile.get('val', '')).replace(',', ''))
            cn = re.search(r'([-+]?\d+(?:\.\d+)?)% MoM', str(tile.get('chg', '')))
            if not (t_ym and t_ym == newest and prev_ym in bym and bym[prev_ym][0] and tn and cn):
                fail(mname, f"tile '{tile['lbl']}' {tile.get('val')} / '{tile.get('chg')}': month is not the "
                            f"newest source month ({newest}), its prior month is missing, or the badge "
                            f"is not '<x>% MoM'")
            else:
                lvl = bym[t_ym][0]
                exp = (lvl - bym[prev_ym][0]) / bym[prev_ym][0] * 100
                if abs(float(tn.group(0)) - lvl) <= 0.051 and abs(float(cn.group(1)) - exp) <= 0.051:
                    findings.append({'check': mname, 'pass': True, 'severity': 'ok',
                                     'note': f"{tile['lbl']} {tile['val']} {tile['chg']} = source {lvl:.3f} ({exp:+.2f}% MoM)"})
                else:
                    fail(mname, f"tile '{tile['lbl']}' {tile.get('val')} / {tile.get('chg')} vs source "
                                f"{lvl:.3f} ({exp:+.2f}% MoM)")
            m3 = re.search(r'3M ann\.: ([-+]?\d+(?:\.\d+)?)%', str(tile.get('sub', '')))
            if m3 and t_ym:
                back = (t_ym[0], t_ym[1] - 3) if t_ym[1] > 3 else (t_ym[0] - 1, t_ym[1] + 9)
                if t_ym in bym and back in bym and bym[back][0]:
                    exp3 = ((bym[t_ym][0] / bym[back][0]) ** 4 - 1) * 100
                    if abs(float(m3.group(1)) - exp3) <= 0.051:
                        findings.append({'check': mname + ' (3M ann.)', 'pass': True, 'severity': 'ok',
                                         'note': f'{m3.group(1)}% = source {exp3:.2f}%'})
                    else:
                        fail(mname + ' (3M ann.)', f"tile sub-line 3M ann. {m3.group(1)}% vs source {exp3:.2f}%")
                else:
                    fail(mname + ' (3M ann.)', 'tile quotes a 3M annualized pace but the source cannot support it')
            ym_ = re.search(r"YoY ([A-Z][a-z]{2}'\d{2}): ([-+]?\d+(?:\.\d+)?)%", str(tile.get('sub', '')))
            if (ym_ and _label_ym(ym_.group(1), today) == _label_ym(c_lbl, today)
                    and abs(float(ym_.group(2)) - float(c_val)) <= 0.051):
                findings.append({'check': name, 'pass': True, 'severity': 'ok',
                                 'note': f"{tile['lbl']} sub YoY {ym_.group(1)} {ym_.group(2)}% = {c_lbl} {c_val}"})
            else:
                fail(name, f"tile '{tile['lbl']}' sub-line YoY "
                           f"{ym_.groups() if ym_ else 'missing'} vs chart last point {c_lbl} {c_val}")
            continue
        t_ym = _label_ym(re.search(r"[A-Z][a-z]{2}'\d{2}", tile['lbl']).group(0), today) \
            if re.search(r"[A-Z][a-z]{2}'\d{2}", tile['lbl']) else None
        num = re.search(r'[-+]?\d+(?:\.\d+)?', str(tile.get('val', '')).replace(',', ''))
        t_val = float(num.group(0)) if num else None
        ok_month = t_ym == _label_ym(c_lbl, today)
        ok_val = t_val is not None and abs(t_val - float(c_val)) <= 0.051 + (0.5 if key == 'bls' else 0)
        if ok_month and ok_val:
            findings.append({'check': name, 'pass': True, 'severity': 'ok',
                             'note': f"{tile['lbl']} {tile['val']} = {c_lbl} {c_val}"})
        else:
            fail(name, f"tile '{tile['lbl']}' {tile.get('val')} vs chart last point {c_lbl} {c_val}")
    return findings


def check_cross_source(data):
    """Pass 3i — Cross-source agreement check.

    The dashboard aggregates from FRED, BLS, BEA, and EIA. FRED republishes
    upstream BLS/BEA series — so the value on FRED for, e.g., UNRATE
    should match the underlying BLS value to within rounding. A
    divergence indicates one of:
      - One side has not yet published a revision.
      - Collector pulled stale/cached data from one path.
      - Upstream publishing bug.

    Cheap, low-noise: only checks 4 anchor series. Network-gated by the
    same FRED_KEY / BLS_KEY presence the rest of the validator uses.
    No-op (returns 'skipped' findings) when keys are missing — never
    blocks CI.
    """
    findings = []

    # Pairs of (anchor_series_in_raw_data, FRED id, BLS id, tolerance_pct).
    # Anchor series is what the collector stored under `data[<key>]`.
    pairs = [
        ('unrate',    'UNRATE',     'LNS14000000', 0.05),
        ('cpi_all',   'CPIAUCSL',   'CUUR0000SA0', 0.001),
        ('core_cpi',  'CPILFESL',   'CUUR0000SA0L1E', 0.001),
    ]

    if not FRED_KEY or not BLS_KEY:
        findings.append({
            'check': 'Cross-source agreement: FRED+BLS keys',
            'pass': True, 'severity': 'skipped',
            'note': 'Keys not configured — cross-source check skipped',
        })
        return findings

    for anchor_key, fred_id, bls_id, tol_frac in pairs:
        f = _fred_latest(fred_id)
        b = _bls_latest(bls_id)
        if not f or not b:
            findings.append({
                'check':    f'Cross-source: {anchor_key} (FRED vs BLS)',
                'pass':     True,
                'severity': 'skipped',
                'note':     f'one side unavailable (fred={bool(f)}, bls={bool(b)})',
            })
            continue
        _, fv = f
        _, bv = b
        diff = abs(fv - bv)
        # Tolerance is the larger of (fraction of value, absolute floor 0.05).
        # Floor keeps the check sane for small-magnitude rates (e.g.
        # unemployment 4.3% — 5% fractional tolerance ≈ 0.2pp).
        tol = max(tol_frac * abs(bv), 0.05)
        agrees = diff <= tol
        findings.append({
            'check':    f'Cross-source: {anchor_key} (FRED vs BLS)',
            'pass':     agrees,
            'severity': 'ok' if agrees else 'warning',
            'metric':   anchor_key,
            'fred':     fv,
            'bls':      bv,
            'diff':     round(diff, 4),
            'tol':      round(tol, 4),
            'note':     None if agrees else (
                f'FRED {fv} vs BLS {bv} (Δ={diff:.4f}, tol={tol:.4f}). '
                f'One side may be stale or revised.'
            ),
        })
        if not agrees:
            print(f'  ⚠ {anchor_key}: FRED={fv} BLS={bv} Δ={diff:.4f}')

    return findings


def build_report(internal, sources, staleness, visual=None, vision_review=None, shock_tracker=None, earnings=None, panel_data=None, metric_consistency=None, schema_contract=None, collector_errors=None, seed_drift=None, cross_source=None, chart_contracts=None):
    """Compile all findings into a validation report."""
    if visual is None:
        visual = []
    if vision_review is None:
        vision_review = []
    if shock_tracker is None:
        shock_tracker = []
    if earnings is None:
        earnings = []
    if panel_data is None:
        panel_data = []
    if metric_consistency is None:
        metric_consistency = []
    if schema_contract is None:
        schema_contract = []
    if collector_errors is None:
        collector_errors = []
    if seed_drift is None:
        seed_drift = []
    if cross_source is None:
        cross_source = []
    if chart_contracts is None:
        chart_contracts = []
    all_findings = (internal + sources + staleness + visual + vision_review +
                    shock_tracker + earnings + panel_data + metric_consistency +
                    schema_contract + collector_errors + seed_drift +
                    cross_source + chart_contracts)

    n_pass = sum(1 for f in all_findings if f.get('pass'))
    n_fail = sum(1 for f in all_findings if not f.get('pass') and f.get('severity') != 'skipped')
    n_skip = sum(1 for f in all_findings if f.get('severity') == 'skipped')
    n_critical = sum(1 for f in all_findings if f.get('severity') in ('critical', 'divergence'))

    status = 'PASS'
    # A single chart-contract failure blocks publishing on its own: it means a
    # number on the page (and in the subscriber email) disagrees with its
    # source. Other passes keep the CRITICAL_THRESHOLD tolerance.
    contract_fail = any(not f.get('pass') and f.get('severity') == 'critical'
                        for f in chart_contracts)
    # Same for a JS error raised while building a tab: the tab then shows
    # fallback values (Oil tiles sat on hard-coded Mar'26 numbers for 2 months).
    tab_js_fail = any(not f.get('pass') and f.get('severity') == 'critical'
                      and 'after visiting every tab' in f.get('check', '')
                      for f in visual)
    if n_critical >= CRITICAL_THRESHOLD or contract_fail or tab_js_fail:
        status = 'FAIL'
    elif n_fail > 0:
        status = 'WARN'

    report = {
        'validated_at': datetime.datetime.utcnow().isoformat() + 'Z',
        'status': status,
        'summary': {
            'total_checks': len(all_findings),
            'passed': n_pass,
            'failed': n_fail,
            'skipped': n_skip,
            'critical_divergences': n_critical,
        },
        'internal_consistency': internal,
        'source_verification': sources,
        'staleness': staleness,
        'shock_tracker': shock_tracker,
        'panel_data_consistency': panel_data,
        'metric_consistency': metric_consistency,
        'earnings_verbatim': earnings,
        'schema_contract': schema_contract,
        'collector_errors': collector_errors,
        'seed_drift': seed_drift,
        'visual_qa': visual,
        'visual_review': vision_review,
        'cross_source': cross_source,
        'chart_contracts': chart_contracts,
    }
    return report


# ═══════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════

def validate():
    print('[Agent 6 — Validator] Starting data quality checks...')

    # Load inputs
    if not HTML_FILE.exists():
        print('ERROR: index.html missing'); sys.exit(1)
    if not RAW_FILE.exists():
        print('ERROR: raw_data.json missing'); sys.exit(1)

    html = HTML_FILE.read_text(encoding='utf-8')
    raw = json.loads(RAW_FILE.read_text())
    data = raw.get('data', {})
    # Same manual overrides the renderer drew with (data/overrides.json next to
    # raw_data.json), so every check compares the page to identical inputs.
    from _overrides import apply_overrides
    apply_overrides(data, RAW_FILE.parent / 'overrides.json')
    collected_at = raw.get('collected_at', '')

    sig_vals = {}
    if SIG_FILE.exists():
        sig = json.loads(SIG_FILE.read_text())
        sig_vals = sig.get('values', {})

    # Pass 1: Internal consistency
    print('\n  ── Pass 1: Internal Consistency (HTML vs raw_data) ──')
    internal = check_internal(html, data, sig_vals)
    ic_pass = sum(1 for f in internal if f.get('pass'))
    ic_fail = sum(1 for f in internal if not f.get('pass'))
    print(f'  {ic_pass} passed, {ic_fail} failed')

    # Pass 2: Source verification (fresh API calls)
    print('\n  ── Pass 2: Source Verification (fresh API spot-checks) ──')
    sources = check_sources(data)

    # Pass 3: Staleness
    print('\n  ── Pass 3: Staleness Checks ──')
    staleness = check_staleness(data, collected_at)
    stale_count = sum(1 for f in staleness if f.get('severity') == 'stale')
    if stale_count:
        print(f'  {stale_count} series stale')
    else:
        print(f'  All series within expected freshness windows')

    # Pass 3b: Shock tracker structure + MMA consistency
    print('\n  ── Pass 3b: Shock Tracker Structure ──')
    shock_tracker = check_shock_tracker(html)
    st_pass = sum(1 for f in shock_tracker if f.get('pass'))
    st_fail = sum(1 for f in shock_tracker if not f.get('pass'))
    print(f'  {st_pass} passed, {st_fail} failed')

    # Pass 3d: Panel title ↔ data const month consistency
    print('\n  ── Pass 3d: Panel Title vs Data Const Month Consistency ──')
    panel_data = check_panel_data_consistency(html)
    pd_pass = sum(1 for f in panel_data if f.get('pass'))
    pd_fail = sum(1 for f in panel_data if not f.get('pass') and f.get('severity') != 'skipped')
    print(f'  {pd_pass} passed, {pd_fail} failed')

    # Pass 3e: Cross-surface metric consistency
    print('\n  ── Pass 3e: Cross-Surface Metric Consistency ──')
    metric_consistency = check_metric_consistency(html, data, sig_vals)
    mc_pass = sum(1 for f in metric_consistency if f.get('pass'))
    mc_fail = sum(1 for f in metric_consistency if not f.get('pass') and f.get('severity') != 'skipped')
    print(f'  {mc_pass} passed, {mc_fail} failed')

    # Pass 3f: Schema contract — renderer reads vs collector writes (static)
    print('\n  ── Pass 3f: Schema Contract (collector ↔ renderer keys) ──')
    schema_contract = check_schema_contract()
    sc_pass = sum(1 for f in schema_contract if f.get('pass'))
    sc_fail = sum(1 for f in schema_contract if not f.get('pass'))
    print(f'  {sc_pass} passed, {sc_fail} failed')

    # Pass 3g: Seed drift (FC_MACRO.actNN vs fresh recompute)
    print('\n  ── Pass 3g: Seed Drift (static seeds vs raw data) ──')
    seed_drift = check_seed_drift(html, data)
    sd_pass = sum(1 for f in seed_drift if f.get('pass'))
    sd_fail = sum(1 for f in seed_drift if not f.get('pass'))
    print(f'  {sd_pass} passed, {sd_fail} failed')

    # Pass 3h: Collector errors (FRED/BLS 4xx surfaced from raw_data['errors'])
    print('\n  ── Pass 3h: Collector Errors (API fetch failures) ──')
    collector_errors = check_collector_errors(raw)
    ce_pass = sum(1 for f in collector_errors if f.get('pass'))
    ce_fail = sum(1 for f in collector_errors if not f.get('pass'))
    print(f'  {ce_pass} passed, {ce_fail} failed')

    # Pass 3i: Cross-source agreement (FRED vs BLS for shared anchor metrics)
    print('\n  ── Pass 3i: Cross-Source Agreement (FRED vs BLS) ──')
    cross_source = check_cross_source(data)
    cs_pass = sum(1 for f in cross_source if f.get('pass') and f.get('severity') != 'skipped')
    cs_fail = sum(1 for f in cross_source if not f.get('pass'))
    cs_skip = sum(1 for f in cross_source if f.get('severity') == 'skipped')
    print(f'  {cs_pass} passed, {cs_fail} failed, {cs_skip} skipped')

    # Pass 3j: Chart contracts (every monthly point vs source; tile ↔ chart)
    print('\n  ── Pass 3j: Chart Contracts (monthly points vs source) ──')
    chart_contracts = check_chart_contracts(html, data)
    cc_pass = sum(1 for f in chart_contracts if f.get('pass') and f.get('severity') != 'skipped')
    cc_fail = sum(1 for f in chart_contracts if not f.get('pass'))
    cc_skip = sum(1 for f in chart_contracts if f.get('severity') == 'skipped')
    print(f'  {cc_pass} passed, {cc_fail} failed, {cc_skip} skipped')
    for f in chart_contracts:
        if not f.get('pass'):
            print(f"    🔴 {f['check']}: {f.get('note', '')}")

    # Pass 3c: Earnings commentary factuality (JSON structure + verbatim enforcement)
    print('\n  ── Pass 3c: Earnings Commentary Factuality ──')
    earnings = check_earnings_verbatim()
    e_pass = sum(1 for f in earnings if f.get('pass'))
    e_fail = sum(1 for f in earnings if not f.get('pass') and f.get('severity') != 'skipped')
    e_skip = sum(1 for f in earnings if f.get('severity') == 'skipped')
    print(f'  {e_pass} passed, {e_fail} failed, {e_skip} skipped')

    # Pass 4: Visual QA (DOM checks via Playwright, if available)
    print('\n  ── Pass 4: Visual QA (DOM-based rendering checks) ──')
    visual = check_visual()
    vqa_pass = sum(1 for f in visual if f.get('pass'))
    vqa_fail = sum(1 for f in visual if not f.get('pass') and f.get('severity') != 'skipped')
    vqa_skip = sum(1 for f in visual if f.get('severity') == 'skipped')
    if vqa_skip:
        print(f'  Skipped ({visual[0].get("reason", "unavailable")})')
    else:
        print(f'  {vqa_pass} passed, {vqa_fail} failed')

    # Pass 5: Visual Review — Claude vision analysis of screenshots (Agent 8)
    print('\n  ── Pass 5: Visual Review (AI vision analysis — Agent 8) ──')
    vision_review = check_visual_review()
    vr_pass = sum(1 for f in vision_review if f.get('pass'))
    vr_fail = sum(1 for f in vision_review if not f.get('pass') and f.get('severity') != 'skipped')
    vr_skip = sum(1 for f in vision_review if f.get('severity') == 'skipped')
    if vr_skip:
        print(f'  Skipped ({vision_review[0].get("reason", "unavailable")})')
    else:
        print(f'  {vr_pass} passed, {vr_fail} failed')

    # Build and save report
    report = build_report(internal, sources, staleness, visual, vision_review, shock_tracker, earnings, panel_data, metric_consistency, schema_contract, collector_errors, seed_drift, cross_source, chart_contracts)
    RPT_FILE.write_text(json.dumps(report, indent=2), encoding='utf-8')

    # Summary
    s = report['summary']
    status = report['status']
    status_icon = '✅' if status == 'PASS' else '⚠️' if status == 'WARN' else '❌'
    print(f'\n[Agent 6] {status_icon} Validation {status} — '
          f'{s["passed"]}/{s["total_checks"]} checks passed, '
          f'{s["critical_divergences"]} critical divergences')
    print(f'  Report saved to {RPT_FILE.name}')

    # Print divergences for visibility
    for section_name, section in [('Internal', internal), ('Source', sources),
                                   ('Staleness', staleness), ('Visual', visual),
                                   ('Vision', vision_review),
                                   ('PanelData', panel_data),
                                   ('MetricConsistency', metric_consistency),
                                   ('SchemaContract', schema_contract),
                                   ('CollectorErrors', collector_errors),
                                   ('SeedDrift', seed_drift),
                                   ('ChartContracts', chart_contracts)]:
        for f in section:
            if not f.get('pass') and f.get('severity') != 'skipped':
                print(f'  → [{section_name}] {f["check"]}: {f.get("severity", "fail")}')

    return status != 'FAIL'


if __name__ == '__main__':
    sys.exit(0 if validate() else 1)
