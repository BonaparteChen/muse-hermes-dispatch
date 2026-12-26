#!/usr/bin/env python3
"""dispatch.py — 派单通道参考实现（模板版）。

单控制端经 SSH 向本地 Bot 团队派单：先登记期望 → 版本门 → 备齐验传后落单 →
立即拉起 → 按单核验证据（会话/回执/双账三探针，探针失败先于一切分类）→
分段结清（执行完成与聊天送达分开，结清须带渠道引用）。

使用前按 config.example.yaml 替换本文件头部的安装参数（SSH 别名、共享目录、
解释器、版本基线路径与 TARGETS 目标映射）。实例值均为示例。
用法：
  派单： dispatch.py --order-id X --target T --order-file F --remote-name inbox.txt --artifact REPLY-X.md [--timeout-min 10]
  结清： dispatch.py --resolve chat_delivered|failure_notified|alert_notified --order-id X [--chat-ref MSG]
"""
import argparse, fcntl, json, os, re, subprocess, sys, time
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(HERE, 'pipeline-expectations.json')
LOCKFILE = REGISTRY + '.lock'
SSH = ['ssh', '-F', os.path.expanduser('~/.ssh/config'), '-o', 'BatchMode=yes', 'bot-host']
SCP = ['scp', '-F', os.path.expanduser('~/.ssh/config'), '-o', 'BatchMode=yes']
ML = r'C:\Users\Example\AppData\Local\hermes\shared\dispatch-link'
PYPC = r'C:\Users\Example\AppData\Local\hermes\tools\python\python.exe'
DEFAULT_STAMP = r'C:\Users\Example\AppData\Local\hermes\hermes-agent\install-stamp.json'

TARGETS = {
    # 示例映射：home = Bot 运行时目录；profile = 该 home 下的 profile 名（None 为根实例）；
    # port = 该目标 /api/status 端口（同一安装的 profile 可共用其 home 网关端口）。
    'lead':     {'home': r'C:\Users\Example\AppData\Local\hermes', 'profile': None, 'port': 9000},
    'worker-a': {'home': r'C:\Users\Example\AppData\Local\hermes', 'profile': 'worker-a', 'port': 9000},
    'worker-b': {'home': r'C:\Users\Example\AppData\Local\hermes-team-b', 'profile': 'worker-b', 'port': 9001},
}

def now_cst():
    return datetime.now(CST)

def fmt(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S CST')

def run(cmd, timeout=120):
    """返回 (rc, out, timed_out)。超时不抛异常（A4/R-04），由调用方按证据分类。"""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        out = (p.stdout or b'').decode('utf-8', errors='replace') + (p.stderr or b'').decode('utf-8', errors='replace')
        return p.returncode, out, False
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b'').decode('utf-8', errors='replace') if isinstance(e.stdout, bytes) else (e.stdout or '')) + \
              ((e.stderr or b'').decode('utf-8', errors='replace') if isinstance(e.stderr, bytes) else (e.stderr or ''))
        return -1, out, True

# ---------- 期望登记：全部读-改-写在同一把锁内（A4） ----------

class Registry:
    def __enter__(self):
        self._lf = open(LOCKFILE, 'a+')
        fcntl.flock(self._lf, fcntl.LOCK_EX)
        with open(REGISTRY, 'r', encoding='utf-8') as f:
            self.doc = json.load(f)
        return self
    def save(self):
        tmp = REGISTRY + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.doc, f, ensure_ascii=False, indent=1)
        os.replace(tmp, REGISTRY)
    def __exit__(self, *a):
        fcntl.flock(self._lf, fcntl.LOCK_UN)
        self._lf.close()
    def find(self, order_id):
        for e in self.doc.get('expectations', []):
            if e.get('order_id') == order_id:
                return e
        return None
    def update(self, order_id, **kw):
        e = self.find(order_id)
        if e is not None:
            e.update(kw)
        self.save()
        return e

def ps_quote(s):
    return "'" + s.replace("'", "''") + "'"

def remote_py(code, timeout=60):
    rc, out, to = run(SSH + [f'"{PYPC}" -c "{code}"'], timeout=timeout)
    return rc, out, to

