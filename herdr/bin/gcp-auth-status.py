#!/usr/bin/env python3
"""gcloud の認証がいつ切れるかを出す（Herdr の GUI 下部のバー mod workspace-status-env と、ターミナルから）。

Google Workspace の「Google Cloud のセッションの長さ」（再認証の頻度）が設定された組織のアカウントは、
`gcloud auth login` から決まった時間（既定の見込みは 24 時間）が過ぎるとリフレッシュトークンが使えなくなり、
`reauth is required` で止まる。この時間はログインした時刻から数えるので、途中でトークンを
リフレッシュしても延びない。そこで「いつ切れるか」を出し、切れる前に知らせて、都合のよいときに
ログインし直せるようにする。

  gcp-auth-status            今の状態を表示する（実際にトークンを取る確認は10分に1回まで）
  gcp-auth-status --check    今すぐトークンを取って確かめる
  gcp-auth-status --json     mod 用の JSON
  gcp-auth-status --json --notify
                             知らせる時が来ていれば notify に文を入れる（ログインごと・段階ごとに1回だけ）

見るもの（gcloud を呼ぶのはトークンの確認だけ。ほかはファイルを読む）:
  - 使っているアカウント: <gcloud の設定>/active_config と configurations/config_<名前> の [core] account
  - ログインした時刻: <gcloud の設定>/logs/ の `gcloud auth login` の記録（"You are now logged in as [...]"）。
    credentials.db が書き換わったときだけ、前に見た所より新しい記録を読む
  - 有効か: `gcloud auth print-access-token`（gcloud 用）と
    `gcloud auth application-default print-access-token`（ADC。Terraform やクライアントライブラリが使う）

設定（任意）: ~/.config/herdr-env/gcp.json
  {
    "session_hours": 24,          切れるまでの時間の見込み。0 で見込みを出さない（確認の結果だけ出す）
    "warn_minutes": 60,           残りがこれ以下になったら黄色にして知らせる
    "login_command": "gcloud auth login --update-adc",
                                  バーの「ログイン」で新しいタブに打つコマンド（ログインシェルで実行するのでエイリアスも使える）
    "gcloud": "/path/to/gcloud",  PATH から見つからないとき
    "enabled": true               false でバーに出さない
  }

終了コード: 0 有効 / 1 切れている・切れる見込みを過ぎた / 2 ログインしていない・gcloud が無い
"""

import configparser
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HOME = os.path.expanduser("~")
GCLOUD_DIR = os.environ.get("CLOUDSDK_CONFIG") or os.path.join(HOME, ".config", "gcloud")
CONFIG = os.path.join(HOME, ".config", "herdr-env", "gcp.json")
STATE = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"), "herdr-env", "gcp-auth.json"
)
DEFAULTS = {"enabled": True, "session_hours": 24, "warn_minutes": 60, "login_command": "gcloud auth login --update-adc", "gcloud": ""}
CHECK_EVERY = 600  # 実際にトークンを取る確認の間隔（秒）
SCAN_DAYS = 3  # 初めて読むときに遡る日数。それより前のログインはどのみち切れている見込み
LOGGED_IN = re.compile(r"You are now logged in as \[([^\]]+)\]")
REAUTH = re.compile(r"reauth|invalid_rapt|invalid_grant", re.I)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def load_config():
    cfg = dict(DEFAULTS)
    user = read_json(CONFIG)
    if isinstance(user, dict):
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    return cfg


def find_gcloud(cfg):
    if cfg.get("gcloud") and os.access(os.path.expanduser(cfg["gcloud"]), os.X_OK):
        return os.path.expanduser(cfg["gcloud"])
    found = shutil.which("gcloud")
    if found:
        return found
    # GUI から呼ばれると PATH にシェルの設定が入っていないので、よくある置き場所を見る
    cands = [
        "/opt/homebrew/bin/gcloud",
        "/usr/local/bin/gcloud",
        "/opt/homebrew/share/google-cloud-sdk/bin/gcloud",
        "/usr/local/share/google-cloud-sdk/bin/gcloud",
        os.path.join(HOME, "google-cloud-sdk", "bin", "gcloud"),
    ] + sorted(glob.glob(os.path.join(HOME, "*", "google-cloud-sdk", "bin", "gcloud")))
    for c in cands:
        if os.access(c, os.X_OK):
            return c
    return None


