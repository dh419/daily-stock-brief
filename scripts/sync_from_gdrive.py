import os
import io
import sys
import json
import argparse
from datetime import datetime, timezone, timedelta
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import generate_stock_brief as gsb
import nxt_reconcile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS_DIR = os.path.join(REPO_ROOT, 'docs')
FOLDER_ID = '1yxtjIIWVriE4u5ikOG-fh2FQY5fh853_'  # dashboard_incoming/daily-stock-brief
KST = timezone(timedelta(hours=9))


def resolve_target_datetime(session: str, now_kst: datetime, event_name: str) -> datetime:
    """Resolve the brief's target KST date when a delayed cron fires after midnight."""
    if event_name == 'schedule':
        if session == 'evening' and now_kst.hour < 19:
            return now_kst - timedelta(days=1)
        if session == 'morning' and now_kst.hour < 6:
            return now_kst - timedelta(days=1)
    elif session == 'evening' and now_kst.hour < 12:
        return now_kst - timedelta(days=1)
    return now_kst


def is_within_grace_window(session: str, now_kst: datetime, target_kst: datetime) -> bool:
    """Wait 1h 25m (06:30~07:55 / 20:05~21:30 KST) for Gemini App upload before failing."""
    if os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
        return False
    if target_kst.date() != now_kst.date():
        return False
    hm = now_kst.hour * 60 + now_kst.minute
    if session == 'morning':
        return 390 <= hm < 475
    return 1205 <= hm < 1290


def extract_night_futures_pct(data):
    """Extract overnight KOSPI200 night futures % change from Gemini App JSON (or None)."""
    import re
    val = data.get('nightFuturesPct')
    if isinstance(val, (int, float)):
        return float(val) if abs(float(val)) <= 10.0 else None
    if isinstance(val, str):
        m = re.search(r'([+-]?\d+(?:\.\d+)?)', val)
        if m and abs(float(m.group(1))) <= 10.0:
            return float(m.group(1))
    # Fallback: look for explicit '야간선물' entry in macroCards or indicators
    for item in data.get('macroCards', []):
        if '야간선물' in str(item.get('title', '')):
            m = re.search(r'([+-]?\d+(?:\.\d+)?)%', str(item.get('change', '')))
            if m and abs(float(m.group(1))) <= 10.0:
                return float(m.group(1))
    for item in data.get('indicators', []):
        if '야간선물' in str(item.get('name', '')):
            m = re.search(r'([+-]?\d+(?:\.\d+)?)%', str(item.get('detail', '')))
            if m and abs(float(m.group(1))) <= 10.0:
                return float(m.group(1))
    return None


def apply_quant_engine(data, today_str):
    """Replace LLM-made numbers with the deterministic quant engine forecast.
    LLM narrative (desc) is kept as context; numbers come only from the model."""
    nf_pct = extract_night_futures_pct(data)
    try:
        import quant_engine as qe
        fc = qe.latest_forecast(night_fut_today=nf_pct)
    except Exception as e:
        # Never silently publish placeholder text ('엔진 자동 산출 예정') as a broken dashboard!
        # Raising fails the CI run so the next 10-min cron retries automatically (and alerts on failure).
        has_placeholder = any(
            '엔진 자동 산출' in str(t.get('band', '')) or '엔진 자동 산출' in str(t.get('gap', ''))
            for t in data.get('targets', [])
        )
        if has_placeholder:
            raise RuntimeError(f"[quant] engine failed and Drive JSON has no fallback numeric bands: {e}") from e
        print(f"[quant] engine failed, keeping LLM numbers: {e}")
        data.setdefault('quantLogic', {})['regime'] = '⚠ 퀀트엔진 실패 - LLM 수치(참고용)'
        return
    llm_desc = {t.get('code'): t.get('desc', '') for t in data.get('targets', [])}
    targets = qe.to_brief_targets(fc)
    for t in targets:
        extra = llm_desc.get(t['code'])
        if extra:
            t['desc'] += f" | {extra}"
        t.pop('quant', None)
    data['targets'] = targets
    data['indicators'] = qe.to_brief_indicators(fc, data.get('indicators'))
    k = fc['kospi']
    nf_tag = f" · 야간선물 {nf_pct:+.2f}% 반영" if k.get('night_fut_used') else " · 야간선물 미반영"
    data['quantLogic'] = {
        'regime': f"v2.0 Huber+L2 앙상블 (LOO-CV·반감기120일) · 일변동성 {k['vol']:.2f}%{nf_tag}",
        'score': ' / '.join(f"{n} {fc[c]['call']} {fc[c]['p_up']*100:.0f}%" for c, n in
                           [('kospi', '코스피'), ('samsung', '삼성'), ('skhynix', '하이닉스')]),
        'bandRule': '비대칭 조건부 방향구간 (원점 대칭 탈피) · 콜 기준 P≥60%',
        'rationale': '입력: ' + ', '.join(f"{a}={b:+.2f}" for a, b in k['inputs'].items()),
    }
    os.makedirs(os.path.join(REPO_ROOT, 'forecasts'), exist_ok=True)
    with open(os.path.join(REPO_ROOT, 'forecasts', f'{today_str}.json'), 'w', encoding='utf-8') as f:
        json.dump(fc, f, ensure_ascii=False, indent=2, default=float)