def parse_json_payload(out):
    """从命令输出里逐行回找可解析的 JSON（对象或数组）。错误文本（如 [Errno 2]）不触发异常，
    找不到返回 None，调用方按『查询失败』处理，禁止当作『查无』（阻断 4）。"""
    if not out:
        return None
    for line in reversed(out.strip().splitlines()):
        s = line.strip()
        if s.startswith('{') or s.startswith('['):
            try:
                return json.loads(s)
            except Exception:
                continue
    return None

def classify_land(scp_rc, scp_timed_out, probe_state, size_match):
    """落单三分（阻断 1）：'landed' 已落（直传成功或探针验到同尺寸文件）；
    'failed' 确证未落（SCP 明确失败且探针确证远端无此文件）；'unknown' 落点未知，禁失败结清。"""
    if scp_rc == 0 and not scp_timed_out:
        return 'landed'
    if probe_state == 'present' and size_match:
        return 'landed'
    if probe_state == 'absent' and not scp_timed_out:
        return 'failed'
    return 'unknown'

def classify_completion(oneshot_rc, probe_error, reply_ok, sessions, ledger_ok, timed_out):
    """完工分类（纯函数，便于离线反例）。任一探针失败先于一切结论含非零码（阻断 4 复判修法，
    2026-12-26 Astra 复判指出：rc=1＋探针失败不得先落 ONESHOT_FAILED 按失败结清）；
    探针全好时非零码（3 除外）优先于证据（阻断 2 一行项）。原始 rc 由调用方另存条目。"""
    if probe_error:
        return 'PROBE_FAILED_UNRESOLVED'
    if oneshot_rc == 3:
        return 'DETACHED_AWAITING_INPUT'
    if oneshot_rc not in (None, 0):
        return 'ONESHOT_FAILED'
    if reply_ok and sessions and ledger_ok:
        return 'PC_COMPLETED'
    if reply_ok and sessions and not ledger_ok:
        return 'PC_COMPLETED_LEDGER_MISSING'
    if sessions and not reply_ok:
        return 'ACCEPTED_RUNNING_ASYNC' if timed_out else 'LAUNCHED_UNVERIFIED'
    if reply_ok and not sessions:
        return 'EVIDENCE_INCOMPLETE'
    return 'NO_PICKUP'

# ---------- A5：版本门查运行态 ----------

def version_gate(t):
    """返回 (ok, detail)。运行版来自目标端口 /api/status，基线来自 install-stamp.json。"""
    stamp = t['home'] + r'\hermes-agent\install-stamp.json'
    # 远程一行式代码：禁止内嵌双引号（外层 -c "..." 会被截断），失败即无输出按缺证处理。
    code = (
        "import json,urllib.request,os,sys;"
        f"st=json.loads(urllib.request.urlopen('http://127.0.0.1:{t['port']}/api/status',timeout=5).read());"
        f"p1=r'{stamp}';p2=r'{DEFAULT_STAMP}';"
        "b=(json.load(open(p1)) if os.path.exists(p1) else json.load(open(p2)) if os.path.exists(p2) else {});"
        "print(json.dumps({'running':st.get('version'),'gateway_running':st.get('gateway_running'),'overall':st.get('overall'),'baseline':b.get('baseVersion')}))"
    )
    rc, out, to = remote_py(code, timeout=60)
    d = parse_json_payload(out)
    if not isinstance(d, dict):
        return False, {'gate_error': 'status_query_failed', 'raw': out[-200:]}
    ok = bool(d.get('gateway_running')) and d.get('overall') == 'ok' \
        and d.get('baseline') is not None and d.get('running') == d.get('baseline')
    return ok, d

# ---------- A3：按单证据 ----------

def oneshot_sessions(t, since_epoch):
    base = t['home'].replace('\\', '/')
    db = base + (f"/profiles/{t['profile']}/state.db" if t['profile'] else '/state.db')
    code = ("import sqlite3,sys,json; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True); "
            "rows=c.execute('SELECT id FROM sessions WHERE source=? AND started_at>=? ORDER BY started_at', (sys.argv[3], float(sys.argv[2]))).fetchall(); "
            "print(json.dumps([r[0] for r in rows]))")
    rc, out, to = run(SSH + [f'"{PYPC}" -c "{code}" "{db}" "{since_epoch}" "oneshot"'], timeout=60)
    d = parse_json_payload(out)
    if not isinstance(d, list):
        return {'probe_ok': False, 'sessions': None, 'raw': out[-200:]}
    return {'probe_ok': True, 'sessions': d}