def active_account():
    name = "default"
    try:
        with open(os.path.join(GCLOUD_DIR, "active_config"), encoding="utf-8") as f:
            name = f.read().strip() or "default"
    except OSError:
        pass
    cp = configparser.ConfigParser()
    try:
        cp.read(os.path.join(GCLOUD_DIR, "configurations", "config_" + name), encoding="utf-8")
        return cp.get("core", "account", fallback="") or ""
    except configparser.Error:
        return ""


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0


def log_epoch(rel):
    """logs/2026.12.21/23.48.02.541370.log -> その時刻（ローカル時刻）の epoch。"""
    m = re.match(r"(\d{4})\.(\d\d)\.(\d\d)/(\d\d)\.(\d\d)\.(\d\d)", rel)
    if not m:
        return 0
    return time.mktime(datetime.datetime(*map(int, m.groups())).timetuple())


def scan_logins(after):
    """after（logs からの相対パス）より新しい `gcloud auth login` の記録から {account: epoch} と最後に見た所を返す。"""
    logs = os.path.join(GCLOUD_DIR, "logs")
    try:
        days = sorted(d for d in os.listdir(logs) if re.match(r"\d{4}\.\d\d\.\d\d$", d))
    except OSError:
        return {}, after
    if not after:
        days = days[-SCAN_DAYS:]
    found, last = {}, after
    for d in days:
        if after and d < after.split("/")[0]:
            continue
        try:
            files = sorted(os.listdir(os.path.join(logs, d)))
        except OSError:
            continue
        for fn in files:
            rel = d + "/" + fn
            if after and rel <= after:
                continue
            last = rel
            path = os.path.join(logs, rel)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    head = f.read(4096)
                    if "Running [gcloud.auth.login]" not in head:
                        continue
                    text = head + f.read()
            except OSError:
                continue
            m = LOGGED_IN.search(text)
            if m:
                found[m.group(1)] = log_epoch(rel)
    return found, last