def apply_morning_forecast_to_evening(data: dict, target_str: str) -> bool:
    """Deterministically inject morning quant forecast bands into evening JSON so
    evening target cards and audit_history.json never lose the predicted band or call."""
    fc_path = os.path.join(REPO_ROOT, 'forecasts', f'{target_str}.json')
    if not os.path.exists(fc_path):
        print(f"[quant] No morning forecast file at {fc_path}; keeping evening JSON as-is.")
        return False

    with open(fc_path, 'r', encoding='utf-8') as f:
        fc = json.load(f)

    code_map = {
        'KOSPI': ('kospi', 'kospi'),
        '005930': ('samsung', 'samsung'),
        '000660': ('skhynix', 'skhynix'),
    }
    arrow_map = {'UP': '▲', 'DOWN': '▼', 'NO-CALL': '―'}

    for t in data.get('targets', []):
        code = str(t.get('code', ''))
        if code not in code_map:
            continue
        q_key, audit_key = code_map[code]
        o = fc.get(q_key)
        if not o:
            continue

        arr = arrow_map.get(o.get('call', 'NO-CALL'), '―')
        p_pct = round(float(o.get('p_up', 0.5)) * 100)
        b_lo = float(o['band_lo'])
        b_hi = float(o['band_hi'])
        center = float(o['center'])
        t_lo = float(o.get('tail_q10', b_lo))
        t_hi = float(o.get('tail_q90', b_hi))

        # 1. Force numeric band into t['gap'] so render_band_meter(..., 'evening') always draws the band bar
        t['gap'] = f"오전예측: {b_lo:+.2f}% ~ {b_hi:+.2f}% ({arr} {p_pct}%)"

        # 2. Re-evaluate band hit if actual % is already in t['band']
        act_v = gsb.extract_single_pct(t.get('band', ''))
        if act_v is not None:
            is_hit = (b_lo <= act_v <= b_hi)
            t['band'] = f"실제: {act_v:+.2f}% ({'⭕ 적중' if is_hit else '❌ 이탈'})"

        # 3. Ensure morning forecast context (expected center & 80% tail) is visible in t['desc']
        morning_note = f"[오전 퀀트: 기대 {center:+.2f}% · {arr} {p_pct}% · 꼬리80% {t_lo:+.1f}%~{t_hi:+.1f}%]"
        desc = str(t.get('desc', ''))
        if '[오전 퀀트:' not in desc:
            t['desc'] = f"{desc} {morning_note}".strip()

        # 4. Normalize todayAudit[audit_key] so audit_history.json & 30d SVG chart always have numeric pred band
        audit = data.get('todayAudit')
        if isinstance(audit, dict):
            old_val = str(audit.get(audit_key, ''))
            act_part = old_val.split('/', 1)[1].strip() if '/' in old_val else (
                f"실제 {act_v:+.2f}%" if act_v is not None else ''
            )
            pred_part = f"예측 {b_lo:+.2f}%~{b_hi:+.2f}%({arr}{p_pct}%)"
            audit[audit_key] = f"{pred_part} / {act_part}" if act_part else pred_part

    print(f"[quant] Injected morning forecast bands from {fc_path} into evening brief.")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--session', choices=['morning', 'evening'], default='morning')
    args = parser.parse_args()

    sa_json = os.environ.get('GDRIVE_SA_KEY')
    if not sa_json:
        raise ValueError("GDRIVE_SA_KEY environment variable is missing.")

    event_name = os.environ.get('GITHUB_EVENT_NAME', '')
    now_kst = datetime.now(KST)
    target_kst = resolve_target_datetime(args.session, now_kst, event_name)
    target_str = target_kst.strftime('%Y-%m-%d')
    month_part = target_kst.strftime('%Y-%m')
    expected_name = f"{target_str}-stock-{args.session}.json"
    out_dir = os.path.join(DOCS_DIR, month_part)
    out_file = os.path.join(out_dir, f"{target_str}-{args.session}.html")

    if event_name != 'workflow_dispatch' and os.path.exists(out_file):
        print(f"Brief already published at {out_file}; skipping scheduled check.")
        return

    creds = service_account.Credentials.from_service_account_info(
        json.loads(sa_json),
        scopes=['https://www.googleapis.com/auth/drive.readonly'],
    )
    service = build('drive', 'v3', credentials=creds)
    res = service.files().list(
        q=f"'{FOLDER_ID}' in parents and name = '{expected_name}' and trashed = false",
        orderBy='modifiedTime desc',
        pageSize=5,
        fields='files(id, name, modifiedTime)',
    ).execute()
    files = res.get('files', [])

    if files:
        target = files[0]
        print(f"Fetching {target['name']} (ID: {target['id']})...")
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, service.files().get_media(fileId=target['id']))
        done = False
        while not done:
            _, done = downloader.next_chunk()

        data = json.loads(buf.getvalue().decode('utf-8'))
        if args.session == 'evening':
            if target_kst.weekday() < 5:
                apply_morning_forecast_to_evening(data, target_str)
            nxt_reconcile.reconcile_evening_data(data, target_str)
        elif args.session == 'morning':
            if target_kst.weekday() < 5:
                apply_quant_engine(data, target_str)
            _, prev_closes = nxt_reconcile.reconcile_previous_evening(
                target_kst, DOCS_DIR, gsb.AUDIT_HISTORY_PATH
            )
            nxt_reconcile.annotate_morning_data(data, prev_closes)
        html = gsb.render_html(data, args.session, now_kst)
        os.makedirs(out_dir, exist_ok=True)
        with open(out_file, 'w', encoding='utf-8') as f:
            f.write(html)
        print(f"Generated from Drive JSON: {out_file}")
        return

    if os.path.exists(out_file):
        print(f"Brief already published today at {out_file}; skipping.")
        return

    if is_within_grace_window(args.session, now_kst, target_kst):
        print(f"Waiting for Gemini App upload ({expected_name}) within 1h 25m grace window...")
        return

    raise FileNotFoundError(
        f"Missing Gemini App output: {expected_name} not found in dashboard_incoming/daily-stock-brief."
    )


if __name__ == '__main__':
    main()