def reply_evidence(artifact, order_id, since_epoch):
    path = ML + '\\' + artifact
    code = ("import os,sys,json; p=sys.argv[1]; ex=os.path.exists(p);"
            "d={'present':ex,'size':(os.stat(p).st_size if ex else 0),'mtime':(os.stat(p).st_mtime if ex else 0),"
            "'first_line':(open(p,encoding='utf-8',errors='replace').readline().strip()[:200] if ex else '')};"
            "print(json.dumps(d))")
    rc, out, to = run(SSH + [f'"{PYPC}" -c "{code}" "{path}"'], timeout=60)
    d = parse_json_payload(out)
    if not isinstance(d, dict):
        return {'present': False, 'ok': False, 'probe_ok': False, 'raw': out[-200:]}
    d['probe_ok'] = True
    d['ok'] = bool(d.get('present') and d.get('size', 0) > 0
                   and d.get('mtime', 0) >= since_epoch - 5
                   and order_id in d.get('first_line', ''))
    return d

def ledger_evidence(order_id):
    code = ("import json,sys; ml=sys.argv[1]; oid=sys.argv[2];"
            "s=json.load(open(ml+r'\\orders.state.json',encoding='utf-8')); o=s.get('orders',{}).get(oid,{});"
            "jl=any((lambda e: e.get('order_id')==oid and e.get('status')=='delivered')(json.loads(line)) "
            "for line in open(ml+r'\\orders.jsonl',encoding='utf-8',errors='replace') if line.strip().startswith('{'));"
            "print(json.dumps({'state_status':o.get('status'),'jsonl_delivered':jl}))")
    rc, out, to = run(SSH + [f'"{PYPC}" -c "{code}" "{ML}" "{order_id}"'], timeout=60)
    d = parse_json_payload(out)
    if not isinstance(d, dict):
        return {'state_status': None, 'jsonl_delivered': False, 'ok': False, 'probe_ok': False}
    d['probe_ok'] = True
    d['ok'] = (d.get('state_status') == 'delivered') and bool(d.get('jsonl_delivered'))
    return d

def remote_inbox_probe(remote_name):
    """落点探针（阻断 1）：返回 present/absent/error 三态与远端文件大小。"""
    path = ML + '\\inbox\\' + remote_name
    code = ("import os,sys,json; p=sys.argv[1]; ex=os.path.exists(p);"
            "print(json.dumps({'present':ex,'size':(os.stat(p).st_size if ex else 0)}))")
    rc, out, to = run(SSH + [f'"{PYPC}" -c "{code}" "{path}"'], timeout=60)
    d = parse_json_payload(out)
    if not isinstance(d, dict):
        return {'state': 'error', 'size': None}
    return {'state': 'present' if d.get('present') else 'absent', 'size': d.get('size')}

# ---------- 结清（--resolve）：终态＋通知/送达已核对才 settled（A2） ----------

def do_resolve(order_id, resolution, chat_ref):
    with Registry() as reg:
        e = reg.find(order_id)
        if e is None:
            print(json.dumps({'order_id': order_id, 'status': 'NOT_FOUND'}, ensure_ascii=False)); return 2
        if e.get('settled'):
            print(json.dumps({'order_id': order_id, 'status': 'ALREADY_SETTLED', 'entry_status': e.get('status')}, ensure_ascii=False)); return 0
        if resolution == 'alert_notified':
            # 未知/未终态只许记告警（留痕），不许退出巡查（阻断 1）。
            reg.update(order_id, alerted_at=fmt(now_cst()), alerted_chat_ref=chat_ref or '')
            print(json.dumps({'order_id': order_id, 'status': 'ALERT_RECORDED', 'entry_status': e.get('status'), 'settled': False}, ensure_ascii=False)); return 0
        if not (chat_ref or '').strip():
            # 两路结清 chat_ref 必填（阻断 3 一行项）：留渠道痕迹，空值不许结清。
            print(json.dumps({'order_id': order_id, 'status': 'REFUSED_NO_CHAT_REF', 'entry_status': e.get('status')}, ensure_ascii=False)); return 3
        if resolution == 'chat_delivered':
            if e.get('status') != 'PC_COMPLETED':
                print(json.dumps({'order_id': order_id, 'status': 'REFUSED_NOT_PC_COMPLETED', 'entry_status': e.get('status')}, ensure_ascii=False)); return 3
            reg.update(order_id, status='CHAT_DELIVERED', settled=True,
                       chat_delivered_at=fmt(now_cst()), chat_ref=chat_ref)
        else:  # failure_notified：只有确证终态（未落已探明/门拒/确证无接单/执行确证失败）才许结清
            terminal = {'GATE_FAILED_VERSION', 'WRITE_FAILED', 'NO_PICKUP', 'ONESHOT_FAILED'}
            if e.get('status') not in terminal:
                print(json.dumps({'order_id': order_id, 'status': 'REFUSED_NOT_TERMINAL', 'entry_status': e.get('status')}, ensure_ascii=False)); return 3
            reg.update(order_id, status='FAILED_NOTIFIED', settled=True, notified_at=fmt(now_cst()), chat_ref=chat_ref)
        print(json.dumps({'order_id': order_id, 'status': 'RESOLVED', 'resolution': resolution}, ensure_ascii=False)); return 0