def try_token(gcloud, args):
    """gcloud でトークンを取ってみる。ok / reauth / error と、エラーの1行目。"""
    try:
        r = subprocess.run([gcloud] + args, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "error", "タイムアウト"
    except OSError as e:
        return "error", str(e)
    if r.returncode == 0 and r.stdout.strip():
        return "ok", ""
    err = (r.stderr or "").strip()
    line = next((l.strip() for l in err.splitlines() if l.strip().startswith("ERROR")), err.splitlines()[0] if err else "")
    return ("reauth" if REAUTH.search(err) else "error"), line[:200]


def adc_kind():
    """ADC のファイルの種類（authorized_user / service_account / ...）。無ければ空。"""
    path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or os.path.join(GCLOUD_DIR, "application_default_credentials.json")
    d = read_json(path)
    return d.get("type", "") if isinstance(d, dict) else ""


def collect(force_check=False, want_notify=False):
    cfg = load_config()
    now = time.time()
    st = read_json(STATE) or {}
    gcloud = find_gcloud(cfg)
    out = {
        "installed": bool(gcloud) or os.path.isdir(GCLOUD_DIR),
        "account": "",
        "login_at": None,
        "expires_at": None,
        "session_hours": cfg["session_hours"],
        "warn_minutes": cfg["warn_minutes"],
        "login_command": cfg["login_command"],
        "shell": os.environ.get("SHELL") or "/bin/zsh",
        "gcloud": None,
        "adc": None,
        "checked_at": None,
        "state": "none",
        "text": "",
        "detail": "",
        "notify": None,
    }
    if not out["installed"] or not cfg["enabled"]:
        out["state"] = "absent"
        return out
    acct = active_account()
    out["account"] = acct
    if not acct:
        out["text"] = "未ログイン"
        out["detail"] = "gcloud にログインしていません"
        return out

    # ログインした時刻: credentials.db が書き換わったときだけログを読み足す
    cdb = mtime(os.path.join(GCLOUD_DIR, "credentials.db"))
    logins = st.get("logins") or {}
    relogged = False
    if cdb != st.get("creds_mtime") or "scanned" not in st:
        found, last = scan_logins(st.get("scanned"))
        for a, t in found.items():
            if t > logins.get(a, 0):
                logins[a] = t
                relogged = True
        st.update({"logins": logins, "scanned": last, "creds_mtime": cdb})
    login_at = logins.get(acct)
    out["login_at"] = login_at

    # 実際にトークンを取る確認（10分に1回。ログインし直した直後と --check は今すぐ）
    checks = st.get("checks") or {}
    ck = checks.get(acct) or {}
    if gcloud and (force_check or relogged or now - ck.get("at", 0) >= CHECK_EVERY or (login_at and ck.get("at", 0) < login_at)):
        g = try_token(gcloud, ["auth", "print-access-token", "--account=" + acct, "--quiet"])
        a = try_token(gcloud, ["auth", "application-default", "print-access-token", "--quiet"]) if adc_kind() == "authorized_user" else None
        ck = {"at": now, "gcloud": g[0], "gcloud_err": g[1], "adc": a[0] if a else None, "adc_err": a[1] if a else ""}
        if g[0] == "ok":
            ck["ok_at"] = now
        else:
            ck["ok_at"] = (checks.get(acct) or {}).get("ok_at")
        checks[acct] = ck
        st["checks"] = checks
    out["gcloud"] = ck.get("gcloud")
    out["adc"] = ck.get("adc")
    out["checked_at"] = ck.get("at")
    errs = [x for x in (ck.get("gcloud_err"), ck.get("adc_err")) if x]

    hours = float(cfg["session_hours"] or 0)
    expires = login_at + hours * 3600 if (login_at and hours > 0) else None
    # 見込みを1時間以上過ぎても実際に取れているなら、このアカウントはその長さで切れない（見込みを使わない）
    if expires and (ck.get("ok_at") or 0) > expires + 3900 and ck.get("gcloud") == "ok":
        expires = None
    out["expires_at"] = expires
    left = expires - now if expires else None

    if ck.get("gcloud") == "reauth" or ck.get("adc") == "reauth":
        state, text = "expired", "切れています"
    elif left is not None and left <= 0:
        state, text = "expired", "切れています"
    elif ck.get("gcloud") == "error" and left is None:
        # ネットワークが無いときなど。見込みがあればそちらで出す
        state, text = "unknown", "確認できません"
    elif left is not None and left <= cfg["warn_minutes"] * 60:
        state, text = "warn", "あと " + dur(left)
    elif left is not None:
        state, text = "ok", "あと " + dur(left)
    else:
        state, text = ("ok", "有効") if ck.get("gcloud") == "ok" else ("unknown", "未確認")
    out["state"], out["text"] = state, text
    out["detail"] = errs[0] if errs else ""

    # 知らせる（ログインごとに、黄・赤それぞれ1回だけ）
    if want_notify and state in ("warn", "expired"):
        key = f"{acct}|{login_at or 0}|{state}"
        if key not in (st.get("notified") or []):
            st["notified"] = ((st.get("notified") or []) + [key])[-20:]
            if state == "warn":
                out["notify"] = {"level": "warning", "title": f"GCP の認証があと {dur(left)} で切れます", "body": f"{acct}。都合のよいときにログインし直してください"}
            else:
                out["notify"] = {"level": "error", "title": "GCP の認証が切れました", "body": f"{acct}。ログインし直してください"}
    write_json(STATE, st)
    return out


def dur(sec):
    m = max(0, int(sec // 60))
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h < 10 else f"{h}h"


def fmt_time(epoch):
    if not epoch:
        return "—"
    return datetime.datetime.fromtimestamp(epoch).strftime("%m/%d %H:%M")


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return 0
    s = collect(force_check="--check" in args, want_notify="--notify" in args)
    if "--json" in args:
        print(json.dumps(s, ensure_ascii=False))
    else:
        if s["state"] == "absent":
            print("gcloud が見つかりません")
            return 2
        mark = {"ok": "✓", "warn": "!", "expired": "✗"}.get(s["state"], "?")
        print(f"{mark} GCP  {s['account'] or '（未ログイン）'}  {s['text']}")
        if s["account"]:
            ago = f"（{dur(time.time() - s['login_at'])}前）" if s["login_at"] else "（記録が見つかりません）"
            print(f"  ログイン      {fmt_time(s['login_at'])}{ago}")
            if s["expires_at"]:
                print(f"  切れる見込み  {fmt_time(s['expires_at'])}（セッション {s['session_hours']}h）")
            res = {"ok": "✓ 取得できる", "reauth": "✗ 再認証が必要", "error": "? 確認できない", None: "—"}
            print(f"  gcloud        {res.get(s['gcloud'], s['gcloud'])}")
            print(f"  ADC           {res.get(s['adc'], s['adc'])}")
            print(f"  確認した時刻  {fmt_time(s['checked_at'])}")
            if s["detail"]:
                print(f"  {s['detail']}")
            if s["state"] in ("warn", "expired"):
                print(f"  ログインし直す: {s['login_command']}")
    return {"ok": 0, "warn": 0, "unknown": 0}.get(s["state"], 1 if s["state"] == "expired" else 2)


if __name__ == "__main__":
    sys.exit(main())