# ---------- 派单主流程 ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--order-id', required=True)
    ap.add_argument('--target', choices=sorted(TARGETS))
    ap.add_argument('--order-file')
    ap.add_argument('--remote-name')
    ap.add_argument('--artifact')
    ap.add_argument('--step', default='')
    ap.add_argument('--timeout-min', type=int, default=10)
    ap.add_argument('--resolve', choices=['chat_delivered', 'failure_notified', 'alert_notified'])
    ap.add_argument('--chat-ref', default='')
    a = ap.parse_args()

    if a.resolve:
        return do_resolve(a.order_id, a.resolve, a.chat_ref)
    if not (a.target and a.order_file and a.remote_name and a.artifact):
        print(json.dumps({'status': 'BAD_ARGS', 'detail': 'dispatch needs --target/--order-file/--remote-name/--artifact'}, ensure_ascii=False)); return 2

    t = TARGETS[a.target]
    result = {'order_id': a.order_id, 'target': a.target}
    dispatch_epoch = time.time()
    started = now_cst()

    # 1) 先登记（锁内；同号无论已结未结一律挡重派 — A2/A4）
    with Registry() as reg:
        old = reg.find(a.order_id)
        if old is not None:
            result.update(status='REFUSED_DUPLICATE', existing_status=old.get('status'), existing_settled=old.get('settled'))
            print(json.dumps(result, ensure_ascii=False)); return 3
        entry = {'artifact': a.artifact, 'order_id': a.order_id, 'target': a.target,
                 'dispatched_at': fmt(started),
                 'pickup_by': fmt(started + timedelta(minutes=min(5, a.timeout_min))),
                 'expected_by': fmt(started + timedelta(minutes=a.timeout_min)),
                 'step': a.step or f'dispatch {a.order_id} to {a.target}',
                 'status': 'REGISTERED', 'settled': False}
        reg.doc.setdefault('expectations', []).append(entry)
        reg.save()
    result['registered'] = entry['dispatched_at']

    def set_status(**kw):
        with Registry() as reg:
            reg.update(a.order_id, **kw)

    # 2) 版本门（运行态 vs 安装基线 — A5；失败不落单、不 settled，留巡查可见）
    ok, gate = version_gate(t)
    result['version_gate'] = gate
    if not ok:
        set_status(status='GATE_FAILED_VERSION', version_seen=gate.get('running'), baseline=gate.get('baseline'))
        result['status'] = 'GATE_FAILED_VERSION'
        print(json.dumps(result, ensure_ascii=False)); return 4

    # 3) 本地先备齐辅助文件并逐项验传（A1），最后才落正式订单
    prompt = (
        f'处理 muse-link inbox 中的订单文件 {a.remote_name}（订单号 {a.order_id}）。'
        f'订单全文在 {ML}\\inbox\\{a.remote_name}，按单内要求执行；'
        f'完成后把回执写到 {ML}\\{a.artifact}，并用 muse-link-write.py 更新 orders.state.json 台账。'
        f'回执首行写订单号 {a.order_id}。'
    )
    pfile = os.path.join(HERE, f'.dispatch-prompt-{a.order_id}.md')
    with open(pfile, 'w', encoding='utf-8') as f:
        f.write(prompt)
    prof = f" -p {t['profile']}" if t['profile'] else ''
    ps1 = (
        f"$env:HERMES_HOME = {ps_quote(t['home'])}\n"
        f"$prompt = Get-Content -Raw -Encoding UTF8 {ps_quote(ML + chr(92) + 'inbox' + chr(92) + '.prompt-' + a.order_id + '.md')}\n"
        f"& {ps_quote(t['home'] + chr(92) + 'bin' + chr(92) + 'hermes.exe')}{prof} -z $prompt\n"
        f"'ONESHOT-RC ' + $LASTEXITCODE\n"
    )
    ps1file = os.path.join(HERE, f'.dispatch-run-{a.order_id}.ps1')
    with open(ps1file, 'w', encoding='ascii') as f:
        f.write(ps1)
    for local, remote, stage in [
        (pfile, f'bot-host:C:/Users/Example/AppData/Local/hermes/shared/dispatch-link/inbox/.prompt-{a.order_id}.md', 'PROMPT_UPLOAD'),
        (ps1file, f'bot-host:C:/Users/Example/AppData/Local/hermes/shared/dispatch-link/inbox/.run-{a.order_id}.ps1', 'RUNNER_UPLOAD'),
    ]:
        rc, out, to = run(SCP + [local, remote], timeout=60)
        if rc != 0 or to:
            set_status(status='WRITE_FAILED', stage=stage, detail=out[-300:])
            result.update(status='WRITE_FAILED', stage=stage, detail=out[-300:])
            print(json.dumps(result, ensure_ascii=False)); return 5
    rc, out, to = run(SCP + [a.order_file, f'bot-host:C:/Users/Example/AppData/Local/hermes/shared/dispatch-link/inbox/{a.remote_name}'], timeout=60)
    if rc != 0 or to:
        # 落单结果不明先探远端（阻断 1）：三分后再定状态，未知禁失败结清。
        probe = remote_inbox_probe(a.remote_name)
        land = classify_land(rc, to, probe['state'], probe.get('size') == os.path.getsize(a.order_file))
        result['land_probe'] = probe
        if land == 'failed':
            set_status(status='WRITE_FAILED', stage='ORDER_LAND', detail=out[-300:])
            result.update(status='WRITE_FAILED', stage='ORDER_LAND', detail=out[-300:])
            print(json.dumps(result, ensure_ascii=False)); return 5
        if land == 'unknown':
            set_status(status='LAND_UNKNOWN', stage='ORDER_LAND', detail=out[-300:])
            result.update(status='LAND_UNKNOWN', stage='ORDER_LAND', detail=out[-300:])
            print(json.dumps(result, ensure_ascii=False)); return 7
        result['land_note'] = 'scp_unconfirmed_but_probe_verified'
    result['landed'] = True

    # 4) 立即拉起 oneshot（超时捕获转证据分类 — A4/R-04）
    rc, out, timed_out = run(SSH + ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                                    f'{ML}\\inbox\\.run-{a.order_id}.ps1'], timeout=a.timeout_min * 60)
    rc_lines = [l for l in out.splitlines() if 'ONESHOT-RC' in l]
    oneshot_rc = None
    if rc_lines:
        m = re.search(r'ONESHOT-RC\s+(-?\d+)', rc_lines[-1])
        if m:
            oneshot_rc = int(m.group(1))
    result['oneshot_rc'] = oneshot_rc
    result['launch_timed_out'] = timed_out

    # 5) 按单证据核验（A3＋阻断 4 探针三分）：任一探针失败先于证据结论，禁止误判查无
    sess = oneshot_sessions(t, dispatch_epoch - 5)
    reply = reply_evidence(a.artifact, a.order_id, dispatch_epoch)
    ledger = ledger_evidence(a.order_id)
    sessions = sess.get('sessions') if sess.get('probe_ok') else None
    probe_error = not (sess.get('probe_ok') and reply.get('probe_ok') and ledger.get('probe_ok'))
    result['pickup_sessions'] = sessions
    result['probe_error'] = probe_error
    result['reply_evidence'] = {k: reply.get(k) for k in ('present', 'size', 'ok', 'probe_ok')}
    result['ledger_evidence'] = ledger

    status = classify_completion(oneshot_rc, probe_error, bool(reply.get('ok')), sessions,
                                 bool(ledger.get('ok')), timed_out)
    set_status(status=status, pickup_sessions=sessions, oneshot_rc=oneshot_rc)
    result['status'] = status
    print(json.dumps(result, ensure_ascii=False))
    return 0 if status == 'PC_COMPLETED' else 6

if __name__ == '__main__':
    sys.exit(main())
