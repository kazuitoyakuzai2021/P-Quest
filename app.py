import streamlit as st
import pandas as pd
import os
import csv
import json
import requests
import random
import re
import datetime
import base64
import shutil
import time
import io
import numpy as np
import urllib.parse
import hashlib
import hmac
import html
from collections import Counter
##streamlit run app.py
# --- 1. 設定・パス関連 ---
LOGIN_FILE = "assets/spread_data/login_data.csv"
USERS_BASE_DIR = "assets/users"
SYSTEM_REQUEST_FILE = "assets/spread_data/system_requests.csv"
ASSETS_DIR = "assets"
IN_DATA_DIR = "assets/spread_data"
OUT_DATA_DIR = "assets/drive_data"
SPREAD_DIR = os.path.join(ASSETS_DIR, "spread_data")
USERS_DIR = os.path.join(ASSETS_DIR, "users")
TASK_CSV = os.path.join(SPREAD_DIR, "task_list.csv")
LOGIN_CSV = os.path.join(SPREAD_DIR, "login_data.csv")
# フォルダが存在しない場合は作成
os.makedirs(USERS_BASE_DIR, exist_ok=True)
if not os.path.exists(LOGIN_FILE):
    with open(LOGIN_FILE, mode="w", encoding="utf_8_sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "name", "password", "role", "level", "exp", "points"])



@st.cache_data(ttl=30, show_spinner=False)
def _read_master_csv_cached(path, modified_ns, file_size, encoding):
    """文字コードを自動判定し、共通マスターCSVを短時間キャッシュする。"""
    # 既存データにはWindows由来のCP932（Shift-JIS互換）もあるため、
    # UTF-8で読めない場合はCP932で再読み込みする。
    try:
        return pd.read_csv(path, encoding=encoding)
    except UnicodeDecodeError:
        if encoding.lower().replace("-", "").replace("_", "") in ("cp932", "shiftjis"):
            raise
        return pd.read_csv(path, encoding="cp932")


def read_master_csv(path, encoding="utf_8_sig"):
    """マスターCSVをUTF-8 BOM付き／CP932の両方に対応して読み込む。"""
    try:
        stat = os.stat(path)
        return _read_master_csv_cached(
            path, stat.st_mtime_ns, stat.st_size, encoding
        ).copy()
    except FileNotFoundError:
        return pd.DataFrame()


# ==========================================
# GitHub同期（Private Repository・安全確認付き）
# ==========================================

GITHUB_API = "https://api.github.com"
GITHUB_SYNC_TIMEOUT = 20
GITHUB_SYNC_STATE = ".pquest_github_sync_state.json"


def get_github_config():
    """Secretsを安全に読む。未設定・読み込み失敗時は同期無効。"""
    try:
        token = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
        repo = str(st.secrets.get("GITHUB_REPO", "")).strip()
        branch = str(st.secrets.get("GITHUB_BRANCH", "main")).strip() or "main"
        approved = str(st.secrets.get("GITHUB_DATA_APPROVED", "false")).strip().lower() == "true"
    except Exception:
        return None
    if not token or not repo or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    if not owner.strip() or not name.strip() or " " in repo:
        return None
    return {
        "token": token,
        "repo": repo,
        "branch": branch,
        "approved": approved,
    }


def github_headers(config):
    return {
        "Authorization": f"Bearer {config['token']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


@st.cache_data(ttl=60, show_spinner=False)
def _github_repo_metadata(repo, token):
    """リポジトリの公開/非公開状態と既定ブランチを確認する。"""
    response = requests.get(
        f"{GITHUB_API}/repos/{repo}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=GITHUB_SYNC_TIMEOUT,
    )
    if response.status_code != 200:
        return {"ok": False, "status": response.status_code, "message": response.text[:300]}
    data = response.json()
    return {
        "ok": True,
        "private": bool(data.get("private", False)),
        "default_branch": data.get("default_branch", "main"),
        "full_name": data.get("full_name", repo),
        "permissions": data.get("permissions", {}),
    }


def github_sync_preflight(force=False):
    """同期前の必須検査。Privateでないリポジトリには一切データを送受信しない。"""
    config = get_github_config()
    if not config:
        return False, "GitHub接続情報が不足しています。GITHUB_TOKEN と GITHUB_REPO を確認してください。", None
    if not config.get("approved"):
        return False, "院内の情報管理担当者による利用承認が未設定です。公開設定を確認し、承認後に GITHUB_DATA_APPROVED=true としてください。", None

    try:
        meta = _github_repo_metadata(config["repo"], config["token"])
    except requests.RequestException as exc:
        return False, f"GitHubへの接続に失敗しました: {exc}", None

    if not meta.get("ok"):
        return False, f"GitHubリポジトリを確認できません（HTTP {meta.get('status')}）。トークン権限とowner/repoを確認してください。", None

    if not meta.get("private"):
        return False, "このリポジトリはPublicです。個人の学習履歴等を同期しないよう、同期を停止しました。Privateに変更してから再確認してください。", meta

    config["branch"] = meta.get("default_branch") or config["branch"]
    permissions = meta.get("permissions") or {}
    if permissions and not permissions.get("push", False):
        return False, "このトークンにはリポジトリへの書き込み権限がありません。Contents: Read and write を確認してください。", meta

    return True, "Private Repositoryを確認しました。", {**meta, "config": config}


def _github_allowed_path(path):
    """同期対象を限定。認証CSV・秘密情報・設定ファイルはGitHubへ送らない。"""
    normalized = str(path).replace("\\", "/").lstrip("./")
    lower = normalized.lower()

    if not (lower.startswith("assets/users/") or lower.startswith("assets/spread_data/")):
        return False
    if lower.endswith("login_data.csv") or "password" in lower or "secret" in lower or "token" in lower:
        return False
    if lower.startswith("assets/users/"):
        # ユーザーディレクトリ配下のデータファイルのみ許可
        return lower.endswith(".csv")
    # 共通マスターCSVのみ。患者情報・バイナリ資料等は対象外。
    return lower.startswith("assets/spread_data/") and lower.endswith(".csv")


def _load_github_sync_state():
    try:
        if os.path.exists(GITHUB_SYNC_STATE):
            with open(GITHUB_SYNC_STATE, "r", encoding="utf-8") as state_file:
                data = json.load(state_file)
                return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"同期状態ファイルを読み込めません: {exc}")
    return {}


def _save_github_sync_state(state):
    """同期済みSHAをローカルに原子的に保存する。"""
    temp_path = GITHUB_SYNC_STATE + ".tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, ensure_ascii=False, indent=2)
        os.replace(temp_path, GITHUB_SYNC_STATE)
        return True
    except Exception as exc:
        print(f"同期状態ファイルを保存できません: {exc}")
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except Exception:
            pass
        return False


def github_sync_engine(local_path, mode="upload"):
    """GitHub Contents APIで1ファイルを同期。競合時は上書きせず失敗を返す。"""
    if not _github_allowed_path(local_path):
        print(f"GitHub同期対象外のためスキップ: {local_path}")
        return False

    ok, message, result = github_sync_preflight()
    if not ok:
        print(f"GitHub同期停止: {message}")
        return False

    config = result["config"]
    relative_path = str(local_path).replace("\\", "/").lstrip("./")
    encoded_path = urllib.parse.quote(relative_path, safe="/")
    url = f"{GITHUB_API}/repos/{config['repo']}/contents/{encoded_path}"
    headers = github_headers(config)

    try:
        state = _load_github_sync_state()
        last_known_sha = state.get(relative_path)

        if mode == "upload":
            if not os.path.isfile(local_path):
                return False

            with open(local_path, "rb") as file_obj:
                local_bytes = file_obj.read()

            if len(local_bytes) > 900_000:
                print(f"同期対象ファイルが大きすぎます（900KB超）: {relative_path}")
                return False

            current = requests.get(
                url, headers=headers, params={"ref": config["branch"]},
                timeout=GITHUB_SYNC_TIMEOUT
            )

            sha = None
            if current.status_code == 200:
                remote_data = current.json()
                sha = remote_data.get("sha")
                remote_text = remote_data.get("content", "")
                remote_bytes = base64.b64decode(remote_text) if remote_text.strip() else b""

                # 初回接続時は内容が同じ場合だけ同期済み基準を確立する。
                if last_known_sha is None:
                    if remote_bytes == local_bytes:
                        state[relative_path] = sha
                        _save_github_sync_state(state)
                        return True
                    print(f"初回同期の内容不一致。自動上書きを停止: {relative_path}")
                    return False

                # 前回同期時からリモートが変わっていれば、古いローカルで上書きしない。
                if sha != last_known_sha:
                    print(f"同期競合を検出。リモートを上書きせず保留: {relative_path}")
                    return False

            elif current.status_code == 404:
                if last_known_sha is not None:
                    print(f"GitHub側でファイルが削除されています。自動再作成を停止: {relative_path}")
                    return False
            else:
                print(f"GitHub SHA取得失敗 ({current.status_code}): {current.text[:300]}")
                return False

            payload = {
                "message": f"P-Quest sync: {relative_path}",
                "content": base64.b64encode(local_bytes).decode("ascii"),
                "branch": config["branch"],
            }
            if sha:
                payload["sha"] = sha

            response = requests.put(
                url, headers=headers, json=payload, timeout=GITHUB_SYNC_TIMEOUT
            )
            if response.status_code in (200, 201):
                returned_sha = response.json().get("content", {}).get("sha")
                if returned_sha:
                    state[relative_path] = returned_sha
                    _save_github_sync_state(state)
                print(f"GitHub同期成功: {relative_path}")
                return True
            if response.status_code == 409:
                print(f"GitHub同期競合。リモートを上書きせず保留: {relative_path}")
            else:
                print(f"GitHub同期失敗 ({response.status_code}): {response.text[:300]}")
            return False

        if mode == "download":
            response = requests.get(
                url, headers=headers, params={"ref": config["branch"]},
                timeout=GITHUB_SYNC_TIMEOUT
            )
            if response.status_code == 404:
                return False
            if response.status_code != 200:
                print(f"GitHubダウンロード失敗 ({response.status_code}): {response.text[:300]}")
                return False

            remote_data = response.json()
            content_text = remote_data.get("content", "")
            if not content_text.strip():
                return False
            raw_content = base64.b64decode(content_text)

            # 既存ローカルファイルがある場合は上書きしない。
            if os.path.exists(local_path):
                with open(local_path, "rb") as file_obj:
                    local_bytes = file_obj.read()
                if local_bytes == raw_content:
                    state[relative_path] = remote_data.get("sha")
                    _save_github_sync_state(state)
                    return True
                print(f"ローカルとGitHubの内容が異なるため、ダウンロード上書きを停止: {relative_path}")
                return False

            os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
            with open(local_path, "wb") as file_obj:
                file_obj.write(raw_content)
            state[relative_path] = remote_data.get("sha")
            _save_github_sync_state(state)
            return True

        return False

    except requests.RequestException as exc:
        print(f"GitHub通信エラー: {exc}")
        return False
    except Exception as exc:
        print(f"GitHub同期例外: {exc}")
        return False


def sync_all_assets_recursive(u_id, mode="download"):
    """
    初回復元用。ローカルに存在するファイルは上書きしない。
    login_data.csvは平文パスワードを含むため同期対象外。
    """
    if not u_id or u_id == "guest":
        return

    ok, message, result = github_sync_preflight()
    if not ok:
        print(f"GitHub初回同期をスキップ: {message}")
        return

    config = result["config"]
    headers = github_headers(config)
    # 共通マスターはホストPCで共有されるため、ログインごとに取得しない。
    target_dirs = [f"assets/users/{u_id}"]

    def list_remote_files(path):
        response = requests.get(
            f"{GITHUB_API}/repos/{config['repo']}/contents/{urllib.parse.quote(path, safe='/')}",
            headers=headers, params={"ref": config["branch"]},
            timeout=GITHUB_SYNC_TIMEOUT
        )
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            print(f"GitHub一覧取得失敗 ({response.status_code}): {path}")
            return []
        found = []
        for item in response.json():
            if item.get("type") == "file":
                found.append(item.get("path"))
            elif item.get("type") == "dir":
                found.extend(list_remote_files(item.get("path", "")))
        return found

    try:
        remote_files = []
        for folder in target_dirs:
            remote_files.extend(list_remote_files(folder))

        # 既存ローカルファイルを保護し、存在しないファイルだけを初回復元する。
        missing_files = [
            f for f in remote_files
            if f and _github_allowed_path(f) and not os.path.exists(f)
        ]
        total = len(missing_files)
        if not total:
            print("GitHub初回復元: 取得が必要なファイルはありません。")
            return

        placeholder = st.empty()
        with placeholder.container():
            progress, label = render_sync_ui("📥 GitHubから不足ファイルを復元中")
            for index, remote_path in enumerate(missing_files, start=1):
                github_sync_engine(remote_path, mode="download")
                percent = int(index / total * 100)
                progress.progress(percent)
                label.markdown(f"**{index} / {total}** ({percent}%)")
        placeholder.empty()

    except requests.RequestException as exc:
        print(f"GitHub初回復元の通信エラー: {exc}")


LOCAL_SYNC_FINGERPRINTS = ".pquest_local_sync_fingerprints.json"


def _load_local_sync_fingerprints():
    try:
        with open(LOCAL_SYNC_FINGERPRINTS, "r", encoding="utf-8") as fp:
            data = json.load(fp)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_local_sync_fingerprints(data):
    temp = LOCAL_SYNC_FINGERPRINTS + ".tmp"
    try:
        with open(temp, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
        os.replace(temp, LOCAL_SYNC_FINGERPRINTS)
    except OSError as exc:
        print(f"同期フィンガープリントを保存できません: {exc}")
        try:
            if os.path.exists(temp):
                os.remove(temp)
        except OSError:
            pass


def _file_fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(131072), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sync_user_assets(u_id, mode="upload", scope="user"):
    """変更された職員別CSVだけをGitHubへバックアップする。"""
    if not u_id or u_id == "guest" or mode != "upload":
        return False
    ok, message, _ = github_sync_preflight()
    if not ok:
        print(f"GitHubユーザー同期をスキップ: {message}")
        return False
    if scope == "drive":
        print("資料ライブラリは自動同期対象外です。院内承認と別途設計が必要です。")
        return False

    folder = f"assets/users/{u_id}"
    files_to_save = []
    if os.path.exists(folder):
        for root, _, files in os.walk(folder):
            for filename in files:
                full_path = os.path.join(root, filename)
                if _github_allowed_path(full_path):
                    files_to_save.append(full_path)
    if not files_to_save:
        return True

    fingerprints = _load_local_sync_fingerprints()
    changed_files, current_hashes = [], {}
    for file_path in files_to_save:
        try:
            digest = _file_fingerprint(file_path)
            current_hashes[file_path] = digest
            if fingerprints.get(file_path) != digest:
                changed_files.append(file_path)
        except OSError as exc:
            print(f"同期対象ファイルを確認できません: {file_path}: {exc}")

    # 変更がなければGitHub API通信を行わない。
    if not changed_files:
        return True

    all_success = True
    placeholder = st.empty()
    with placeholder.container():
        progress, label = render_sync_ui("💾 変更された学習データだけをGitHubへ同期中")
        total = len(changed_files)
        for index, file_path in enumerate(changed_files, start=1):
            if github_sync_engine(file_path, mode="upload"):
                fingerprints[file_path] = current_hashes[file_path]
                _save_local_sync_fingerprints(fingerprints)
            else:
                all_success = False
            percent = int(index / total * 100)
            progress.progress(percent)
            label.markdown(f"**{index} / {total}** ({percent}%)")
    placeholder.empty()
    return all_success


# 共通UIヘルパー（中央プログレス表示）
def render_sync_ui(title_text):
    st.markdown("""
        <style>
        .sync-overlay {
            position: fixed; top: 0; left: 0; width: 100%; height: 100%;
            background: rgba(0,0,0,0.6); z-index: 9998;
        }
        .sync-modal {
            position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
            background: white; padding: 25px; border-radius: 15px;
            z-index: 9999; text-align: center; width: 320px;
            box-shadow: 0 10px 30px rgba(0,0,0,0.3);
        }
        .sync-modal .stProgress > div > div { background-color: #1E88E5; }
        </style>
        <div class="sync-overlay"></div>
        <div class="sync-modal">
            <h3 style='color: #333; margin-bottom: 20px;'>{title}</h3>
        </div>
    """.replace("{title}", title_text), unsafe_allow_html=True)
    p_bar = st.progress(0)
    p_text = st.empty()
    return p_bar, p_text
# ==========================================
#　ログイン画面
# ==========================================
st.set_page_config(page_title="P-Quest 浜松医療センター薬剤科", page_icon="💊", layout="wide")
def get_image_base64(path):
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        return base64.b64encode(data).decode()
    return None
REMEMBER_COOKIE_NAME = "pquest_remember_v1"
REMEMBER_DAYS = 7
SESSION_IDLE_SECONDS = 30 * 60
MENTOR_REAUTH_SECONDS = 15 * 60

def _get_cookie_controller():
    if "_pquest_cookie_controller" not in st.session_state:
        try:
            import extra_streamlit_components as stx
            st.session_state["_pquest_cookie_controller"] = stx.CookieManager(key="pquest_auth_cookie_manager")
        except Exception as exc:
            st.session_state["_pquest_cookie_error"] = str(exc)
            return None
    return st.session_state["_pquest_cookie_controller"]

def _remember_secret():
    try:
        value = str(st.secrets.get("PQUEST_AUTH_SECRET", "")).strip()
    except Exception:
        value = ""
    return value if len(value) >= 32 else None

def _make_remember_token(user):
    secret = _remember_secret()
    if not secret:
        return None
    payload = {"uid": str(user.get("id", "")), "exp": int(time.time()) + REMEMBER_DAYS * 86400,
               "nonce": hashlib.sha256(os.urandom(32)).hexdigest()}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + signature

def _read_remember_token(token):
    secret = _remember_secret()
    if not secret or not token or "." not in str(token):
        return None
    try:
        body, signature = str(token).rsplit(".", 1)
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        uid = str(payload.get("uid", ""))
        if not uid or uid == "admin":
            return None
        with open(LOGIN_FILE, encoding="utf_8_sig", newline="") as fp:
            for row in csv.DictReader(fp):
                if str(row.get("id", "")) == uid:
                    return row
    except Exception:
        return None
    return None

def _set_remember_cookie(user):
    controller = _get_cookie_controller()
    token = _make_remember_token(user)
    if controller is None or token is None:
        return False
    try:
        controller.set(REMEMBER_COOKIE_NAME, token,
                       expires_at=datetime.datetime.now() + datetime.timedelta(days=REMEMBER_DAYS))
        return True
    except Exception as exc:
        st.warning(f"端末記憶を設定できませんでした。通常ログインとして続行します。({exc})")
        return False

def _delete_remember_cookie():
    controller = _get_cookie_controller()
    if controller is not None:
        try:
            controller.delete(REMEMBER_COOKIE_NAME)
        except Exception:
            pass

def _finish_login(user, remember=False):
    st.session_state["logged_in"] = True
    st.session_state["user"] = user
    st.session_state["is_staff_confirmed"] = True
    st.session_state["is_guest"] = False
    st.session_state["page"] = "main"
    st.session_state["last_activity_at"] = time.time()
    st.session_state["mentor_reauth_at"] = 0
    st.session_state["identity_confirmation_required"] = False
    if remember and not _set_remember_cookie(user):
        st.session_state["remember_cookie_warning"] = True

def logout_user():
    _delete_remember_cookie()
    st.session_state.clear()
    st.rerun()

def show_identity_confirmation_page():
    user = st.session_state.get("user", {})
    st.markdown("## おかえりなさい")
    st.markdown(f"### {html.escape(str(user.get('name', '職員')))} さん")
    st.caption("この端末に保存されたログイン情報を確認しました。本人確認後、有効期限を7日後に延長します。")
    c1, c2 = st.columns(2)
    with c1:
        if st.button("はい、本人です", type="primary", width="stretch", key="confirm_saved_identity"):
            # 本人確認が完了したタイミングでCookieの有効期限を7日後に更新する（スライディング期限）。
            # 期限切れのCookieは自動ログインに使えないため、通常ログインが必要。
            if not _set_remember_cookie(user):
                st.session_state["remember_cookie_warning"] = True
            st.session_state["identity_confirmation_required"] = False
            st.session_state["last_activity_at"] = time.time()
            st.session_state["page"] = "main"
            st.rerun()
    with c2:
        if st.button("別の職員としてログイン", width="stretch", key="switch_saved_identity"):
            logout_user()

def show_mentor_reauth_page():
    user = st.session_state.get("user", {})
    st.markdown("## 🔐 教育者画面の再認証")
    st.info("新人の個人別進捗や権限設定を保護するため、パスワードを再確認します。")
    with st.form("mentor_reauthentication_form"):
        staff_id = st.text_input("職員番号", value=str(user.get("id", "")), disabled=True)
        password = st.text_input("パスワード", type="password")
        submitted = st.form_submit_button("認証して続行", type="primary", width="stretch")
    if submitted:
        verified = check_login(staff_id, password)
        role = str((verified or {}).get("role", ""))
        if verified and any(x in role for x in ["管理者", "教育係", "メンター"]):
            st.session_state["mentor_reauth_at"] = time.time()
            st.session_state["last_activity_at"] = time.time()
            st.session_state["page"] = st.session_state.get("pending_mentor_page", "mentor_dashboard")
            st.rerun()
        st.error("認証できませんでした。パスワードを確認してください。")
    if st.button("ホームへ戻る", key="mentor_reauth_back"):
        st.session_state["page"] = "main"
        st.rerun()

def show_staff_confirmation_page():
    logo_img = get_image_base64("assets/image/file.png")
    st.markdown("""
    <style>
    [data-testid="stAppViewContainer"] {background:radial-gradient(circle at 15% 10%,#e8f3ef 0,transparent 34%),linear-gradient(135deg,#f7faf9 0%,#edf3f1 55%,#f8fafc 100%);}
    [data-testid="stHeader"],footer{visibility:hidden;}
    .pq-login-card{max-width:540px;margin:4vh auto 2vh;padding:clamp(24px,5vw,42px);background:rgba(255,255,255,.97);border:1px solid #dce8e3;border-radius:24px;box-shadow:0 18px 55px rgba(15,55,44,.10);}
    .pq-login-kicker{text-align:center;font-size:10px;letter-spacing:2px;color:#668078;font-weight:800;margin:8px 0;}
    .pq-login-title{text-align:center;font-size:28px;font-weight:850;color:#173c33;margin:0;}
    .pq-login-sub{text-align:center;color:#64766f;font-size:13px;margin:6px 0 24px;}
    .pq-login-card [data-testid="stTextInput"] label{color:#29483f!important;font-weight:700!important;}
    .pq-login-card input{border-radius:11px!important;}
    .pq-login-card [data-testid="stButton"] button{border-radius:12px;min-height:46px;font-weight:700;}
    </style>""", unsafe_allow_html=True)
    st.markdown("<div class='pq-login-card'>", unsafe_allow_html=True)
    if logo_img:
        st.markdown(f"<div style='text-align:center'><img src='data:image/png;base64,{logo_img}' style='width:52px;height:52px;object-fit:contain'></div>", unsafe_allow_html=True)
    else:
        st.markdown("<div style='text-align:center;font-size:32px;color:#005243;font-weight:900'>P</div>", unsafe_allow_html=True)
    st.markdown("<div class='pq-login-kicker'>HAMAMATSU MEDICAL CENTER · PHARMACY</div><div class='pq-login-title'>P-Quest</div><div class='pq-login-sub'>薬剤科 教育・学習プラットフォーム</div>", unsafe_allow_html=True)
    u_id = st.text_input("職員番号", placeholder="職員番号を入力", key="login_id")
    u_pw = st.text_input("パスワード", type="password", placeholder="パスワードを入力", key="login_pw")
    st.markdown("<div style='color:#9a4b32;font-size:12px;margin:14px 0 6px;font-weight:700'>【利用に関する同意】</div>", unsafe_allow_html=True)
    agreed = st.checkbox("データが教育・研究等に利用される場合があることに同意します", value=True, key="login_agreed")
    remember = st.checkbox("この個人端末でログイン状態を維持する（利用のたびに7日間延長）", value=False, key="remember_this_device")
    st.caption("共有PCではチェックを入れないでください。")
    if st.button("ログイン", type="primary", width="stretch", key="pq_login_submit"):
        if not agreed:
            st.warning("ログインするには利用に関する同意が必要です。")
        else:
            user = check_login(u_id, u_pw)
            if user:
                _finish_login(user, remember=remember)
                st.rerun()
            else:
                st.error("職員番号またはパスワードが違います。")
    st.markdown("<div style='height:1px;background:#e8eeeb;margin:22px 0 16px'></div>", unsafe_allow_html=True)
    col_g,col_s=st.columns(2)
    with col_g:
        if st.button("ゲストとして利用",width="stretch",key="pq_guest_login"):
            st.session_state["is_guest"]=True
            st.rerun()
    with col_s:
        if st.button("新規登録",width="stretch",key="pq_signup_open"):
            st.session_state["view"]="signup"
            st.session_state["is_staff_confirmed"]=True
            st.rerun()
    st.markdown("</div>",unsafe_allow_html=True)

def check_login(user_id, password):
    """CSVからログイン情報を確認（最新名簿を同期してから照合）"""
    # 管理者は同期なしで即時判定（緊急用）
    if user_id == "000000" and password == "9999":
        return {"id": "admin", "name": "管理者", "role": "管理者", "level": 99, "exp": 0, "points": 0}

    # --- ログイン前に最新の名簿(spread_data)をGitHubから取得 ---
    # login_data.csvには平文パスワードが含まれる旧形式のため、GitHubから取得しない。
    # 認証名簿は現在のホストPC上のローカルファイルを使用する。

    # CSVの読み込みと照合
    if not os.path.exists(LOGIN_FILE):
        return None

    with open(LOGIN_FILE, mode="r", encoding="utf_8_sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if str(row['id']) == str(user_id) and str(row['password']) == str(password):
                return row
    return None
def register_user(user_id, user_name, user_pw, role):
    """新規ユーザー登録（登録後に名簿をGitHubへ即時反映）"""
    # 既存チェック
    df = pd.read_csv(LOGIN_FILE)
    if str(user_id) in df['id'].astype(str).values:
        return False, "この番号は既に登録されています。"

    # ローカルのCSVに追記（引数のroleを書き込む）
    new_data = [user_id, user_name, user_pw, role]
    with open(LOGIN_FILE, mode="a", encoding="utf_8_sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(new_data)

    # ユーザー専用フォルダを作成
    user_dir = os.path.join(USERS_BASE_DIR, str(user_id))
    os.makedirs(user_dir, exist_ok=True)

    # login_data.csvは旧形式で平文パスワードを含むためGitHubへアップロードしない。
    return True, f"登録が完了しました！（役職: {role}）"
def show_signup_page():
    """新規登録画面"""
    _, col, _ = st.columns([1, 1.2, 1])
    with col:
        st.markdown("<div class='login-container'><h3>新規ユーザー登録</h3></div>", unsafe_allow_html=True)

        # --- 役職ごとの合言葉設定 ---
        SECURITY_CODES = {
            "hmc7111": "一般",  # 以前のコードの合言葉
            "mentor7111": "教育係",  # 教育係用
            "new7111": "新人薬剤師"  # 新人薬剤師用
        }

        with st.form("signup_form"):
            new_id = st.text_input("職員番号 (6桁)", max_chars=6)
            new_name = st.text_input("お名前")
            new_pw = st.text_input("パスワード (4桁：自分に関連しない番号)", type="password", max_chars=4)

            # --- 合言葉入力 ---
            security_code = st.text_input("登録用合言葉（管理者から聞いてください）", type="password")

            if st.form_submit_button("登録を実行する", width="stretch"):
                # 1. フォームの入力漏れチェック
                if len(new_id) == 6 and new_name and len(new_pw) == 4:

                    # 2. 合言葉のチェックと役職の判定
                    if security_code in SECURITY_CODES:
                        # 入力された合言葉に対応する役職を取得
                        assigned_role = SECURITY_CODES[security_code]

                        # register_userに役職を渡して実行
                        success, msg = register_user(new_id, new_name, new_pw, assigned_role)

                        if success:
                            st.success(msg)
                            # 登録成功後は確認画面（ログイン）へ戻す
                            st.session_state['is_staff_confirmed'] = False
                            st.rerun()
                        else:
                            st.error(msg)
                    else:
                        st.error("登録用合言葉が正しくありません。管理者へ確認してください。")
                else:
                    st.warning("職員番号は6桁、パスワードは4桁で入力してください。")

        if st.button("ログイン画面へ戻る"):
            st.session_state['is_staff_confirmed'] = False
            st.rerun()
def checklist_exp_ledger_path(u_id):
    return os.path.join(USERS_DIR, str(u_id), "my_checklist_exp.csv")


def update_checklist_exp(u_id, category, new_scores, previous_scores):
    """
    チェックリストの習得度が過去最高を更新した分だけEXPを付与する。
    1段階の上昇につき10 EXP。既存データは初回移行時に基準値として扱い、
    過去の達成分を遡って付与しない。
    """
    if not u_id or str(u_id) == "guest":
        return 0

    ledger_path = checklist_exp_ledger_path(u_id)
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    columns = ["カテゴリ", "項目", "最高習得度", "獲得EXP", "更新日時"]

    if os.path.exists(ledger_path):
        try:
            ledger = pd.read_csv(ledger_path, encoding="utf_8_sig").fillna("")
        except Exception:
            ledger = pd.DataFrame(columns=columns)
    else:
        # 既存の全カテゴリの習得度を初期基準にし、導入前の進捗への遡及付与を防ぐ。
        # 現在開いているカテゴリ以外も先に台帳化して、別カテゴリの初回保存で
        # 過去の進捗にEXPが付いてしまうことを防止する。
        initial_rows = []
        progress_path = os.path.join(USERS_DIR, str(u_id), "my_progress.csv")
        if os.path.exists(progress_path):
            try:
                df_progress = pd.read_csv(progress_path, encoding="utf_8_sig").fillna("")
                if {"カテゴリ", "項目", "習得度"}.issubset(df_progress.columns):
                    for _, row in df_progress.iterrows():
                        try:
                            best = max(1, min(5, int(float(row["習得度"]))))
                        except (TypeError, ValueError):
                            best = 1
                        initial_rows.append([str(row["カテゴリ"]), str(row["項目"]), best, 0,
                                             datetime.datetime.now().isoformat(timespec="seconds")])
            except Exception as e:
                print(f"既存チェックリスト読み込みエラー: {e}")
        # CSVにまだ保存されていない現在画面の項目も初期基準に含める。
        known = {(r[0], r[1]) for r in initial_rows}
        for item, score in (previous_scores or {}).items():
            if (str(category), str(item)) in known:
                continue
            try:
                best = max(1, min(5, int(float(score))))
            except (TypeError, ValueError):
                best = 1
            initial_rows.append([category, str(item), best, 0, datetime.datetime.now().isoformat(timespec="seconds")])
        ledger = pd.DataFrame(initial_rows, columns=columns)

    for col in columns:
        if col not in ledger.columns:
            ledger[col] = 0 if col in ["最高習得度", "獲得EXP"] else ""

    # 旧版の台帳が既に存在する場合も、台帳にない既存進捗をゼロEXPの基準値として補完。
    progress_path = os.path.join(USERS_DIR, str(u_id), "my_progress.csv")
    if os.path.exists(progress_path):
        try:
            df_progress = pd.read_csv(progress_path, encoding="utf_8_sig").fillna("")
            if {"カテゴリ", "項目", "習得度"}.issubset(df_progress.columns):
                known_pairs = set(zip(ledger["カテゴリ"].astype(str), ledger["項目"].astype(str)))
                for _, row in df_progress.iterrows():
                    pair = (str(row["カテゴリ"]), str(row["項目"]))
                    if pair in known_pairs:
                        continue
                    try:
                        baseline = max(1, min(5, int(float(row["習得度"]))))
                    except (TypeError, ValueError):
                        baseline = 1
                    ledger.loc[len(ledger)] = [pair[0], pair[1], baseline, 0,
                                               datetime.datetime.now().isoformat(timespec="seconds")]
                    known_pairs.add(pair)
        except Exception as e:
            print(f"既存進捗のEXP台帳補完エラー: {e}")

    earned_total = 0
    now_text = datetime.datetime.now().isoformat(timespec="seconds")

    for item, raw_score in new_scores.items():
        try:
            new_score = max(1, min(5, int(float(raw_score))))
        except (TypeError, ValueError):
            continue

        mask = (ledger["カテゴリ"].astype(str) == str(category)) & (ledger["項目"].astype(str) == str(item))
        if mask.any():
            idx = ledger.index[mask][0]
            try:
                best_score = int(float(ledger.at[idx, "最高習得度"]))
            except (TypeError, ValueError):
                best_score = 1
            try:
                old_exp = int(float(ledger.at[idx, "獲得EXP"]))
            except (TypeError, ValueError):
                old_exp = 0
            increase = max(0, new_score - best_score)
            gained = increase * 10
            if increase:
                ledger.at[idx, "最高習得度"] = new_score
                ledger.at[idx, "獲得EXP"] = old_exp + gained
                ledger.at[idx, "更新日時"] = now_text
                earned_total += gained
        else:
            # 初めて保存される項目は未経験(1)を基準にする。
            gained = max(0, new_score - 1) * 10
            ledger.loc[len(ledger)] = [category, str(item), new_score, gained, now_text]
            earned_total += gained

    ledger[columns].to_csv(ledger_path, index=False, encoding="utf_8_sig")
    return earned_total


def calculate_user_stats(u_id):
    """my_all_results.csv を読み込み、難易度別に経験値、レベル、ポイントを算出する"""
    results_path = f"assets/users/{u_id}/my_all_results.csv"
    questions_path = "assets/spread_data/questions.csv"

    total_exp = 0
    total_points = 0

    # クイズ履歴がまだなくても、チェックリストEXPは必ず集計する。

    # 1. 難易度(レベル)のマスターデータを作成 {問題文: レベル}
    q_level_map = {}
    if os.path.exists(questions_path):
        try:
            with open(questions_path, mode="r", encoding="utf_8_sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    q_level_map[row["問題文"].strip()] = row["レベル"].strip()
        except Exception as e:
            print(f"質問マスタ読み込みエラー: {e}")

    # 2. 履歴を走査して計算
    if os.path.exists(results_path):
        try:
            with open(results_path, mode="r", encoding="utf_8_sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    q_text = row.get("問題文", "").strip()
                    result = row.get("判定", "").strip()
                    lvl_str = q_level_map.get(q_text, "★")  # デフォルトは星1

                    # 難易度ごとの倍率設定
                    multiplier = 1.0
                    if lvl_str == "★★":
                        multiplier = 1.5
                    elif lvl_str == "★★★":
                        multiplier = 2.0
                    elif lvl_str == "★★★★":
                        multiplier = 3.0

                    if result == "正解":
                        total_exp += int(100 * multiplier)
                        total_points += int(10 * multiplier)
                    elif result == "不正解":
                        total_exp += int(20 * multiplier)
        except Exception as e:
            print(f"Stats計算エラー: {e}")

    # チェックリストの習得度上昇で獲得した累積EXPを加算
    checklist_ledger = checklist_exp_ledger_path(u_id)
    if os.path.exists(checklist_ledger):
        try:
            df_checklist_exp = pd.read_csv(checklist_ledger, encoding="utf_8_sig")
            if "獲得EXP" in df_checklist_exp.columns:
                total_exp += int(pd.to_numeric(df_checklist_exp["獲得EXP"], errors="coerce").fillna(0).sum())
        except Exception as e:
            print(f"チェックリストEXP読み込みエラー: {e}")

    level = 1 + (total_exp // 1000)
    current_exp = total_exp % 1000

    return level, current_exp, total_points
# ==========================================
#　ゲスト画面
# ==========================================
# ==========================================
# ホーム通知
# ==========================================
# 通知イベント本体と、ユーザーごとの既読状態を分離して管理する
NOTIFICATION_EVENTS_CSV = "assets/spread_data/notification_events.csv"
NOTIFICATION_READS_CSV = "assets/spread_data/notification_reads.csv"
LEGACY_NOTIFICATION_CSV = "assets/spread_data/notifications.csv"  # 旧データ移行用
NOTIFICATION_EVENT_COLUMNS = ["ID", "日時", "送信者ID", "送信者名", "種別", "対象者ID", "対象者", "タイトル", "内容", "遷移先", "関連ID"]
NOTIFICATION_READ_COLUMNS = ["通知ID", "宛先ID", "既読", "既読日時"]

def _ensure_notification_storage():
    """初回起動時に通知CSVを自動生成し、旧notifications.csvがあれば一度だけ移行する。"""
    os.makedirs(os.path.dirname(NOTIFICATION_EVENTS_CSV), exist_ok=True)
    if not os.path.exists(NOTIFICATION_EVENTS_CSV):
        pd.DataFrame(columns=NOTIFICATION_EVENT_COLUMNS).to_csv(NOTIFICATION_EVENTS_CSV, index=False, encoding="utf_8_sig")
    if not os.path.exists(NOTIFICATION_READS_CSV):
        pd.DataFrame(columns=NOTIFICATION_READ_COLUMNS).to_csv(NOTIFICATION_READS_CSV, index=False, encoding="utf_8_sig")
    events = pd.read_csv(NOTIFICATION_EVENTS_CSV, encoding="utf_8_sig").fillna("")
    reads = pd.read_csv(NOTIFICATION_READS_CSV, encoding="utf_8_sig").fillna("")
    for c in NOTIFICATION_EVENT_COLUMNS:
        if c not in events.columns: events[c] = ""
    for c in NOTIFICATION_READ_COLUMNS:
        if c not in reads.columns: reads[c] = ""
    # 旧形式は通知IDが宛先ごとに異なる行として保存されているため、行単位で移行
    if os.path.exists(LEGACY_NOTIFICATION_CSV) and not st.session_state.get("notification_legacy_migrated", False):
        try:
            legacy = pd.read_csv(LEGACY_NOTIFICATION_CSV, encoding="utf_8_sig").fillna("")
            known_event_ids = set(events["ID"].astype(str))
            known_reads = set(zip(reads["通知ID"].astype(str), reads["宛先ID"].astype(str)))
            for _, old in legacy.iterrows():
                old_id = str(old.get("ID", ""))
                recipient = str(old.get("宛先ID", ""))
                if not old_id: continue
                if old_id not in known_event_ids:
                    events.loc[len(events)] = {"ID": old_id, "日時": old.get("日時", ""), "送信者ID": "", "送信者名": "",
                        "種別": old.get("種別", ""), "対象者ID": "", "対象者": old.get("対象者", ""),
                        "タイトル": old.get("タイトル", ""), "内容": old.get("内容", ""),
                        "遷移先": old.get("遷移先", ""), "関連ID": old.get("関連ID", "")}
                    known_event_ids.add(old_id)
                key = (old_id, recipient)
                if recipient and key not in known_reads:
                    reads.loc[len(reads)] = {"通知ID": old_id, "宛先ID": recipient,
                        "既読": "1" if str(old.get("既読", "0")) == "1" else "0", "既読日時": ""}
                    known_reads.add(key)
            events[NOTIFICATION_EVENT_COLUMNS].to_csv(NOTIFICATION_EVENTS_CSV, index=False, encoding="utf_8_sig")
            reads[NOTIFICATION_READ_COLUMNS].to_csv(NOTIFICATION_READS_CSV, index=False, encoding="utf_8_sig")
            st.session_state.notification_legacy_migrated = True
        except Exception as e:
            print(f"旧通知データの移行に失敗しました: {e}")
    return events[NOTIFICATION_EVENT_COLUMNS], reads[NOTIFICATION_READ_COLUMNS]

def _notification_sync(path, mode):
    try:
        github_sync_engine(path, mode=mode)
    except Exception as e:
        print(f"通知CSVの同期に失敗しました ({path}): {e}")

def _notification_recipients(event_type, sender_id=None):
    """イベント種別に応じた通知先IDを返す。"""
    recipients = []
    try:
        if os.path.exists(LOGIN_CSV):
            users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
            if {"id", "role"}.issubset(users.columns):
                roles = users["role"].astype(str)
                if event_type in ["おまとめノート", "チェックリスト更新", "業務経験申請"]:
                    mask = roles.str.contains("管理者|教育係|メンター", regex=True, na=False)
                elif event_type in ["業務経験承認", "業務経験差し戻し"]:
                    mask = users["id"].astype(str) == str(sender_id)
                else:
                    mask = users["id"].astype(str) != str(sender_id)
                recipients = users.loc[mask, "id"].astype(str).tolist()
    except Exception as e:
        print(f"通知先の取得に失敗しました: {e}")
    return list(dict.fromkeys(x for x in recipients if x and x != "guest"))

def create_home_notifications(event_type, title, content, sender_id=None, sender_name="", target_id=None, target_name=None):
    """通知イベントを1件保存し、宛先ごとの未読行を既読管理CSVへ保存する。"""
    recipients = _notification_recipients(event_type, sender_id)
    if not recipients: return
    events, reads = _ensure_notification_storage()
    now = datetime.datetime.now()
    event_id = now.strftime("%Y%m%d%H%M%S%f") + "_" + str(sender_id or "system")
    person_name = str(target_name or sender_name or "")
    destination = "board" if event_type in ["掲示板", "問題の疑義"] else ("diary" if event_type == "おまとめノート" else "checklist")
    event = {"ID": event_id, "日時": now.strftime("%Y-%m-%d %H:%M:%S"), "送信者ID": str(sender_id or ""),
             "送信者名": str(sender_name or ""), "種別": event_type, "対象者ID": str(target_id or sender_id or ""),
             "対象者": person_name, "タイトル": title, "内容": content, "遷移先": destination,
             "関連ID": str(target_id or "") if destination == "board" else ""}
    events = pd.concat([events, pd.DataFrame([event])], ignore_index=True)
    new_reads = [{"通知ID": event_id, "宛先ID": str(r), "既読": "0", "既読日時": ""} for r in recipients]
    reads = pd.concat([reads, pd.DataFrame(new_reads)], ignore_index=True)
    events[NOTIFICATION_EVENT_COLUMNS].to_csv(NOTIFICATION_EVENTS_CSV, index=False, encoding="utf_8_sig")
    reads[NOTIFICATION_READ_COLUMNS].to_csv(NOTIFICATION_READS_CSV, index=False, encoding="utf_8_sig")
    _notification_sync(NOTIFICATION_EVENTS_CSV, "upload")
    _notification_sync(NOTIFICATION_READS_CSV, "upload")

def _sync_existing_forum_posts_to_notifications():
    """既存forum_master.csvの投稿を通知イベントへ取り込み、宛先別の未読行を作成する。

    投稿IDを通知IDに含めるため、再実行しても同じ投稿を重複登録しない。
    公開投稿は投稿者以外の職員へ、非公開投稿は教育者のみへ通知する。
    """
    forum_path = "assets/spread_data/forum_master.csv"
    try:
        if not st.session_state.get("forum_notice_source_synced", False):
            _notification_sync(forum_path, "download")
            st.session_state.forum_notice_source_synced = True
        if not os.path.exists(forum_path):
            return
        events, reads = _ensure_notification_storage()
        forum = pd.read_csv(forum_path, encoding="utf_8_sig").fillna("")
        required = ["ID", "日時", "ユーザー", "ユーザーID", "タイトル", "内容", "回答", "ステータス", "公開フラグ"]
        if not set(required).issubset(forum.columns):
            return
        known_ids = set(events["ID"].astype(str))
        known_reads = set(zip(reads["通知ID"].astype(str), reads["宛先ID"].astype(str)))
        login_users = pd.DataFrame()
        if os.path.exists(LOGIN_CSV):
            login_users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
        educator_ids = []
        if not login_users.empty and {"id", "role"}.issubset(login_users.columns):
            educator_mask = login_users["role"].astype(str).str.contains("管理者|教育係|メンター", regex=True, na=False)
            educator_ids = login_users.loc[educator_mask, "id"].astype(str).tolist()

        for _, post in forum.iterrows():
            post_id = str(post.get("ID", "")).strip()
            if not post_id:
                continue
            event_id = f"forum_{post_id}"
            author_id = str(post.get("ユーザーID", "")).strip()
            is_public = str(post.get("公開フラグ", "")).strip() == "公開"
            if is_public:
                recipients = _notification_recipients("掲示板", author_id)
            else:
                recipients = [x for x in educator_ids if x and x != author_id]
            if event_id not in known_ids:
                title = str(post.get("タイトル", "掲示板投稿"))
                content = f"投稿者：{post.get('ユーザー', '')}\n{post.get('内容', '')}"
                answer = str(post.get("回答", "")).strip()
                if answer:
                    content += f"\n\n【回答】\n{answer}"
                event = {
                    "ID": event_id, "日時": str(post.get("日時", "")),
                    "送信者ID": author_id, "送信者名": str(post.get("ユーザー", "")),
                    "種別": "掲示板", "対象者ID": author_id,
                    "対象者": str(post.get("ユーザー", "")),
                    "タイトル": f"掲示板：{str(post.get('ステータス', 'その他')).strip()}：{title}", "内容": content,
                    "遷移先": "board", "関連ID": post_id
                }
                events = pd.concat([events, pd.DataFrame([event])], ignore_index=True)
                known_ids.add(event_id)
            for recipient in recipients:
                key = (event_id, str(recipient))
                if recipient and key not in known_reads:
                    reads.loc[len(reads)] = {"通知ID": event_id, "宛先ID": str(recipient), "既読": "0", "既読日時": ""}
                    known_reads.add(key)
        events[NOTIFICATION_EVENT_COLUMNS].to_csv(NOTIFICATION_EVENTS_CSV, index=False, encoding="utf_8_sig")
        reads[NOTIFICATION_READ_COLUMNS].to_csv(NOTIFICATION_READS_CSV, index=False, encoding="utf_8_sig")
        _notification_sync(NOTIFICATION_EVENTS_CSV, "upload")
        _notification_sync(NOTIFICATION_READS_CSV, "upload")
    except Exception as e:
        print(f"既存掲示板投稿のお知らせ取り込みに失敗しました: {e}")

def _load_user_notifications(uid):
    """イベント本体と本人の既読状態を結合して返す。"""
    if not st.session_state.get("notifications_synced", False):
        _notification_sync(NOTIFICATION_EVENTS_CSV, "download")
        _notification_sync(NOTIFICATION_READS_CSV, "download")
        st.session_state.notifications_synced = True
    events, reads = _ensure_notification_storage()
    _sync_existing_forum_posts_to_notifications()
    events, reads = _ensure_notification_storage()
    mine_reads = reads[reads["宛先ID"].astype(str) == str(uid)].copy()
    mine = events.merge(mine_reads[["通知ID", "宛先ID", "既読", "既読日時"]],
                        left_on="ID", right_on="通知ID", how="inner")
    return mine

def _notification_unread_count(uid):
    try:
        mine = _load_user_notifications(uid)
        return int((mine["既読"].astype(str) != "1").sum())
    except Exception: return 0

def _notification_category(row):
    """通知の大分類と項目名を返す。掲示板はステータス、新人更新は更新内容で分類。"""
    kind = str(row.get("種別", "")).strip()
    title = str(row.get("タイトル", "")).strip()
    if kind in ["掲示板", "お知らせ", "質問", "要望", "問題の異議申し立て", "問題の異議", "問題の疑義"]:
        parts = title.split("：", 2)
        if len(parts) >= 3 and parts[0] == "掲示板":
            category = parts[1]
        else:
            category = next((x for x in ["お知らせ", "質問", "要望", "問題の異議申し立て"] if x in title or kind == x), "その他")
        return "掲示板", category
    mapping = {
        "おまとめノート": "おまとめノート",
        "チェックリスト更新": "チェックリスト",
        "チェックリスト": "チェックリスト",
        "業務経験申請": "業務経験の承認申請",
        "業務経験承認": "業務経験の承認",
        "業務経験差し戻し": "業務経験の差し戻し",
    }
    return "新人進捗", mapping.get(kind, "その他")


def render_home_notifications(show_list=False):
    """ホームでは未読ポップアップ。お知らせ一覧は分類別・件名のみ表示し、詳細内で手動既読化。"""
    user = st.session_state.get("user", {})
    uid = str(user.get("id", "guest"))
    if uid == "guest":
        return
    try:
        mine = _load_user_notifications(uid)
        if mine.empty:
            if show_list: st.info("お知らせはありません。")
            return
        mine["既読"] = mine["既読"].astype(str)
        unread = mine[mine["既読"] != "1"].copy().sort_values("日時", ascending=False)
        shown_ids = set(st.session_state.get("popup_notification_ids", []))
        new_rows = unread[~unread["ID"].astype(str).isin(shown_ids)]
        if not new_rows.empty and st.session_state.get("page", "main") != "notifications":
            latest = new_rows.iloc[0]
            st.toast(f"🔔 {latest.get('タイトル', '新しいお知らせ')}", icon="📣")
            shown_ids.update(new_rows["ID"].astype(str).tolist())
            st.session_state["popup_notification_ids"] = list(shown_ids)
        if not show_list:
            return

        filter_label = st.radio("表示するお知らせ", ["すべて", "未読のみ", "既読のみ"], horizontal=True, key="notification_read_filter")
        rows = mine[mine["既読"] != "1"].copy() if filter_label == "未読のみ" else (mine[mine["既読"] == "1"].copy() if filter_label == "既読のみ" else mine.copy())
        rows = rows.sort_values("日時", ascending=False)
        rows["分類"] = rows.apply(_notification_category, axis=1)
        st.caption(f"未読 {len(unread)} 件 ／ 全 {len(mine)} 件")
        if rows.empty:
            st.info("該当するお知らせはありません。")
            return

        # 「掲示板：カテゴリ：件名」「🔰 新人進捗：更新項目：件名」の形式で表示
        for _, row in rows.iterrows():
            status = "未読" if str(row.get("既読", "0")) != "1" else "既読"
            major, subcategory = _notification_category(row)
            raw_title = str(row.get("タイトル", "通知")).strip()
            if major == "掲示板":
                parts = raw_title.split("：", 2)
                subject = parts[2] if len(parts) >= 3 and parts[0] == "掲示板" else (parts[-1] if parts else raw_title)
                heading = f"📌 掲示板：{subcategory}：{subject}"
            else:
                subject = raw_title
                # 通知タイトル先頭の新人名表記はそのまま件名として保持
                heading = f"🔰 新人進捗：{subcategory}：{subject}"
            with st.expander(f"{'🟢' if status == '未読' else '⚪'} {heading}", expanded=False):
                st.caption(f"{row.get('日時', '')}　／　{status}")
                if str(row.get("対象者", "")).strip():
                    st.caption(f"対象者：{row.get('対象者')}")
                st.write(str(row.get("内容", "")))
                c1, c2 = st.columns(2)
                if c1.button("既読にする" if status == "未読" else "未読に戻す", key=f"notice_toggle_{uid}_{row.get('ID')}"):
                    _, full_reads = _ensure_notification_storage()
                    mask = ((full_reads["通知ID"].astype(str) == str(row.get("ID"))) & (full_reads["宛先ID"].astype(str) == uid))
                    if mask.any():
                        new_read = "0" if status == "既読" else "1"
                        full_reads.loc[mask, "既読"] = new_read
                        full_reads.loc[mask, "既読日時"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") if new_read == "1" else ""
                        full_reads[NOTIFICATION_READ_COLUMNS].to_csv(NOTIFICATION_READS_CSV, index=False, encoding="utf_8_sig")
                        _notification_sync(NOTIFICATION_READS_CSV, "upload")
                    st.rerun()
                if str(row.get("遷移先", "")) == "board" and c2.button("掲示板の投稿を開く", key=f"notice_board_{uid}_{row.get('ID')}"):
                    st.session_state["page"] = "board"
                    st.session_state["notification_target_post_id"] = str(row.get("関連ID", ""))
                    st.session_state["forum_view"] = "list"
                    st.rerun()
    except Exception as e:
        st.warning(f"通知を読み込めませんでした: {e}")

# ==========================================
#　おまとめノート
# ==========================================
def show_diary_page():
    st.markdown("## 📔 おまとめノート")

    # --- 1. ユーザー情報とパス設定 ---
    user = st.session_state.get('user', {})
    u_id = user.get('id', 'guest')
    u_name = user.get('name', 'Unknown')
    u_role = str(user.get('role', '一般'))

    # ユーザー専用ディレクトリ
    USER_DIR = os.path.join("assets", "users", str(u_id))
    os.makedirs(USER_DIR, exist_ok=True)
    DIARY_CSV = os.path.join(USER_DIR, "diary.csv")

    # CSVの初期化
    cols = ["日付", "内容", "コメント"]
    if not os.path.exists(DIARY_CSV):
        pd.DataFrame(columns=cols).to_csv(DIARY_CSV, index=False, encoding="utf_8_sig")

    # データの読み込み
    df = pd.read_csv(DIARY_CSV, encoding="utf_8_sig")
    df = df.sort_values("日付", ascending=False)

    # --- 2. サイドバー：履歴リスト ---
    with st.sidebar:
        st.markdown("### 📅 過去の記録")

        # 選択用のリスト（日付 + コメントありならアイコン表示）
        if not df.empty:
            df_display = df.copy()
            df_display["表示名"] = df_display.apply(
                lambda x: f"📅 {x['日付']} {'💬' if pd.notna(x['コメント']) and x['コメント'].strip() else ''}", axis=1
            )

            # リストから選択
            list_options = ["🆕 新規作成"] + df_display["日付"].tolist()
            selected_date = st.radio("記録を選択", list_options)
        else:
            st.info("記録がありません。")
            selected_date = "🆕 新規作成"

    # --- 3. メインエリア：編集・閲覧 ---
    is_new = (selected_date == "🆕 新規作成")

    if is_new:
        st.subheader("📝 今日の学びを記録する")
        current_date = datetime.datetime.now().date().strftime("%Y-%m-%d")
        default_content = ""
        current_comment = ""
        badge_text = "新規作成"
        badge_color = "blue"
    else:
        # 既存データの取得
        target_row = df[df["日付"] == selected_date].iloc[0]
        current_date = selected_date
        default_content = target_row["内容"]
        current_comment = target_row["コメント"] if pd.notna(target_row["コメント"]) else ""
        badge_text = "編集モード"
        badge_color = "orange"

    # ステータス表示
    st.markdown(f"**ステータス:** :{badge_color}[{badge_text}] 　 **日付:** `{current_date}`")

    # 本文入力
    content = st.text_area("今日の学び・振り返り", value=default_content, height=250, placeholder="今日学んだことや、気づいたことを自由に書きましょう。")

    # フィードバック表示（既存データがある場合のみ）
    if not is_new:
        with st.expander("💬 指導者からのフィードバック", expanded=True):
            if current_comment.strip():
                st.info(current_comment)
            else:
                st.caption("まだフィードバックはありません。保存して指導者の確認を待ちましょう。")

    # アクションボタン
    col_save, col_del, col_space = st.columns([1, 1, 2])

    with col_save:
        if st.button("💾 日誌を保存して同期", type="primary", width="stretch"):
            if not content.strip():
                st.error("内容を入力してください。")
            else:
                # 更新処理
                new_row = {"日付": current_date, "内容": content, "コメント": current_comment}

                if is_new:
                    if current_date in df["日付"].values:
                        df.loc[df["日付"] == current_date, ["内容", "コメント"]] = [content, current_comment]
                    else:
                        df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
                        st.toast("経験値を獲得しました！(+10 EXP)")
                else:
                    df.loc[df["日付"] == current_date, ["内容", "コメント"]] = [content, current_comment]

                # ローカル保存
                df.to_csv(DIARY_CSV, index=False, encoding="utf_8_sig")

                # 新人がおまとめノートを新規作成した場合、教育者へ通知
                if any(r in u_role for r in ["新人", "新採", "研修生"]):
                    create_home_notifications("おまとめノート", f"{u_name}さんがおまとめノートを記載しました",
                                               f"記載日：{current_date}\n内容：{content[:180]}", sender_id=u_id, sender_name=u_name)

                # --- GitHub同期実行 ---
                with st.status("📥 クラウドへ同期中...") as status:
                    try:
                        sync_user_assets(u_id, mode="upload", scope="user")
                        status.update(label="✅ 保存・同期完了", state="complete")
                        time.sleep(1)
                        st.rerun()
                    except Exception as e:
                        status.update(label="❌ 同期失敗", state="error")
                        st.error(f"保存はされましたが同期に失敗しました: {e}")

    with col_del:
        if not is_new:
            if st.button("🗑 記録を削除", width="stretch"):
                df = df[df["日付"] != current_date]
                df.to_csv(DIARY_CSV, index=False, encoding="utf_8_sig")
                # 削除時も同期
                sync_user_assets(u_id, mode="upload", scope="user")
                st.warning("記録を削除し、同期しました。")
                time.sleep(1)
                st.rerun()

    # --- 4. 管理者用：フィードバック入力機能 ---
    is_mentor = any(r in u_role for r in ["管理者", "教育係", "メンター"])

    if is_mentor and not is_new:
        st.divider()
        st.subheader("👨‍🏫 指導者用フィードバック入力")
        new_comment = st.text_area("アドバイス・返信", value=current_comment, key="mentor_comment")
        if st.button("コメントを登録・同期", width="stretch"):
            with st.spinner("反映中..."):
                df.loc[df["日付"] == current_date, "コメント"] = new_comment
                df.to_csv(DIARY_CSV, index=False, encoding="utf_8_sig")

                # 指導者側の操作も即座に同期
                try:
                    sync_user_assets(u_id, mode="upload", scope="user")
                    st.success("フィードバックを登録・同期しました。")
                    time.sleep(1)
                    st.rerun()
                except Exception as e:
                    st.error(f"同期に失敗しました: {e}")
# ==========================================
#　チェックリスト
# ==========================================


# ==========================================
# 新人教育プログラム（期間管理・成長マップ）
# ==========================================
TRAINING_PROGRAM_PATH = "assets/spread_data/training_programs.json"
TRAINING_PROGRESS_PATH = "assets/spread_data/training_positions.csv"
TRAINING_AUDIT_PATH = "assets/spread_data/training_position_history.csv"
TRAINING_ITEM_PROGRESS_PATH = "assets/spread_data/training_item_progress.csv"
TRAINING_EVALUATION_PATH = "assets/spread_data/training_evaluations.csv"

DEFAULT_TRAINING_PROGRAMS = {
    "調剤室業務": {
        "title": "調剤室新人プログラム（1年目）",
        "periods": ["期間1", "期間2", "期間3", "期間4", "期間5", "期間6以降"],
        "items": [
            {"name": "① 計数調剤", "goal": "正確かつ迅速に計数調剤ができる", "details": "計数調剤（PDA）、毒薬管理システム、消耗品の交換", "start_period": 0},
            {"name": "①’ 一包化調剤", "goal": "正確かつ迅速に一包化調剤ができる", "details": "一包化巻き取り、CAT操作（始業前発行分を10時頃を目安に終了する）、調剤変更", "start_period": 0},
            {"name": "② 計量調剤・麻薬調剤", "goal": "正確かつ迅速に計量調剤ができる", "details": "処方鑑査、散剤・水剤・外用（計量）調剤鑑査システム、計数調剤（11時発行分までを12:30を目安に終了）、麻薬調剤（内服／注射）", "start_period": 1},
            {"name": "③ 窓口業務", "goal": "窓口対応を学ぶ", "details": "外来指導患者への対応、院外処方箋対応、外来持ち帰り物品対応、投薬", "start_period": 2},
            {"name": "④ 電話", "goal": "電話対応を学ぶ", "details": "研修生と名乗り、至急・薬剤に関する問い合わせに対応", "start_period": 3},
            {"name": "⑤ 処方鑑査", "goal": "正確かつ迅速に処方前鑑査ができる", "details": "疑義照会、検査値の見方を知る", "start_period": 3},
            {"name": "⑥ 鑑査", "goal": "正確かつ迅速に鑑査ができる", "details": "最終監査（PDA）", "start_period": 4},
        ],
        "evaluations": [
            "評価①：時間内に正確な調剤 5枚/5分（計数調剤のみ・疑義照会なし）",
            "評価②：実技テスト（散剤・水剤・軟膏）",
            "評価③：内規テスト 7割以上正解で合格",
            "評価④：時間内に正確な調剤 10枚/60分（疑義照会・計量調剤あり）",
            "評価⑤：窓口テスト 7割以上正解で合格",
            "評価①・②合格＋免許登録で調剤ダブル監査解除／評価③合格で最終鑑査（ダブル鑑査）開始／評価④合格で最終鑑査ダブル監査解除",
        ],
        "period_evaluations": {
            "0": ["評価①：時間内に正確な調剤 5枚/5分（計数調剤のみ・疑義照会なし）"],
            "1": ["評価②：実技テスト（散剤・水剤・軟膏）"],
            "2": ["評価③：内規テスト 7割以上正解で合格"],
            "3": ["評価④：時間内に正確な調剤 10枚/60分（疑義照会・計量調剤あり）", "評価⑤：窓口テスト 7割以上正解で合格"],
            "4": ["評価⑥：時間内に正確な調剤 10枚/60分（疑義照会・計量調剤あり）"],
        },
    },
    "注射室業務": {
        "title": "注射室新人プログラム（1年目）",
        "periods": ["期間1", "期間2", "期間3", "期間4", "期間5", "期間6以降"],
        "items": [
            {"name": "① 集計表取り揃え／定時処方調剤", "goal": "正確かつ迅速に集計表の取りそろえ、定時処方の調剤ができる", "details": "集計表に基づく取りそろえ、物流請求、消耗品交換、機器トラブル、PDA・ピッキングマシーン・IRISの使用、処方鑑査、調剤", "start_period": 0},
            {"name": "② 化学療法の調剤", "goal": "外来・入院化学療法の調剤ができる", "details": "外来・入院化学療法の運用の違い、定時処方と化学療法の運用の違いを理解し、PDAで調剤する", "start_period": 2},
            {"name": "③ 電話", "goal": "電話対応を学ぶ", "details": "研修生と名乗り、至急・薬剤に関する問い合わせに対応", "start_period": 3},
            {"name": "④ 窓口対応", "goal": "窓口対応を学ぶ", "details": "麻薬払出、麻薬返却、請求薬の受払い対応", "start_period": 4},
            {"name": "⑤ 注射鑑査", "goal": "正確かつ迅速に鑑査ができる", "details": "", "start_period": 5},
        ],
        "evaluations": [
            "評価①：ピッキングリストの監査で3日連続、上位者から指摘なし",
            "評価②：時間内に正確な調剤 1カート/15分（疑義照会なし）",
            "評価③：時間内に正確な調剤 1カート/30分（疑義照会あり）",
            "評価④：内規テスト 7割以上正解で合格",
            "評価⑤：評価基準は注射室プログラムに従う",
            "評価⑥：調剤 1カート/15分×2カート、鑑査 1カート/10分×2カート（疑義照会あり・調剤と鑑査は別カート）",
            "評価①合格でピッキングリストダブル監査解除／評価②＋③合格＋免許登録で注射調剤ダブル鑑査解除／評価④合格で鑑査（ダブル鑑査）開始／評価⑤合格で一人で窓口対応可／評価⑥合格で鑑査ダブル鑑査解除",
        ],
    },
    "ミキシング": {
        "title": "ミキシング新人プログラム（1年目）",
        "periods": ["期間1", "期間2", "期間3"],
        "items": [
            {"name": "① 講義", "goal": "無菌操作、抗癌剤の特性、調製方法が理解できる", "details": "曝露対策、無菌操作（TPN/抗癌剤）、ファシールの使用方法", "start_period": 0},
            {"name": "② TPNの調製", "goal": "TPNの事前監査、確認、準備、調製、片付けが一人でできる", "details": "時間内にミキシングを実施する、入室、無菌操作、ごみの分別", "start_period": 1},
            {"name": "③ 抗癌剤の調製", "goal": "抗癌剤の事前監査、確認、準備、調製、片付けが一人でできる", "details": "時間内にミキシングを実施する、入室、無菌操作、ごみの分別", "start_period": 2},
        ],
        "evaluations": [
            "評価①：TPNを時間内に正確に調製",
            "評価②：抗癌剤を時間内に正確に調製",
            "評価①合格でTPN一人で実施可能／評価②合格で抗癌剤一人で実施可能",
        ],
    },
}

@st.cache_data(ttl=30, show_spinner=False)
def _training_read_json():
    os.makedirs(os.path.dirname(TRAINING_PROGRAM_PATH), exist_ok=True)
    if not os.path.exists(TRAINING_PROGRAM_PATH):
        with open(TRAINING_PROGRAM_PATH, "w", encoding="utf-8-sig") as f:
            json.dump(DEFAULT_TRAINING_PROGRAMS, f, ensure_ascii=False, indent=2)
        _training_read_json.clear()
        if "github_sync_engine" in globals():
            github_sync_engine(TRAINING_PROGRAM_PATH, mode="upload")
        return DEFAULT_TRAINING_PROGRAMS.copy()
    try:
        with open(TRAINING_PROGRAM_PATH, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return DEFAULT_TRAINING_PROGRAMS.copy()
        # 既存JSONに部署ごとの期間数と開始期間を反映する。
        # 注射室・ミキシングは今回の初期配置を確定するため、既存の旧初期値(全項目=期間1)も更新する。
        migrated = False
        for dept, default_prog in DEFAULT_TRAINING_PROGRAMS.items():
            if dept not in data or not isinstance(data[dept], dict):
                data[dept] = default_prog
                migrated = True
                continue
            current_prog = data[dept]
            if dept in ["注射室業務", "ミキシング"] and current_prog.get("periods") != default_prog.get("periods"):
                current_prog["periods"] = list(default_prog.get("periods", []))
                migrated = True
            elif not current_prog.get("periods"):
                current_prog["periods"] = list(default_prog.get("periods", []))
                migrated = True
            default_items = {str(x.get("name", "")): x for x in default_prog.get("items", [])}
            current_items = current_prog.get("items", [])
            for item in current_items:
                base = default_items.get(str(item.get("name", "")), {})
                if "start_period" in base:
                    if "start_period" not in item or (dept in ["注射室業務", "ミキシング"] and item.get("start_period") != base.get("start_period")):
                        item["start_period"] = base["start_period"]
                        migrated = True
            if "period_evaluations" not in current_prog and "period_evaluations" in default_prog:
                current_prog["period_evaluations"] = default_prog["period_evaluations"]
                migrated = True
        if migrated:
            with open(TRAINING_PROGRAM_PATH, "w", encoding="utf-8-sig") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            if "github_sync_engine" in globals():
                github_sync_engine(TRAINING_PROGRAM_PATH, mode="upload")
        return data
    except Exception as e:
        st.error(f"教育プログラム設定を読み込めません: {e}")
        return DEFAULT_TRAINING_PROGRAMS.copy()

@st.cache_data(ttl=15, show_spinner=False)
def _training_read_positions():
    cols = ["職員ID", "氏名", "部署", "現在期間", "更新者", "更新日時", "コメント"]
    if not os.path.exists(TRAINING_PROGRESS_PATH):
        return pd.DataFrame(columns=cols)
    try:
        df = read_master_csv(TRAINING_PROGRESS_PATH, encoding="utf_8_sig")
        for c in cols:
            if c not in df.columns:
                df[c] = ""
        return df[cols].fillna("")
    except Exception:
        return pd.DataFrame(columns=cols)

def _training_save_positions(df):
    os.makedirs(os.path.dirname(TRAINING_PROGRESS_PATH), exist_ok=True)
    df.to_csv(TRAINING_PROGRESS_PATH, index=False, encoding="utf_8_sig")
    _training_read_positions.clear()
    if "github_sync_engine" in globals():
        github_sync_engine(TRAINING_PROGRESS_PATH, mode="upload")

def _training_read_table(path, columns):
    """教育プログラム用CSVを安全に読み込む。"""
    if not os.path.exists(path):
        return pd.DataFrame(columns=columns)
    try:
        df = read_master_csv(path, encoding="utf_8_sig")
        for col in columns:
            if col not in df.columns:
                df[col] = ""
        return df[columns].fillna("")
    except Exception as e:
        st.warning(f"教育プログラムの記録を読み込めませんでした: {os.path.basename(path)}（{e}）")
        return pd.DataFrame(columns=columns)


def _training_append_record(path, row, columns):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = _training_read_table(path, columns)
    new = pd.concat([old, pd.DataFrame([row])], ignore_index=True)
    new.to_csv(path, index=False, encoding="utf_8_sig")
    if "github_sync_engine" in globals():
        github_sync_engine(path, mode="upload")
    return new


def _training_item_state(uid, dept, item_name):
    df = _training_read_table(TRAINING_ITEM_PROGRESS_PATH,
        ["職員ID", "部署", "項目", "本人チェック", "本人チェック日時", "承認状態", "承認者", "承認日時", "コメント"])
    rows = df[(df["職員ID"].astype(str) == str(uid)) & (df["部署"].astype(str) == str(dept)) & (df["項目"].astype(str) == str(item_name))]
    return rows.iloc[-1].to_dict() if not rows.empty else {}


def _training_item_start(item):
    """項目の開始期間。未設定はNoneとして勝手に開始時期を決めない。"""
    value = item.get("start_period")
    try:
        return max(0, int(value)) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _training_is_approver(user):
    role = str(user.get("role", "一般"))
    name = str(user.get("name", ""))
    uid = str(user.get("id", "guest"))
    return uid != "guest" and not any(x in role for x in ["新人", "新採", "研修生"])


TRAINING_INDEPENDENCE_ITEMS = {
    "調剤室業務": ["計数調剤", "計量調剤", "一包化調剤", "麻薬調剤", "処方監査", "最終監査", "窓口業務"],
    "注射室業務": ["集計表の確認", "定時の調剤", "未来日外来の調剤", "化学療法の調剤", "削除せんの回収", "終了業務", "麻薬の受け取りと払い出し", "最終監査"],
    "ミキシング": ["TPN", "抗がん剤"],
}


def _training_independence_status(uid, dept, item_name):
    """独り立ち状況は業務ごとの先輩承認をもって判定する。"""
    state = _training_item_state(uid, dept, item_name)
    return str(state.get("承認状態", "未実施")) == "承認済み", state


def _training_independence_groups(uid, dept):
    """業務を「独り立ち」と「ダブルチェック」に二分して返す。"""
    independent_items, double_check_items = [], []
    for item_name in TRAINING_INDEPENDENCE_ITEMS.get(dept, []):
        independent, _ = _training_independence_status(uid, dept, item_name)
        (independent_items if independent else double_check_items).append(item_name)
    return independent_items, double_check_items


def _render_learner_independence_overview(uid, dept, compact=False):
    """新人1名×部署1つの独り立ち状況を一目で見せる。"""
    independent_items, double_check_items = _training_independence_groups(uid, dept)
    total = len(independent_items) + len(double_check_items)
    st.markdown(f"**{dept}　{len(independent_items)}/{total} 項目 独り立ち**")
    if independent_items:
        st.markdown("<span style='color:#16834a;font-weight:700'>● 独り立ち</span>　" + "、".join(independent_items), unsafe_allow_html=True)
    else:
        st.caption("● 独り立ち：なし")
    if double_check_items:
        st.markdown("<span style='color:#c62828;font-weight:700'>● ダブルチェック</span>　" + "、".join(double_check_items), unsafe_allow_html=True)
    else:
        st.markdown("<span style='color:#16834a;font-weight:700'>● ダブルチェック：なし</span>", unsafe_allow_html=True)



def _training_current_period_info(uid, dept, program, positions=None):
    """新人の現在期間と、その期間に開始する教育項目を返す。"""
    if positions is None:
        positions = _training_read_positions()
    periods = program.get("periods", []) or []
    mine = positions[(positions["職員ID"].astype(str) == str(uid)) & (positions["部署"].astype(str) == str(dept))]
    if not periods:
        return None, "期間未設定", [], [], False
    idx = 0
    configured = not mine.empty
    if configured:
        try:
            idx = max(0, min(int(mine.iloc[-1]["現在期間"]), len(periods) - 1))
        except (TypeError, ValueError):
            idx = 0
    current_label = str(periods[idx])
    items = program.get("items", []) or []
    mapped = [x for x in items if _training_item_start(x) is not None]
    if mapped:
        current_items = [x for x in mapped if _training_item_start(x) <= idx]
        return idx, current_label, current_items, [], configured
    # 元資料に期間ごとの割当がない部署は、今期の目標と断定せず全体目標として表示する。
    return idx, current_label, [], items, configured


def _render_training_period_targets(uid, dept, program, positions=None, compact=False):
    idx, period_label, current_items, unassigned_items, configured = _training_current_period_info(
        uid, dept, program, positions
    )
    # 職員が初めてその部署に入った時点では期間1から開始する。教育者の設定待ちにはしない。
    st.markdown(f"**現在期間：{period_label}**")
    if current_items:
        st.markdown("<div style='font-weight:700;margin:3px 0 5px'>今期に取り組む目標</div>", unsafe_allow_html=True)
        for item in current_items:
            name = str(item.get("name", "教育項目"))
            goal = str(item.get("goal", "")).strip()
            details = str(item.get("details", "")).strip()
            line = f"**{name}**" + (f"：{goal}" if goal else "")
            st.markdown(line)
            if details and not compact:
                st.caption(details)
    elif unassigned_items:
        st.caption("期間ごとの割当は元資料に記載がないため、以下は全体目標です（今期分の確定表示ではありません）。")
        for item in unassigned_items:
            name = str(item.get("name", "教育項目"))
            goal = str(item.get("goal", "")).strip()
            st.markdown(f"**{name}**" + (f"：{goal}" if goal else ""))
    else:
        st.caption("この期間に開始する目標は登録されていません。")
    return idx, period_label


def _render_training_dept_snapshot(uid, dept, program, positions=None, compact=False):
    """ホーム画面共通：部署ごとの期間・今期目標・各業務の状態を一枚に集約。"""
    independent, double_check = _training_independence_groups(uid, dept)
    total = len(independent) + len(double_check)
    idx, period_label, current_items, unassigned_items, configured = _training_current_period_info(
        uid, dept, program, positions
    )
    goals = current_items if current_items else unassigned_items
    if current_items:
        target_label = "今期の目標"
    elif unassigned_items:
        target_label = "教育項目（期間別の割当なし）"
    else:
        target_label = "今期の目標"
    target_html = "".join(
        f"<div class='pq-training-goal'><b>{html.escape(str(x.get('name','教育項目')))}</b>"
        + (f"：{html.escape(str(x.get('goal','')))}" if str(x.get('goal','')).strip() else "")
        + "</div>" for x in goals
    ) or "<div class='pq-training-empty'>この期間に開始する目標はありません</div>"
    status_html = "".join(
        f"<div class='pq-training-status {'is-independent' if name in independent else 'is-double'}'>"
        f"<span>{html.escape(name)}</span><b>{'独り立ち' if name in independent else 'ダブルチェック'}</b></div>"
        for name in TRAINING_INDEPENDENCE_ITEMS.get(dept, [])
    )
    card = f"""
    <div class='pq-training-snapshot'>
      <div class='pq-training-head'><div class='pq-training-dept'>{html.escape(str(dept))}</div>
        <div class='pq-training-period'>{html.escape(str(period_label))}</div></div>
      <div class='pq-training-target-title'>{target_label}</div>
      <div class='pq-training-targets'>{target_html}</div>
      <div class='pq-training-counts'><span class='pq-training-green'>独り立ち {len(independent)}/{total}</span>
        <span class='pq-training-red'>ダブルチェック {len(double_check)}/{total}</span></div>
      <div class='pq-training-status-list'>{status_html}</div>
    </div>"""
    st.markdown(card, unsafe_allow_html=True)


def _render_independence_list(uid, dept, items):
    st.markdown("### 独り立ち状況")
    st.caption("新人本人が実施を申告し、先輩薬剤師が承認すると『独り立ち』になります。")
    cols = st.columns(2)
    for i, item_name in enumerate(items):
        independent, state = _training_independence_status(uid, dept, item_name)
        with cols[i % 2]:
            if independent:
                st.success(f"✓ {item_name}：独り立ち")
                st.caption(f"承認：{state.get('承認者','')}　{state.get('承認日時','')}")
            elif str(state.get("本人チェック", "")) == "1":
                st.error(f"{item_name}：ダブルチェック")
            else:
                st.markdown(f"<span style='color:#c62828;font-weight:700'>{html.escape(item_name)}：ダブルチェック</span>", unsafe_allow_html=True)
                checked = st.checkbox(f"{item_name}を実施しました", key=f"independent_check_{uid}_{dept}_{i}")
                if st.button(f"{item_name}を提出", key=f"independent_submit_{uid}_{dept}_{i}", width="stretch"):
                    if not checked:
                        st.warning("実施チェックを入れてから提出してください。")
                    else:
                        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        _training_append_record(TRAINING_ITEM_PROGRESS_PATH, {
                            "職員ID": uid, "部署": dept, "項目": item_name, "本人チェック": "1",
                            "本人チェック日時": now, "承認状態": "確認待ち", "承認者": "", "承認日時": "", "コメント": ""
                        }, ["職員ID", "部署", "項目", "本人チェック", "本人チェック日時", "承認状態", "承認者", "承認日時", "コメント"])
                        create_home_notifications("業務経験申請", f"{st.session_state.get('user', {}).get('name', '新人')}さんが業務経験を申請しました",
                                                   f"部署：{dept}\n業務：{item_name}", sender_id=uid,
                                                   sender_name=st.session_state.get('user', {}).get('name', ''), target_id=uid,
                                                   target_name=st.session_state.get('user', {}).get('name', ''))
                        st.success("先輩薬剤師へ確認を依頼しました。")
                        st.rerun()


def render_training_home_progress(is_educator=False):
    """ホーム画面用の軽量な教育プログラム進捗表示。"""
    programs = _training_read_json()
    positions = _training_read_positions()
    st.markdown("### 🗺️ 教育プログラム")
    if not programs:
        st.caption("教育プログラムはまだ設定されていません。")
        return
    if is_educator:
        if not os.path.exists(LOGIN_CSV):
            st.caption("職員マスターが見つかりません。")
            return
        try:
            users = read_master_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
            users = users[users["role"].astype(str).str.contains("新人|新採|研修生", na=False)]
        except Exception:
            users = pd.DataFrame()
        if users.empty:
            st.caption("新人ユーザーが登録されていません。")
            return
        st.markdown("#### 新人別・教育状況一覧")
        st.caption("各新人の部署ごとに、現在期間・今期の目標・独り立ち業務をまとめて表示します。")
        for _, u in users.iterrows():
            uid = str(u["id"])
            st.markdown(f"**{u['name']}さん**")
            dept_cols = st.columns(max(1, min(3, len(programs))))
            for i, (dept, prog) in enumerate(programs.items()):
                with dept_cols[i % len(dept_cols)]:
                    _render_training_dept_snapshot(uid, dept, prog, positions, compact=True)
        if st.button("教育プログラム管理を開く", key="home_open_training_admin", width="stretch"):
            st.session_state["page"] = "mentor"
            st.session_state["mentor_menu_v3"] = "🗺️ 教育プログラム管理"
            st.rerun()
        return

    uid = str(st.session_state.get("user", {}).get("id", "guest"))
    if uid == "guest":
        st.caption("ログインすると自分の教育プログラム進捗を確認できます。")
        return
    st.markdown("#### あなたの教育状況")
    dept_cols = st.columns(max(1, min(3, len(programs))))
    for i, (dept, prog) in enumerate(programs.items()):
        with dept_cols[i % len(dept_cols)]:
            _render_training_dept_snapshot(uid, dept, prog, positions, compact=True)
    if st.button("成長マップを開く", key="home_open_training_map", width="stretch"):
        st.session_state["page"] = "training_map"
        st.rerun()

def show_training_map():
    """新人向け：現在期間と業務ごとの独り立ち状況を表示する。"""
    user = st.session_state.get("user", {})
    uid = str(user.get("id", "guest"))
    programs = _training_read_json()
    positions = _training_read_positions()
    st.title("🗺️ 新人教育プログラム")
    st.caption("現在の期間と、先輩薬剤師の確認が完了した独り立ち業務を確認できます。")
    if uid == "guest":
        st.info("職員ログインすると教育プログラムを確認できます。")
        return
    if not programs:
        st.info("教育プログラムがまだ設定されていません。")
        return
    dept = st.selectbox("部署・プログラム", list(programs.keys()), key="training_map_department")
    program = programs[dept]
    mine = positions[(positions["職員ID"].astype(str) == uid) & (positions["部署"] == dept)]
    periods = program.get("periods", [])
    if not periods:
        st.warning("期間が設定されていません。"); return
    current = 0
    if not mine.empty:
        try: current = max(0, min(int(mine.iloc[-1]["現在期間"]), len(periods)-1))
        except (TypeError, ValueError): current = 0
    st.subheader(program.get("title", dept))
    _render_training_period_targets(uid, dept, program, positions, compact=False)

    st.markdown("### 業務項目・実施状況")
    for n, item in enumerate(program.get("items", [])):
        item_name = str(item.get("name", f"項目{n+1}"))
        start_period = _training_item_start(item)
        state = _training_item_state(uid, dept, item_name)
        started = start_period is not None and current >= start_period
        with st.container(border=True):
            st.markdown(f"**{item_name}**")
            if item.get("goal"):
                st.write(f"目標：{item.get('goal')}")
            if item.get("details"):
                st.caption(item.get("details"))
            if start_period is None:
                st.caption("開始期間未設定")
            elif not started:
                st.caption(f"開始予定：{periods[start_period] if start_period < len(periods) else '期間設定外'}")
            else:
                status = str(state.get("承認状態", "未実施"))
                if status == "承認済み":
                    st.success(f"独り立ち確認済み：{state.get('承認者','')}（{state.get('承認日時','')}）")
                elif status == "差し戻し":
                    st.warning(f"差し戻し：{state.get('コメント','')}")
                elif str(state.get("本人チェック", "")) == "1":
                    st.info("本人チェック済み・先輩の確認待ち")
                checked = st.checkbox("この業務を実施しました", value=str(state.get("本人チェック", "")) == "1",
                    key=f"training_self_{uid}_{dept}_{n}", disabled=status == "承認済み")
                comment = st.text_input("先輩へのコメント（任意）", key=f"training_self_comment_{uid}_{dept}_{n}")
                if st.button("実施状況を提出", key=f"training_submit_{uid}_{dept}_{n}", width="stretch"):
                    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    _training_append_record(TRAINING_ITEM_PROGRESS_PATH, {
                        "職員ID": uid, "部署": dept, "項目": item_name,
                        "本人チェック": "1" if checked else "0", "本人チェック日時": now if checked else "",
                        "承認状態": "確認待ち" if checked else "未実施", "承認者": "", "承認日時": "", "コメント": comment
                    }, ["職員ID", "部署", "項目", "本人チェック", "本人チェック日時", "承認状態", "承認者", "承認日時", "コメント"])
                    create_home_notifications("業務経験申請", f"{user.get('name', '新人')}さんが業務経験を申請しました",
                                               f"部署：{dept}\n業務：{item_name}", sender_id=uid,
                                               sender_name=user.get("name", ""), target_id=uid, target_name=user.get("name", ""))
                    st.success("実施状況を保存しました。")
                    st.rerun()

    independence_items = TRAINING_INDEPENDENCE_ITEMS.get(dept, [])
    if independence_items:
        st.divider()
        _render_independence_list(uid, dept, independence_items)
    if not mine.empty and str(mine.iloc[-1].get("コメント", "")).strip():
        st.info(f"教育者からのコメント：{mine.iloc[-1]['コメント']}")

def render_training_approval_queue():
    """ログイン済みの先輩薬剤師向け承認キュー。新人・ゲストは承認不可。"""
    user = st.session_state.get("user", {})
    role = str(user.get("role", "一般"))
    if str(user.get("id", "guest")) == "guest" or any(x in role for x in ["新人", "新採", "研修生"]):
        st.error("業務の承認は先輩薬剤師のみ利用できます。")
        return
    st.title("📝 新人の業務実施確認")
    item_cols = ["職員ID", "部署", "項目", "本人チェック", "本人チェック日時", "承認状態", "承認者", "承認日時", "コメント"]
    records = _training_read_table(TRAINING_ITEM_PROGRESS_PATH, item_cols)
    pending = records[(records["本人チェック"].astype(str) == "1") & (records["承認状態"].astype(str).isin(["確認待ち", "差し戻し"]))]
    if pending.empty:
        st.success("現在、承認待ちの業務はありません。")
        return
    opts = {}
    for ix, r in pending.iterrows():
        label = f"{r['職員ID']}｜{r['部署']}｜{r['項目']}｜提出 {r['本人チェック日時']}"
        opts[label] = ix
    selected = st.selectbox("確認する業務", list(opts.keys()), key="training_approval_select_shared")
    rec = pending.loc[opts[selected]]
    st.write(f"新人ID：{rec['職員ID']}　／　部署：{rec['部署']}")
    st.write(f"本人コメント：{rec['コメント'] or 'なし'}")
    decision_comment = st.text_area("確認コメント", key="training_approval_comment_shared")
    c1, c2 = st.columns(2)
    with c1: approve = st.button("承認する", type="primary", width="stretch", key="training_approve_shared")
    with c2: reject = st.button("差し戻す", width="stretch", key="training_reject_shared")
    if approve or reject:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        records.loc[opts[selected], "承認状態"] = "承認済み" if approve else "差し戻し"
        records.loc[opts[selected], "承認者"] = str(user.get("name", "先輩薬剤師"))
        records.loc[opts[selected], "承認日時"] = now
        records.loc[opts[selected], "コメント"] = decision_comment
        records.to_csv(TRAINING_ITEM_PROGRESS_PATH, index=False, encoding="utf_8_sig")
        if "github_sync_engine" in globals(): github_sync_engine(TRAINING_ITEM_PROGRESS_PATH, mode="upload")
        target_user = ""
        try:
            _users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
            _matched = _users[_users["id"].astype(str) == str(rec["職員ID"])]
            if not _matched.empty:
                target_user = str(_matched.iloc[0].get("name", ""))
        except Exception:
            pass
        create_home_notifications("業務経験承認" if approve else "業務経験差し戻し",
                                   f"{rec['部署']}の業務経験が{'承認' if approve else '差し戻し'}されました",
                                   f"業務：{rec['項目']}\n確認者：{user.get('name', '教育者')}\nコメント：{decision_comment or 'なし'}",
                                   sender_id=str(rec["職員ID"]), target_id=str(rec["職員ID"]), target_name=target_user)
        st.success("承認しました。" if approve else "差し戻しました。")
        st.rerun()


def show_training_educator():
    """教育担当者・先輩向け：新人の現在期間と業務承認を管理する。"""
    user = st.session_state.get("user", {})
    programs = _training_read_json()
    positions = _training_read_positions()
    st.title("🎓 教育プログラム管理")
    if os.path.exists(LOGIN_CSV):
        try:
            all_users = read_master_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
        except Exception:
            all_users = pd.DataFrame(columns=["id", "name", "role"])
    else:
        all_users = pd.DataFrame(columns=["id", "name", "role"])
    for col in ["role", "id", "name"]:
        if col not in all_users.columns: all_users[col] = ""
    learners = all_users[all_users["role"].astype(str).apply(_is_learner_role)].copy()
    category_map = _load_learner_categories()
    if not learners.empty:
        learners["新人区分"] = learners["id"].astype(str).map(category_map).fillna("新卒")
        learners["_区分順"] = learners["新人区分"].map({"新卒": 0, "中途": 1, "復帰": 2})
    tabs = st.tabs(["👥 新人の現在期間・独り立ち状況", "📝 業務の承認", "🗓️ 期間の設定"])
    with tabs[0]:
        if not learners.empty:
            st.markdown("#### 新人別・教育状況一覧")
            st.caption("現在期間・今期の目標・独り立ち業務を部署ごとに一覧できます。区分で絞り込み、氏名順・区分順に並び替えできます。")
            c_filter, c_sort = st.columns(2)
            with c_filter:
                training_category_filter = st.multiselect(
                    "表示する区分", LEARNER_CATEGORY_OPTIONS, default=LEARNER_CATEGORY_OPTIONS,
                    key="training_educator_category_filter_v1"
                )
            with c_sort:
                training_sort = st.selectbox(
                    "並び替え", ["区分順 → 氏名順", "氏名順", "氏名逆順"],
                    key="training_educator_sort_v1"
                )
            learners = learners[learners["新人区分"].isin(training_category_filter)].copy()
            if training_sort == "氏名順":
                learners = learners.sort_values("name", kind="stable")
            elif training_sort == "氏名逆順":
                learners = learners.sort_values("name", ascending=False, kind="stable")
            else:
                learners = learners.sort_values(["_区分順", "name"], kind="stable")
            for _, learner in learners.iterrows():
                uid = str(learner["id"])
                category_label = _learner_category_label(learner["新人区分"])
                suffix = f"（{category_label}）" if category_label else ""
                st.markdown(f"**{learner['name']}さん** {suffix}")
                dept_cols = st.columns(max(1, min(3, len(programs))))
                for i, (dept, prog) in enumerate(programs.items()):
                    with dept_cols[i % len(dept_cols)]:
                        _render_training_dept_snapshot(uid, dept, prog, positions, compact=True)
            if not learners.empty:
                st.markdown("#### 新人ごとの教育プログラム詳細")
                learner_options = {f"{r['name']}（{r['id']}）": str(r['id']) for _, r in learners.iterrows()}
                selected_label = st.selectbox("詳細を表示する新人", list(learner_options.keys()), key="training_educator_detail_learner")
                selected_uid = learner_options[selected_label]
                selected_learner = learners[learners["id"].astype(str) == selected_uid].iloc[0]
                st.caption(f"{selected_learner['name']}さんの教育プログラム")
                for dept, prog in programs.items():
                    match = positions[(positions["職員ID"].astype(str) == selected_uid) & (positions["部署"] == dept)]
                    periods = prog.get("periods", [])
                    current_idx = 0
                    if not match.empty and periods:
                        try: current_idx = max(0, min(int(match.iloc[-1]["現在期間"]), len(periods)-1))
                        except (TypeError, ValueError): current_idx = 0
                    current_label = periods[current_idx] if periods else "未設定"
                    with st.expander(f"{dept}｜現在期間：{current_label}", expanded=False):
                        _render_training_period_targets(selected_uid, dept, prog, positions, compact=False)
                        st.divider()
                        detail_rows = []
                        for n, item in enumerate(prog.get("items", [])):
                            name = str(item.get("name", f"項目{n+1}"))
                            start_idx = _training_item_start(item)
                            task_state = _training_item_state(selected_uid, dept, name)
                            approval = str(task_state.get("承認状態", "未実施"))
                            task_status = "独り立ち" if approval == "承認済み" else "ダブルチェック"
                            detail_rows.append({"教育項目": name,
                                "開始期間": periods[start_idx] if start_idx is not None and start_idx < len(periods) else "未設定",
                                "状態": task_status,
                                "目標": item.get("goal", ""),
                                "詳細": item.get("details", "")})
                        if detail_rows:
                            st.dataframe(pd.DataFrame(detail_rows), hide_index=True, width="stretch")
                        st.markdown("**独り立ち確認項目**")
                        independence_rows = []
                        for item_name in TRAINING_INDEPENDENCE_ITEMS.get(dept, []):
                            independent, state = _training_independence_status(selected_uid, dept, item_name)
                            status_label = "独り立ち" if independent else "ダブルチェック"
                            independence_rows.append({"業務": item_name, "状態": status_label,
                                "承認者": state.get("承認者", ""), "承認日時": state.get("承認日時", "")})
                        if independence_rows:
                            st.dataframe(pd.DataFrame(independence_rows), hide_index=True, width="stretch")
            else: st.info("新人ユーザーが登録されていません。")
    with tabs[1]:
        render_training_approval_queue()
    with tabs[2]:
        if learners.empty or not programs:
            st.info("新人または教育プログラムが登録されていません。")
        else:
            labels = {f"{r['name']}（{r['id']}）": str(r['id']) for _, r in learners.iterrows()}
            learner_label = st.selectbox("新人を選択", list(labels.keys()), key="training_period_learner")
            uid = labels[learner_label]
            learner_name = str(learners[learners["id"].astype(str) == uid].iloc[0]["name"])
            dept = st.selectbox("部署", list(programs.keys()), key="training_period_dept")
            periods = programs[dept].get("periods", [])
            if periods:
                current_rows = positions[(positions["職員ID"].astype(str) == uid) & (positions["部署"] == dept)]
                current_idx = 0
                if not current_rows.empty:
                    try: current_idx = max(0, min(int(current_rows.iloc[-1]["現在期間"]), len(periods)-1))
                    except (TypeError, ValueError): current_idx = 0
                selected_period = st.selectbox("現在期間", periods, index=current_idx, key="training_manual_period")
                comment = st.text_input("変更理由・コメント（任意）", key="training_manual_period_comment")
                if st.button("期間を保存", type="primary", width="stretch", key="training_manual_period_save"):
                    new_idx = periods.index(selected_period)
                    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    old_period = periods[current_idx]
                    new_row = {"職員ID": uid, "氏名": learner_name, "部署": dept, "現在期間": new_idx,
                        "更新者": str(user.get("name", "教育担当者")), "更新日時": now, "コメント": comment}
                    updated = positions[~((positions["職員ID"].astype(str) == uid) & (positions["部署"] == dept))]
                    _training_save_positions(pd.concat([updated, pd.DataFrame([new_row])], ignore_index=True))
                    _training_append_record(TRAINING_AUDIT_PATH, {"職員ID": uid, "氏名": learner_name, "部署": dept,
                        "変更前": old_period, "変更後": selected_period, "更新者": new_row["更新者"],
                        "更新日時": now, "コメント": comment},
                        ["職員ID", "氏名", "部署", "変更前", "変更後", "更新者", "更新日時", "コメント"])
                    st.success(f"{learner_name}さんの現在期間を{selected_period}に設定しました。")
                    st.rerun()
        st.caption("期間の更新は教育担当者が行います。評価①・②などの評価項目は表示・管理しません。")

def show_checklist_menu():
    """📊 チェックリストのトップメニュー（部署選択）"""
    st.markdown("### 📊 部署別チェックリスト")
    st.write("習得度を確認・更新する部署を選択してください。")

    # 戻るボタン
    if st.button("← メインメニューへ戻る"):
        st.session_state['page'] = 'main'
        st.rerun()

    st.divider()

    # --- ボタンの配置 ---
    # 2列構成（または1列）でボタンを配置
    col1, col2 = st.columns(2)

    with col1:
        # 1. 調剤室
        if st.button("💊 調剤室", width="stretch"):
            st.session_state['current_task_view'] = '調剤室業務'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

        # 3. DI室（設計中）
        if st.button("ℹ️ DI室 (設計中)", width="stretch"):
            st.session_state['current_task_view'] = 'DI室'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

        # 5. ミキシングルーム
        if st.button("🧪 ミキシングルーム", width="stretch"):
            st.session_state['current_task_view'] = 'ミキシング'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

    with col2:
        # 2. 注射室
        if st.button("💉 注射室", width="stretch"):
            st.session_state['current_task_view'] = '注射室業務'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

        # 4. 製剤室（設計中）
        if st.button("⚗️ 製剤室 (設計中)", width="stretch"):
            st.session_state['current_task_view'] = '製剤室'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

        # 6. 麻薬
        if st.button("🧪 麻薬", width="stretch"):
            st.session_state['current_task_view'] = '麻薬'
            st.session_state['page'] = 'checklist_detail'
            st.rerun()

def show_progress_page():
    """📊 習得度チェックリスト画面（時間保存なし・同期有効版）"""
    # セッションから表示対象（調剤室 or 注射室）を取得
    name = st.session_state.get('current_task_view', '不明')

    # パス設定
    TASK_CSV = "assets/spread_data/task_list.csv"
    u_id = st.session_state['user'].get('id', 'guest')
    PROG_PATH = f"assets/users/{u_id}/my_progress.csv"
    # --- 修正：HEADERから「最終更新」を削除 ---
    HEADER = ["カテゴリ", "項目", "習得度"]

    # --- 同期・読み込み処理 ---
    if f"prog_synced_{name}" not in st.session_state:
        # 画面を開いた際に最新データをGitHubから取得
        github_sync_engine(PROG_PATH, mode="download")
        st.session_state[f"prog_synced_{name}"] = True

    current_progress = {}
    if os.path.exists(PROG_PATH):
        try:
            df_existing = pd.read_csv(PROG_PATH, encoding="utf_8_sig")
            target_rows = df_existing[df_existing["カテゴリ"] == name]
            current_progress = dict(zip(target_rows["項目"], target_rows["習得度"]))
        except:
            pass

    # タスクデータの読み込み
    if os.path.exists(TASK_CSV):
        df_tasks = read_master_csv(TASK_CSV, encoding="utf_8_sig")
        relevant_tasks = df_tasks[df_tasks["カテゴリ"] == name]["項目"].tolist()
    else:
        st.error("タスクリスト(task_list.csv)が見つかりません。")
        relevant_tasks = []

    # --- 評価項目の入力計算 ---
    scores = []
    st.markdown(f"### 📊 {name} の習得度")
    for task in relevant_tasks:
        col_t, col_s = st.columns([3, 2])
        col_t.write(f"**{task}**")
        val = col_s.select_slider(
            "自信度",
            options=[1, 2, 3, 4, 5],
            value=current_progress.get(task, 1),
            key=f"t_{name}_{task}",
            label_visibility="collapsed"
        )
        scores.append(val)

    # 進捗計算
    perc = 0
    if scores:
        perc = int(((sum(scores) - len(scores)) / (len(scores) * 4)) * 100)
        st.divider()
        st.write(f"現在の習得状況: **{perc}%**")
        st.progress(perc / 100)
    else:
        st.info("該当する項目がありません。")

    # --- スマホでも常に見える保存・戻る操作 ---
    action_col1, action_col2 = st.columns([2, 1])
    with action_col1:
        save_progress_clicked = st.button("💾 進捗を保存", type="primary", width="stretch", key="main_save_progress_btn")
    with action_col2:
        back_progress_clicked = st.button("← 戻る", width="stretch", key="main_back_progress_btn")

    if back_progress_clicked:
        st.session_state['page'] = 'checklist'
        st.rerun()

    if save_progress_clicked:
        new_rows = []
        if os.path.exists(PROG_PATH):
            try:
                df_old = pd.read_csv(PROG_PATH, encoding="utf_8_sig")
                new_rows = df_old[df_old["カテゴリ"] != name][HEADER].values.tolist()
            except Exception:
                pass
        for task, score in zip(relevant_tasks, scores):
            new_rows.append([name, task, score])
        old_level, _, _ = calculate_user_stats(u_id)
        new_score_map = {task: score for task, score in zip(relevant_tasks, scores)}
        gained_exp = update_checklist_exp(u_id=u_id, category=name, new_scores=new_score_map, previous_scores=current_progress)
        df_save = pd.DataFrame(new_rows, columns=HEADER)
        os.makedirs(os.path.dirname(PROG_PATH), exist_ok=True)
        df_save.to_csv(PROG_PATH, index=False, encoding="utf_8_sig")
        success = github_sync_engine(PROG_PATH, mode="upload")
        _current_user = st.session_state.get("user", {})
        if any(x in str(_current_user.get("role", "")) for x in ["新人", "新採", "研修生"]):
            create_home_notifications("チェックリスト更新", f"{_current_user.get('name', '新人')}さんがチェックリストを更新しました",
                                      f"更新カテゴリ：{name}\n進捗：{perc}%", sender_id=u_id,
                                      sender_name=_current_user.get("name", ""), target_id=u_id,
                                      target_name=_current_user.get("name", ""))
        new_level, _, _ = calculate_user_stats(u_id)
        if gained_exp > 0:
            st.session_state["home_exp_event"] = {
                "gained_exp": int(gained_exp), "old_level": int(old_level),
                "new_level": int(new_level), "source": "checklist"
            }
        if success:
            st.success("進捗を保存し、GitHubに同期しました！")
        else:
            st.warning("進捗とEXPはPCに保存しました（GitHub同期は未完了）。")
        st.session_state["page"] = "main"
        st.rerun()

    # --- デスクトップ用サイドバーにも従来操作を残す ---
    with st.sidebar:
        st.markdown("---")
        # 1. 保存ボタン
        if st.button("💾 保存して同期", type="primary", width="stretch", key="side_save_btn"):
            # --- 保存ロジック（日付処理を削除） ---
            new_rows = []

            # 既存の他カテゴリのデータは維持する
            if os.path.exists(PROG_PATH):
                try:
                    df_old = pd.read_csv(PROG_PATH, encoding="utf_8_sig")
                    # 現在のカテゴリ（name）以外の行を抽出してリスト化
                    new_rows = df_old[df_old["カテゴリ"] != name][HEADER].values.tolist()
                except:
                    pass

            # 現在表示中のデータを追加
            for task, score in zip(relevant_tasks, scores):
                new_rows.append([name, task, score])

            # 保存前のレベルを記録し、今回の習得度上昇分だけEXPを加算
            old_level, _, _ = calculate_user_stats(u_id)
            new_score_map = {task: score for task, score in zip(relevant_tasks, scores)}
            gained_exp = update_checklist_exp(
                u_id=u_id,
                category=name,
                new_scores=new_score_map,
                previous_scores=current_progress
            )

            # 保存用データフレーム作成
            df_save = pd.DataFrame(new_rows, columns=HEADER)
            os.makedirs(os.path.dirname(PROG_PATH), exist_ok=True)
            df_save.to_csv(PROG_PATH, index=False, encoding="utf_8_sig")

            # GitHub同期（同期に失敗してもローカルのEXP・進捗は保持）
            success = github_sync_engine(PROG_PATH, mode="upload")
            _current_user = st.session_state.get("user", {})
            if any(x in str(_current_user.get("role", "")) for x in ["新人", "新採", "研修生"]):
                create_home_notifications("チェックリスト更新", f"{_current_user.get('name', '新人')}さんがチェックリストを更新しました",
                                          f"更新カテゴリ：{name}\n進捗：{perc}%", sender_id=u_id,
                                          sender_name=_current_user.get("name", ""), target_id=u_id,
                                          target_name=_current_user.get("name", ""))
            new_level, new_exp, _ = calculate_user_stats(u_id)

            if gained_exp > 0:
                st.session_state["home_exp_event"] = {
                    "gained_exp": int(gained_exp),
                    "old_level": int(old_level),
                    "new_level": int(new_level),
                    "source": "checklist"
                }

            if success:
                st.success("進捗を保存し、GitHubに同期しました！")
            else:
                st.warning("進捗とEXPはPCに保存しました（GitHub同期は未完了）。")

            # レベルアップ演出をすぐ表示するためホームへ移動
            st.session_state["page"] = "main"
            st.rerun()

        # 2. 戻るボタン
        if st.button("← 戻る", width="stretch", key="side_back_btn"):
            st.session_state['page'] = 'checklist'
            st.rerun()

        # 3. メインメニューへ
        if st.button("🏠 メインメニューへ", width="stretch", key="side_main_btn"):
            st.session_state['page'] = 'main'
            st.rerun()
# ==========================================
#　教育者画面
# ==========================================
def show_mentor_page():
    """教育者用コンソールのメインエントリポイント"""
    st.sidebar.markdown("### 🛠️ Mentor Console")

    # メニュー選択（ユーザー権限管理を独立した項目として保持）
    menu = st.sidebar.radio(
        "メニューを選択",
        [
            "👥 新人進捗ダッシュボード",
            "📊 全員比較マトリックス",
            "🗺️ 教育プログラム管理",
            "⚙️ マスターデータ管理",
            "👤 ユーザー権限管理"
        ],
        key="mentor_menu_v3"
    )

    st.sidebar.divider()
    if st.sidebar.button("🏠 メインメニューへ戻る", width="stretch"):
        # 画面を戻る際にモードをリセット
        st.session_state.master_mode = "list"
        st.session_state.page = "main"
        st.rerun()

    # 各画面の呼び出し
    if menu == "👥 新人進捗ダッシュボード":
        render_dashboard_view()
    elif menu == "📊 全員比較マトリックス":
        render_matrix_view()
    elif menu == "🗺️ 教育プログラム管理":
        show_training_educator()
    elif menu == "⚙️ マスターデータ管理":
        if st.session_state.get("master_mode") == "form":
            render_questions_form_editor()
        else:
            render_master_editor()
    elif menu == "👤 ユーザー権限管理":
        render_user_role_editor()
LEARNER_CATEGORY_CSV = os.path.join(SPREAD_DIR, "learner_categories.csv")
LEARNER_CATEGORY_OPTIONS = ["新卒", "中途", "復帰"]


def _load_learner_categories():
    """新人区分を認証情報(login_data.csv)から分離して読み込む。"""
    if not os.path.exists(LEARNER_CATEGORY_CSV):
        return {}
    try:
        df = pd.read_csv(LEARNER_CATEGORY_CSV, encoding="utf_8_sig").fillna("")
        if not {"職員ID", "区分"}.issubset(df.columns):
            return {}
        return {
            str(row["職員ID"]): (str(row["区分"]) if str(row["区分"]) in LEARNER_CATEGORY_OPTIONS else "新卒")
            for _, row in df.iterrows()
        }
    except Exception as e:
        st.warning(f"新人区分データを読み込めませんでした: {e}")
        return {}


def _save_learner_categories(category_map):
    """新人区分を専用CSVへ保存し、利用可能な場合はGitHub同期する。"""
    os.makedirs(os.path.dirname(LEARNER_CATEGORY_CSV), exist_ok=True)
    rows = [{"職員ID": str(uid), "区分": category if category in LEARNER_CATEGORY_OPTIONS else "新卒"}
            for uid, category in category_map.items()]
    pd.DataFrame(rows, columns=["職員ID", "区分"]).to_csv(
        LEARNER_CATEGORY_CSV, index=False, encoding="utf_8_sig")
    try:
        if "github_sync_engine" in globals():
            github_sync_engine(LEARNER_CATEGORY_CSV, mode="upload")
    except Exception as e:
        st.warning(f"区分はローカル保存しましたが、GitHub同期に失敗しました: {e}")


def _is_learner_role(role):
    return bool(re.search(r"新人|新採|研修生", str(role or "")))


def _learner_category_label(category):
    category = category if category in LEARNER_CATEGORY_OPTIONS else "新卒"
    return "" if category == "新卒" else category


def render_user_role_editor():
    """👤 login_data.csv の role（役職）を編集し、GitHubへ同期する専用画面"""
    st.markdown("### 👤 ユーザー権限管理")

    # ログインデータのパス
    LOGIN_CSV = "assets/spread_data/login_data.csv"

    if not os.path.exists(LOGIN_CSV):
        st.error(f"ファイルが見つかりません: {LOGIN_CSV}")
        return

    # 1. データの読み込み
    try:
        df = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig")
    except Exception as e:
        st.error(f"データの読み込みに失敗しました: {e}")
        return

    st.info("以下のリストから役職を変更してください。保存するとGitHubへ即時同期されます。")

    # 2. データエディタでの編集
    # password列を None にして非表示にし、role以外を編集不可(disabled)に設定
    edited_df = st.data_editor(
        df,
        column_config={
            "id": st.column_config.TextColumn("ユーザーID", disabled=True),
            "name": st.column_config.TextColumn("名前", disabled=True),
            "password": None,  # パスワードは画面に出さない
            "role": st.column_config.SelectboxColumn(
                "役職 (role)",
                options=["管理者", "教育係", "新人薬剤師", "一般"],
                required=True,
                help="ユーザーの権限を選択してください"
            )
        },
        hide_index=True,
        width="stretch",
        key="user_role_editor_table_secure"
    )

    # 3. 保存と同期の実行エリア
    st.divider()
    col_save, col_cancel = st.columns([1, 1])

    with col_save:
        if st.button("💾 変更をローカルに保存", type="primary", width="stretch"):
            try:
                # --- ① ローカルCSVに上書き保存 ---
                # UI上で非表示にしている password 列もデータフレームには残っているので保持されます
                edited_df.to_csv(LOGIN_CSV, index=False, encoding="utf_8_sig")

                # login_data.csvには旧形式の平文パスワードが含まれるため、GitHubには送信しない。
                st.success("ユーザー権限をローカルに保存しました。認証名簿はセキュリティ移行が完了するまでGitHub同期しません。")

                # 自身の権限を変更した場合、現在のセッション情報も即時更新してメニューに反映させる
                current_user_id = st.session_state['user'].get('id')
                new_role_val = edited_df.loc[edited_df['id'].astype(str) == str(current_user_id), 'role'].values
                if len(new_role_val) > 0:
                    st.session_state['user']['role'] = new_role_val[0]

            except Exception as e:
                st.error(f"保存または同期中にエラーが発生しました: {e}")

    with col_cancel:
        if st.button("🔄 キャンセル（再読み込み）", width="stretch"):
            # 編集を破棄して最新のCSVデータを読み込み直す
            st.rerun()

    # 新人区分はパスワードを含むlogin_data.csvとは分離して管理する。
    st.divider()
    st.markdown("### 🎓 新人区分の管理")
    st.caption("新人区分は専用CSVに保存します。新卒は一覧画面では区分表示を省略します。")
    learner_rows = df[df["role"].astype(str).apply(_is_learner_role)].copy()
    if learner_rows.empty:
        st.info("新人薬剤師に該当するアカウントがありません。")
    else:
        category_map = _load_learner_categories()
        category_df = pd.DataFrame([
            {"職員ID": str(row["id"]), "氏名": str(row["name"]),
             "新人区分": category_map.get(str(row["id"]), "新卒")}
            for _, row in learner_rows.iterrows()
        ])
        edited_categories = st.data_editor(
            category_df,
            hide_index=True,
            width="stretch",
            disabled=["職員ID", "氏名"],
            column_config={
                "職員ID": st.column_config.TextColumn("職員ID"),
                "氏名": st.column_config.TextColumn("氏名"),
                "新人区分": st.column_config.SelectboxColumn(
                    "新人区分", options=LEARNER_CATEGORY_OPTIONS, required=True,
                    help="新卒・中途・復帰から選択してください"
                ),
            },
            key="learner_category_editor_v1",
        )
        if st.button("💾 新人区分を保存", type="primary", width="stretch", key="save_learner_categories"):
            new_map = {str(row["職員ID"]): str(row["新人区分"])
                       for _, row in edited_categories.iterrows()}
            _save_learner_categories(new_map)
            st.success("新人区分を保存しました。")
            st.rerun()

def render_dashboard_view():
    st.title("新人薬剤師 育成進捗一覧")

    if not os.path.exists(LOGIN_CSV) or not os.path.exists(TASK_CSV):
        st.error("マスターデータが見つかりません。")
        return

    df_users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
    newcomers = df_users[df_users["role"].astype(str).isin(["新人薬剤師", "新人"])].copy()
    if newcomers.empty:
        st.info("新人薬剤師の登録がありません。")
        return

    category_map = _load_learner_categories()
    newcomers["新人区分"] = newcomers["id"].astype(str).map(category_map).fillna("新卒")
    df_tasks_master = read_master_csv(TASK_CSV, encoding="utf_8_sig")

    # 区分による絞り込みと並び替え
    st.markdown("#### 🔎 表示条件")
    f1, f2, f3 = st.columns([1.2, 1.2, 1.4])
    with f1:
        category_filter = st.multiselect(
            "新人区分", LEARNER_CATEGORY_OPTIONS, default=LEARNER_CATEGORY_OPTIONS,
            key="dashboard_category_filter_v1"
        )
    with f2:
        sort_order = st.selectbox(
            "並び替え", ["区分順", "氏名順", "区分順（氏名逆順）"],
            key="dashboard_sort_order_v1"
        )
    with f3:
        sort_category = st.selectbox(
            "区分の並び順", ["新卒 → 中途 → 復帰", "中途 → 復帰 → 新卒", "復帰 → 中途 → 新卒"],
            key="dashboard_sort_category_v1"
        )

    newcomers = newcomers[newcomers["新人区分"].isin(category_filter)].copy()
    if newcomers.empty:
        st.warning("選択した区分に該当する新人はいません。")
        return
    category_orders = {
        "新卒 → 中途 → 復帰": ["新卒", "中途", "復帰"],
        "中途 → 復帰 → 新卒": ["中途", "復帰", "新卒"],
        "復帰 → 中途 → 新卒": ["復帰", "中途", "新卒"],
    }
    newcomers["_区分順"] = newcomers["新人区分"].map(
        {v: i for i, v in enumerate(category_orders[sort_category])}
    )
    if sort_order == "氏名順":
        newcomers = newcomers.sort_values("name", kind="stable")
    elif sort_order == "区分順（氏名逆順）":
        newcomers = newcomers.sort_values(["_区分順", "name"], ascending=[True, False], kind="stable")
    else:
        newcomers = newcomers.sort_values(["_区分順", "name"], kind="stable")

    summary_list = []
    for _, user in newcomers.iterrows():
        u_id = str(user["id"])
        p_path = os.path.join(USERS_DIR, u_id, "my_progress.csv")
        row_data = {
            "新人氏名": str(user["name"]),
            "新人区分": _learner_category_label(user["新人区分"]),
            "ID": u_id,
        }
        df_user_p = pd.read_csv(p_path, encoding="utf_8_sig") if os.path.exists(p_path) else pd.DataFrame(
            columns=["カテゴリ", "項目", "習得度"])
        for cat_name in ["調剤室業務", "注射室業務", "DI室", "製剤室", "ミキシング", "麻薬"]:
            m_sub = df_tasks_master[df_tasks_master["カテゴリ"] == cat_name]
            total_items = len(m_sub)
            if total_items > 0:
                user_sub = df_user_p[df_user_p["カテゴリ"] == cat_name] if "カテゴリ" in df_user_p.columns else pd.DataFrame(columns=["項目", "習得度"])
                merged = pd.merge(m_sub[["項目"]], user_sub[["項目", "習得度"]], on="項目", how="left")
                merged["習得度"] = pd.to_numeric(merged["習得度"], errors="coerce").fillna(1).astype(int)
                perc = int(((merged["習得度"].sum() - total_items) / (total_items * 4)) * 100)
                row_data[f"{cat_name} 進捗"] = max(0, min(100, perc))
            else:
                row_data[f"{cat_name} 進捗"] = 0
        summary_list.append(row_data)

    df_summary = pd.DataFrame(summary_list)
    display_df = df_summary.drop(columns=["ID"])
    st.caption(f"表示中：{len(display_df)}名　｜　新卒は区分欄を空欄で表示")
    st.dataframe(
        display_df,
        column_config={
            "調剤室業務 進捗": st.column_config.ProgressColumn("調剤室", format="%d%%", min_value=0, max_value=100),
            "注射室業務 進捗": st.column_config.ProgressColumn("注射室", format="%d%%", min_value=0, max_value=100),
            "DI室 進捗": st.column_config.ProgressColumn("DI室", format="%d%%", min_value=0, max_value=100),
            "製剤室 進捗": st.column_config.ProgressColumn("製剤室", format="%d%%", min_value=0, max_value=100),
            "ミキシング 進捗": st.column_config.ProgressColumn("ミキシング", format="%d%%", min_value=0, max_value=100),
            "麻薬 進捗": st.column_config.ProgressColumn("麻薬", format="%d%%", min_value=0, max_value=100),
        },
        hide_index=True, width="stretch"
    )

    st.divider()
    name_options = {f"{r['新人氏名']}（{r['ID']}）": r for _, r in df_summary.iterrows()}
    selected_label = st.selectbox("詳細を確認する新人を選択", list(name_options.keys()), key="dashboard_detail_select_v1")
    if st.button("👤 選択した新人の個別詳細を表示", width="stretch", key="dashboard_show_detail_v1"):
        st.session_state.target_user = name_options[selected_label].to_dict()
        st.session_state.show_detail = True

    if st.session_state.get("show_detail") and st.session_state.get("target_user"):
        render_individual_detail(st.session_state.target_user, df_tasks_master)

def render_individual_detail(user, df_tasks_master):
    u_id = str(user['ID'])
    user_path = os.path.join(USERS_DIR, u_id)

    # 外部マスターと個人ファイルのパス
    QUESTIONS_CSV = "assets/spread_data/questions.csv"
    RESULTS_CSV = os.path.join(user_path, "my_all_results.csv")
    DIARY_CSV = os.path.join(user_path, "diary.csv")
    PROGRESS_CSV = os.path.join(user_path, "my_progress.csv")
    TEST_RESULTS_CSV = os.path.join(user_path, "my_test_results.csv")

    t1, t2, t3, t4 = st.tabs(["📔 おまとめノート", "📋 チェックリスト", "📝 内規テスト成績", "⚖️ 内規問題履歴"])

    # --- T1: 日誌指導 ---
    with t1:
        if os.path.exists(DIARY_CSV):
            df_d = pd.read_csv(DIARY_CSV, encoding="utf_8_sig").fillna('')
            if not df_d.empty:
                # 文字列クレンジング
                df_d['日付'] = df_d['日付'].astype(str).str.strip()
                dates = sorted(df_d['日付'].unique().tolist(), reverse=True)
                sel_date = st.selectbox("記載日を選択", dates, key=f"d_sel_{u_id}")
                day = df_d[df_d['日付'] == sel_date].iloc[0]

                st.markdown("**【本人の記入内容】**")
                st.info(str(day['内容']).strip() if str(day['内容']).strip() != "" else "（未記入）")

                comment = st.text_area("✍ プリセプターからのコメント", value=str(day.get('コメント', '')).replace('nan', ''),
                                       key=f"cmt_{u_id}_{sel_date}")
                if st.button("コメントを保存", width='stretch'):
                    df_d.loc[df_d['日付'] == sel_date, 'コメント'] = comment
                    df_d.to_csv(DIARY_CSV, index=False, encoding="utf_8_sig")
                    if "github_sync_engine" in globals():
                        github_sync_engine(DIARY_CSV, mode="upload")
                    st.success("保存と同期が完了しました。")
        else:
            st.info("日誌データがありません。")

    # --- T2: 実務進捗 (マスター補完ロジック) ---
    with t2:
        df_user_p = pd.read_csv(PROGRESS_CSV, encoding="utf_8_sig") if os.path.exists(PROGRESS_CSV) else pd.DataFrame(
            columns=['カテゴリ', '項目', '習得度'])
        # 警告対策: mapを使用
        df_user_p = df_user_p.map(lambda x: x.strip() if isinstance(x, str) else x)

        c1, c2 = st.columns(2)
        # インデックスを2で割った余り（0か1）を使って、c1とc2を交互に選択する
        cols = [c1, c2]

        for i, cat in enumerate(["調剤室業務", "注射室業務", "DI室", "製剤室", "ミキシング", "麻薬"]):
            with cols[i % 2]:  # ← ここを修正
                st.markdown(f"**【{cat}】**")
                m_sub = df_tasks_master[df_tasks_master['カテゴリ'] == cat][['項目']]
                u_sub = df_user_p[df_user_p['カテゴリ'] == cat][['項目', '習得度']]
                # 未着手項目を1で補完
                display_df = pd.merge(m_sub, u_sub, on='項目', how='left').fillna(1)
                display_df['習得度'] = display_df['習得度'].astype(int)
                st.dataframe(display_df, hide_index=True, width="stretch")  # width='stretch' の警告対策も兼ねて修正

    # --- T3: テスト結果 ---
    with t3:
        if os.path.exists(TEST_RESULTS_CSV):
            st.dataframe(pd.read_csv(TEST_RESULTS_CSV, encoding="utf_8_sig"), hide_index=True, width='stretch')
        else:
            st.info("テスト履歴なし")

    # --- T4: 内規成績 (review関数のロジックを完全移植) ---
    with t4:
        if not os.path.exists(QUESTIONS_CSV):
            st.error("問題マスターが見つかりません。")
        else:
            # 1. マスターから「内規」だけを抽出
            df_q_rules = read_master_csv(QUESTIONS_CSV, encoding="utf_8_sig")
            df_q_rules = df_q_rules[df_q_rules["大項目"] == "内規"].copy()

            # 2. 個人の成績を辞書化 (最新の判定・回答を保持)
            stats = {}
            if os.path.exists(RESULTS_CSV):
                df_results = pd.read_csv(RESULTS_CSV, encoding="utf_8_sig").fillna('')
                for _, row in df_results.iterrows():
                    q_text = str(row.iloc[3]).strip()
                    stats[q_text] = {
                        "date": row.iloc[0],
                        "res": row.iloc[2],
                        "ans": row.iloc[4]
                    }

            # 3. マスター基準で表示用データを作成 (未回答も含める)
            display_data = []
            for _, row in df_q_rules.iterrows():
                q_txt = str(row["問題文"]).strip()
                h = stats.get(q_txt)

                display_data.append({
                    "最新回答日時": h["date"] if h else "-",
                    "小項目": row["小項目"],
                    "レベル": row["レベル"],
                    "問題文": q_txt,
                    "最新成績": h["res"] if h else "未回答",
                    "最新回答": h["ans"] if h else "-",
                    "解答": row["解答"],
                    "解説": row["解説"]
                })

            res_df = pd.DataFrame(display_data)

            # 4. 統計表示
            ans_count = len(res_df[res_df['最新成績'] != '未回答'])
            total_count = len(res_df)
            st.metric("内規既習率", f"{int(ans_count / total_count * 100) if total_count > 0 else 0}%",
                      f"{ans_count}/{total_count} 問")

            # 5. 成績フィルタ
            sel_res = st.selectbox("成績で絞り込み", ["すべて", "正解", "不正解", "未回答"], key=f"f_res_{u_id}")
            if sel_res != "すべて":
                res_df = res_df[res_df["最新成績"] == sel_res]

            # 6. メインテーブル (reviewページと同様)
            view_cols = ["最新回答日時", "小項目", "レベル", "問題文", "最新成績"]
            selected_event = st.dataframe(
                res_df[view_cols],
                width="stretch",
                height=350,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row"
            )

            # 7. 詳細プレビュー (reviewページのUIを継承)
            selected_rows = selected_event.selection.rows
            if selected_rows:
                st.divider()
                q_detail = res_df.iloc[selected_rows[0]]
                with st.container(border=True):
                    st.markdown(f"### 🔍 解答詳細プレビュー")
                    st.markdown(f"**【問題文】**\n{q_detail['問題文']}")

                    p_col1, p_col2, p_col3 = st.columns(3)
                    with p_col1:
                        st.write(f"🔹 **成績:** {q_detail['最新成績']}")
                    with p_col2:
                        st.write(f"👤 **本人の回答:** {q_detail['最新回答']}")
                    with p_col3:
                        st.write(f"📅 **最終回答日:** {q_detail['最新回答日時']}")

                    if q_detail['最新成績'] != "未回答":
                        st.success(f"**【模範解答】**\n{q_detail['解答']}")
                        st.info(f"**【解説】**\n{q_detail['解説']}")
                    else:
                        st.warning("この問題はまだ解答されていません。")

    if st.button("× 詳細を閉じる", width='stretch', key=f"close_individual_detail_{u_id}"):
        st.session_state.show_detail = False
        st.rerun()
def render_matrix_view():
    st.title("📊 全員比較マトリックス")

    if not os.path.exists(LOGIN_CSV) or not os.path.exists(TASK_CSV):
        st.error("マスターデータが見つかりません。")
        return

    df_users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
    newcomers = df_users[df_users["role"].astype(str).isin(["新人薬剤師", "新人"])].copy()
    if newcomers.empty:
        st.info("新人薬剤師の登録がありません。")
        return
    category_map = _load_learner_categories()
    newcomers["新人区分"] = newcomers["id"].astype(str).map(category_map).fillna("新卒")
    df_tasks = read_master_csv(TASK_CSV, encoding="utf_8_sig")

    selected_categories = st.multiselect(
        "区分で絞り込み", LEARNER_CATEGORY_OPTIONS, default=LEARNER_CATEGORY_OPTIONS,
        key="matrix_category_filter_v1"
    )
    filtered_newcomers = newcomers[newcomers["新人区分"].isin(selected_categories)].copy()
    filtered_newcomers = filtered_newcomers.sort_values(["新人区分", "name"], kind="stable")
    learner_labels = {
        f"{row['name']}（{row['id']}）" + (f"｜{row['新人区分']}" if row['新人区分'] != "新卒" else ""): str(row['id'])
        for _, row in filtered_newcomers.iterrows()
    }
    selected_labels = st.multiselect(
        "表示する新人を選択", list(learner_labels.keys()), default=list(learner_labels.keys()),
        key="matrix_learner_select_v1"
    )
    selected_ids = {learner_labels[label] for label in selected_labels}
    if not selected_ids:
        st.warning("表示対象を選択してください。")
        return
    selected_users = filtered_newcomers[filtered_newcomers["id"].astype(str).isin(selected_ids)]
    selected_names = [f"{r['name']}（{r['id']}）" for _, r in selected_users.iterrows()]

    # 全員分のスコアを辞書に格納 (読み込み回数を減らす)
    all_scores = {}
    for _, user in selected_users.iterrows():
        display_name = f"{user['name']}（{user['id']}）"
        if str(user['id']) not in selected_ids: continue
        p_path = f"assets/users/{user['id']}/my_progress.csv"
        if os.path.exists(p_path):
            try:
                df_p = pd.read_csv(p_path, encoding="utf_8_sig")
                # 文字列クレンジング
                df_p = df_p.map(lambda x: x.strip() if isinstance(x, str) else x)
                all_scores[display_name] = dict(zip(df_p['項目'], df_p['習得度']))
            except Exception:
                all_scores[display_name] = {}
        else:
            all_scores[display_name] = {}

    def get_score(item_name, user_name):
        v = all_scores.get(user_name, {}).get(item_name, 1)  # デフォルトは習得度1
        v_str = str(v)
        return v_str.count("★") if "★" in v_str else (int(v_str) if v_str.isdigit() else 1)

    # 業務カテゴリごとに分割表示
    categories = ["調剤室業務", "注射室業務", "DI室", "製剤室", "ミキシング", "麻薬"]
    matrix_dfs = {}

    for cat in categories:
        st.subheader(f"📍 {cat}")
        # カテゴリでフィルタリング
        df_cat = df_tasks[df_tasks['カテゴリ'] == cat].copy()

        if df_cat.empty:
            st.info(f"{cat}の項目は定義されていません。")
            continue

        # 各ユーザーの列を追加
        for name in selected_names:
            df_cat[name] = df_cat['項目'].apply(lambda x: get_score(x, name))

        # 画面表示 (1～5の数値で表示される)
        st.dataframe(df_cat, width='stretch', hide_index=True)
        matrix_dfs[cat] = df_cat

    st.divider()

    # Excelダウンロード (複数シート対応)
    if matrix_dfs:
        try:
            output = io.BytesIO()
            with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
                for cat, df_to_save in matrix_dfs.items():
                    # シート名に不適切な文字を除去して保存
                    sheet_name = cat[:31]
                    df_to_save.to_excel(writer, index=False, sheet_name=sheet_name)

                # スタイル調整（オプション：1番目のシートを選択状態に）
                writer.book.worksheets()[0].activate()

            st.download_button(
                label="📗 Excelレポートをダウンロード (全部門)",
                data=output.getvalue(),
                file_name=f"進捗比較マトリックス_{datetime.datetime.now().strftime('%Y%m%d')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                width='stretch'
            )
        except Exception as e:
            st.error(f"Excel作成エラー: {e}")


def render_master_editor():
    st.title("🛠️ マスターデータ管理GUI")

    MASTER_FILES = {
        "📖 問題マスター (questions.csv)": "assets/spread_data/questions.csv",
        "📋 実務項目 (task_list.csv)": "assets/spread_data/task_list.csv",
        "要指導・症例 (regimen_cases.csv)": "assets/spread_data/regimen_cases.csv",
        "要指導・鑑別 (kanbetsu_cases.csv)": "assets/spread_data/kanbetsu_cases.csv"
    }

    selected_label = st.selectbox("管理するデータを選択してください", list(MASTER_FILES.keys()))
    file_path = MASTER_FILES[selected_label]

    # 【重要】問題マスターの場合のみ、専用フォームへの切替ボタンを出す
    if "questions.csv" in file_path:
        with st.container(border=True):
            st.markdown("##### 📝 問題の作成・編集を効率化しませんか？")
            st.caption("大項目・小項目での絞り込みや、長文の解説入力がしやすい専用画面に切り替えます。")
            if st.button("🚀 問題作成・編集専用フォームを起動", width="stretch", type="primary"):
                st.session_state.master_mode = "form"
                st.rerun()
        st.divider()

    try:
        df = pd.read_csv(file_path, encoding="utf_8_sig").fillna('')

        # ★ 問題マスターの場合、添削状況の確認・編集をしやすくするための処理
        column_config = None
        column_order = None

        if "questions.csv" in file_path:
            # 添削関連の列が無い場合は追加して補完
            for col in ["添削ステータス", "添削者", "作成者", "作成日", "修正者", "修正日"]:
                if col not in df.columns:
                    df[col] = ""

            # 未入力のステータスは「未添削」で補完
            df["添削ステータス"] = df["添削ステータス"].apply(
                lambda x: x if x in ["未添削", "添削中", "添削完了"] else "未添削")

            # --- 小項目ごとの進捗集計テーブル（作成人数含む）の作成・表示 ---
            st.markdown("##### 📊 小項目別の添削進捗状況・作成者数")

            # 1. 添削ステータスごとのクロス集計（大項目・小項目軸）
            status_df = pd.crosstab(
                [df["大項目"].replace("", "未設定"), df["小項目"].replace("", "未設定")],
                df["添削ステータス"]
            )

            # 必要なステータス列を確保
            for status in ["未添削", "添削中", "添削完了"]:
                if status not in status_df.columns:
                    status_df[status] = 0

            # 2. 小項目ごとのユニーク作成者数を計算
            creator_counts = (
                df.groupby([df["大項目"].replace("", "未設定"), df["小項目"].replace("", "未設定")])["作成者"]
                .apply(lambda x: len(set([c for c in x if c != ""])))
                .reset_index(name="作成者人数")
                .set_index(["大項目", "小項目"])
            )

            # 集計テーブルの結合
            summary_table = status_df[["未添削", "添削中", "添削完了"]].join(creator_counts)
            summary_table["合計問題数"] = summary_table["未添削"] + summary_table["添削中"] + summary_table["添削完了"]

            # 列順の調整
            summary_table = summary_table[["未添削", "添削中", "添削完了", "合計問題数", "作成者人数"]]

            # 表の表示
            st.dataframe(
                summary_table,
                width="stretch",
                column_config={
                    "未添削": st.column_config.NumberColumn("🔴 未添削", format="%d 件"),
                    "添削中": st.column_config.NumberColumn("🟡 添削中", format="%d 件"),
                    "添削完了": st.column_config.NumberColumn("🟢 添削完了", format="%d 件"),
                    "合計問題数": st.column_config.NumberColumn("合計問題数", format="%d 件"),
                    "作成者人数": st.column_config.NumberColumn("👥 作成者数", format="%d 人"),
                }
            )

            # --- エディタの設定（ドロップダウン化 & 列順調整） ---
            column_config = {
                "添削ステータス": st.column_config.SelectboxColumn(
                    "添削ステータス",
                    help="添削の進捗状況を選択してください",
                    options=["未添削", "添削中", "添削完了"],
                    required=True,
                    width="small"
                ),
                "添削者": st.column_config.TextColumn("添削者", width="small"),
                "作成者": st.column_config.TextColumn("作成者", width="small"),
                "問題文": st.column_config.TextColumn("問題文", width="large"),
                "解説": st.column_config.TextColumn("解説", width="medium"),
            }

            # 主要な項目（ステータス、カテゴリ、作成者など）が左側に並ぶように順序を規定
            desired_order = ["添削ステータス", "添削者", "大項目", "小項目", "作成者", "問題文", "形式", "レベル",
                             "解答", "解説", "資料タイトル", "作成日", "修正者", "修正日"]
            # 実際のDFにある列のみで構成（想定外の列があっても末尾に保持）
            existing_cols = [c for c in desired_order if c in df.columns]
            other_cols = [c for c in df.columns if c not in existing_cols]
            column_order = existing_cols + other_cols

        st.subheader(f"{selected_label} の一括編集")

        edited_df = st.data_editor(
            df,
            width="stretch",
            num_rows="dynamic",
            hide_index=False,
            key=f"editor_{selected_label}",
            height=500,
            column_config=column_config,
            column_order=column_order
        )

        if st.button("💾 変更を確定して保存", type="secondary"):
            edited_df.to_csv(file_path, index=False, encoding="utf_8_sig")
            if "github_sync_engine" in globals():
                github_sync_engine(file_path, mode="upload")
            st.success("保存完了！")
            st.balloons()
    except Exception as e:
        st.error(f"読み込みエラー: {e}")


def render_questions_form_editor():
    st.title("📝 問題マスター：作成・修正コンソール")

    # セッション状態のリセット用
    if "edit_target_index" not in st.session_state:
        st.session_state.edit_target_index = None

    # 戻るボタン
    if st.button("⬅️ マスター管理一覧へ戻る"):
        st.session_state.master_mode = "list"
        st.session_state.edit_target_index = None
        st.rerun()

    # パス設定
    QUESTIONS_CSV = "assets/spread_data/questions.csv"
    LIB_CSV = "assets/spread_data/integrated_materials.csv"
    LIB_STORAGE_DIR = "assets/drive_data/materials"

    # データ読み込み
    if os.path.exists(QUESTIONS_CSV):
        df_q = read_master_csv(QUESTIONS_CSV, encoding="utf_8_sig").fillna("")
    else:
        df_q = pd.DataFrame(
            columns=["大項目", "小項目", "形式", "レベル", "問題文", "解答", "解説", "資料タイトル", "作成者"])

    # 必要な列の自動補完（添削関連列の追加）
    for col in ["作成日", "修正者", "修正日", "添削ステータス", "添削者"]:
        if col not in df_q.columns:
            df_q[col] = ""

    # カテゴリー定義（共通利用）
    sub_categories = {
        "内規": ["調剤室業務", "注射室業務", "ミキシング"],
        "薬剤と疾患": ["精神神経・筋疾患", "骨・関節疾患", "免疫疾患", "心臓・血管系疾患", "腎・泌泌器疾患",
                       "産科婦人科疾患", "呼吸器疾患", "消化器疾患", "血液及び造血器疾患",
                       "感覚器疾患", "内分泌・代謝疾患", "皮膚疾患", "感染症", "悪性腫瘍", "その他"],
        "チーム": ["感染", "栄養", "緩和"],
        "その他": ["その他"]
    }

    # --- 0. モード選択と既存データの読み込み ---
    with st.container(border=True):
        mode = st.radio("作業モード", ["🆕 新規作成", "✏️ 既存問題の修正"], horizontal=True)

        target_row = None
        if mode == "✏️ 既存問題の修正":
            st.markdown("##### 🔍 修正対象問題の絞り込み")
            # 🔍 絞り込みフィルター（4列構成）
            c_s1, c_s2, c_s3, c_s4 = st.columns(4)
            with c_s1:
                search_maj = st.selectbox("大項目", ["すべて"] + list(sub_categories.keys()), key="edit_search_maj")
            with c_s2:
                search_min_opts = ["すべて"] + sub_categories.get(search_maj, []) if search_maj != "すべて" else [
                    "すべて"]
                search_min = st.selectbox("小項目", search_min_opts, key="edit_search_min")
            with c_s3:
                # 作成者フィルター
                creators = ["すべて"] + sorted([c for c in df_q["作成者"].unique().tolist() if c])
                search_creator = st.selectbox("作成者", creators, key="edit_search_creator")
            with c_s4:
                # 添削ステータスフィルター
                search_status = st.selectbox("添削状況", ["すべて", "未添削", "添削中", "添削完了"],
                                             key="edit_search_status")

            # フィルタリング実行
            filtered_df = df_q.copy()
            if search_maj != "すべて":
                filtered_df = filtered_df[filtered_df["大項目"] == search_maj]
            if search_min != "すべて":
                filtered_df = filtered_df[filtered_df["小項目"] == search_min]
            if search_creator != "すべて":
                filtered_df = filtered_df[filtered_df["作成者"] == search_creator]
            if search_status != "すべて":
                if search_status == "未添削":
                    filtered_df = filtered_df[
                        (filtered_df["添削ステータス"] == "未添削") | (filtered_df["添削ステータス"] == "")]
                else:
                    filtered_df = filtered_df[filtered_df["添削ステータス"] == search_status]

            # 選択肢用ラベルの作成 (例: [添削完了] (山田) 問題文...)
            if not filtered_df.empty:
                display_options = {}
                for idx, row in filtered_df.iterrows():
                    status_str = row['添削ステータス'] if row['添削ステータス'] else "未添削"
                    creator_str = f"({row['作成者']})" if row['作成者'] else ""
                    label = f"[{status_str}] {creator_str} {row['問題文'][:35]}..."
                    display_options[label] = idx

                selected_label = st.selectbox("修正・添削する問題を選択してください", list(display_options.keys()),
                                              key="edit_select_q_label")

                if selected_label:
                    target_idx = display_options[selected_label]
                    target_row = df_q.loc[target_idx]
                    st.session_state.edit_target_index = target_idx
                    st.info(f"💡 選択中の問題: {target_row['問題文']}")
            else:
                st.warning("該当する問題が見つかりません。検索条件を変更してください。")

    # --- 1. 基本設定 ---
    with st.container(border=True):
        st.markdown("##### 1. カテゴリー・形式・レベル設定")
        c1, c2, c3, c4 = st.columns(4)

        def get_val(key, default):
            return target_row[key] if target_row is not None and key in target_row else default

        with c1:
            major = st.selectbox("親カテゴリー", list(sub_categories.keys()),
                                 index=list(sub_categories.keys()).index(get_val("大項目", "内規")) if get_val("大項目",
                                                                                                               "内規") in sub_categories else 0)
        with c2:
            current_subs = sub_categories.get(major, ["その他"])
            minor = st.selectbox("小カテゴリー", current_subs,
                                 index=current_subs.index(get_val("小項目", "")) if get_val("小項目",
                                                                                            "") in current_subs else 0)
        with c3:
            q_types = ["〇×問題", "4択問題 (単一選択)", "4択問題 (複数選択可)", "記述問題"]
            q_type = st.selectbox("問題形式", q_types,
                                  index=q_types.index(get_val("形式", "〇×問題")) if get_val("形式",
                                                                                            "〇×問題") in q_types else 0)
        with c4:
            level = st.select_slider("難易度レベル", options=["★", "★★", "★★★", "★★★★"], value=get_val("レベル", "★"))

    # --- 2. 問題・解答 ---
    with st.container(border=True):
        st.markdown("##### 2. 問題文と解答")
        question_text = st.text_area("問題文を入力してください", value=get_val("問題文", ""), height=100)

        raw_ans = get_val("解答", "")
        answer_data = ""

        if q_type == "〇×問題":
            ans_val = st.radio("正解を選択", ["〇", "×"], index=0 if raw_ans != "×" else 1, horizontal=True)
            answer_data = ans_val
        elif "4択問題" in q_type:
            cols = st.columns(2)
            choices = ["", "", "", ""]
            correct_indices = []
            if "|" in raw_ans:
                parts = raw_ans.split("|")
                correct_indices = parts[0].split(",")
                choices = (parts[1:] + ["", "", "", ""])[:4]

            final_choices, final_corrects = [], []
            for i in range(4):
                with cols[i % 2]:
                    is_correct = st.checkbox(f"正解設定 {i + 1}", value=str(i + 1) in correct_indices,
                                             key=f"ans_chk_{i}")
                    choice_text = st.text_input(f"選択肢 {i + 1}", value=choices[i], key=f"choice_{i}")
                    final_choices.append(choice_text)
                    if is_correct: final_corrects.append(str(i + 1))
            answer_data = f"{','.join(final_corrects)}|{'|'.join(final_choices)}"
        else:
            answer_data = st.text_input("正解（模範解答）を入力", value=raw_ans)

    # --- 3. 解説・資料連携 ---
    with st.container(border=True):
        st.markdown("##### 3. 解説と参考資料")
        explanation = st.text_area("解説文", value=get_val("解説", ""), height=150)

        st.divider()
        ref_mode = st.radio("資料設定方法", ["既存のライブラリから選択", "新しく資料を登録", "資料なし"],
                            horizontal=True)

        final_ref_title = get_val("資料タイトル", "")
        final_file_name = ""

        if ref_mode == "既存のライブラリから選択":
            if os.path.exists(LIB_CSV):
                df_lib = read_master_csv(LIB_CSV, encoding="utf_8_sig").fillna("")

                st.info("💡 初期設定で現在の小カテゴリが選択されています。必要に応じて変更してください。")
                col_lib_f1, col_lib_f2 = st.columns(2)
                with col_lib_f1:
                    lib_p_filter = st.selectbox("資料：大カテゴリで絞り込み", ["すべて"] + list(sub_categories.keys()),
                                                index=list(sub_categories.keys()).index(
                                                    major) + 1 if major in sub_categories else 0,
                                                key="lib_filter_maj")
                with col_lib_f2:
                    lib_min_opts = ["すべて"] + sub_categories.get(lib_p_filter, []) if lib_p_filter != "すべて" else [
                        "すべて"]
                    initial_idx = lib_min_opts.index(minor) if minor in lib_min_opts else 0
                    lib_c_filter = st.selectbox("資料：小カテゴリで絞り込み", lib_min_opts, index=initial_idx,
                                                key="lib_filter_min")

                temp_lib = df_lib.copy()
                if lib_p_filter != "すべて":
                    temp_lib = temp_lib[temp_lib["大カテゴリー"] == lib_p_filter]
                if lib_c_filter != "すべて":
                    temp_lib = temp_lib[temp_lib["小カテゴリー"] == lib_c_filter]

                if not temp_lib.empty:
                    selected_display = st.selectbox("資料を選択", temp_lib["タイトル"].tolist(), key="lib_select_final")
                    lib_row = temp_lib[temp_lib["タイトル"] == selected_display].iloc[0]
                    final_ref_title = lib_row["タイトル"]
                else:
                    st.warning("条件に一致する資料が見つかりません。")
            else:
                st.error("資料ライブラリ(CSV)が見つかりません。")

        elif ref_mode == "新しく資料を登録":
            c_r1, c_r2 = st.columns(2)
            with c_r1:
                final_ref_title = st.text_input("資料タイトル")
            with c_r2:
                new_ref_type = st.radio("形式", ["FILE", "URL"], horizontal=True)

            if new_ref_type == "FILE":
                new_file = st.file_uploader("ファイルをアップロード", type=["pdf", "pptx", "docx"])
                if new_file: final_file_name = new_file.name
            else:
                final_url = st.text_input("参照URLを入力")

            ref_detail = st.text_area("資料の説明（ライブラリ用）", height=70)

    # --- 4. 添削・確認ステータス管理 ---
    with st.container(border=True):
        st.markdown("##### 4. 添削・確認ステータス")

        c_status1, c_status2 = st.columns(2)

        # 既存のステータスを取得（無ければ未添削）
        current_review_status = get_val("添削ステータス", "未添削")
        if not current_review_status:
            current_review_status = "未添削"

        status_options = ["未添削", "添削中", "添削完了"]

        with c_status1:
            review_status = st.radio(
                "添削状況",
                status_options,
                index=status_options.index(current_review_status) if current_review_status in status_options else 0,
                horizontal=True
            )

        with c_status2:
            existing_reviewer = get_val("添削者", "")
            st.caption(f"現在の添削者: **{existing_reviewer if existing_reviewer else 'なし'}**")
            st.caption("※ステータスを変更して保存すると、ログイン中のユーザーが「添削者」として自動記録されます。")

    # --- 5. 登録・上書き実行 ---
    st.divider()
    btn_label = "💾 修正内容・添削状況を保存（上書き）" if mode == "✏️ 既存問題の修正" else "🚀 新規問題を登録"

    if st.button(btn_label, type="primary", width="stretch"):
        if not question_text:
            st.error("問題文は必須です。")
        elif ref_mode == "新しく資料を登録" and not final_url:
            st.error("URLを入力してください。")
        else:
            try:
                # 現在の時刻とユーザー名を取得
                current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                current_user = st.session_state.user.get('name', 'admin')

                # --- A. 資料ライブラリへの追加 (URL登録のみ) ---
                if ref_mode == "新しく資料を登録" and final_ref_title:
                    df_lib_all = read_master_csv(LIB_CSV, encoding="utf_8_sig") if os.path.exists(
                        LIB_CSV) else pd.DataFrame(
                        columns=["大カテゴリー", "小カテゴリー", "タイトル", "タイプ", "ファイル名", "URL", "登録者",
                                 "登録日"])

                    new_lib_row = {
                        "大カテゴリー": major,
                        "小カテゴリー": minor,
                        "タイトル": final_ref_title,
                        "タイプ": "URL",
                        "ファイル名": "",
                        "URL": final_url if 'final_url' in locals() else "",
                        "登録者": current_user,
                        "登録日": current_time
                    }
                    df_lib_all = pd.concat([df_lib_all, pd.DataFrame([new_lib_row])], ignore_index=True)
                    df_lib_all.to_csv(LIB_CSV, index=False, encoding="utf_8_sig")

                # --- B. 問題データの登録・更新 ---
                if mode == "✏️ 既存問題の修正":
                    target_idx = st.session_state.edit_target_index

                    # すでに登録済みの情報を取得・保持
                    existing_creator = df_q.iloc[target_idx].get("作成者", current_user)
                    existing_created_date = df_q.iloc[target_idx].get("作成日", current_time)

                    if pd.isna(existing_creator) or existing_creator == "":
                        existing_creator = current_user
                    if pd.isna(existing_created_date) or existing_created_date == "":
                        existing_created_date = current_time

                    # 添削者情報の更新判定
                    reviewer = df_q.iloc[target_idx].get("添削者", "")
                    if review_status in ["添削中", "添削完了"]:
                        reviewer = current_user  # 添削した人をセット

                    new_data = {
                        "大項目": major, "小項目": minor, "形式": q_type, "レベル": level,
                        "問題文": question_text, "解答": answer_data, "解説": explanation,
                        "資料タイトル": final_ref_title,
                        "作成者": existing_creator,
                        "作成日": existing_created_date,
                        "修正者": current_user,
                        "修正日": current_time,
                        "添削ステータス": review_status,
                        "添削者": reviewer
                    }
                    df_q.iloc[target_idx] = new_data
                else:
                    # 新規登録時
                    reviewer = current_user if review_status in ["添削中", "添削完了"] else ""

                    new_data = {
                        "大項目": major, "小項目": minor, "形式": q_type, "レベル": level,
                        "問題文": question_text, "解答": answer_data, "解説": explanation,
                        "資料タイトル": final_ref_title,
                        "作成者": current_user,
                        "作成日": current_time,
                        "修正者": "",
                        "修正日": "",
                        "添削ステータス": review_status,
                        "添削者": reviewer
                    }
                    df_q = pd.concat([df_q, pd.DataFrame([new_data])], ignore_index=True)

                df_q.to_csv(QUESTIONS_CSV, index=False, encoding="utf_8_sig")

                # --- C. 同期処理 ---
                if "github_sync_engine" in globals():
                    github_sync_engine(QUESTIONS_CSV, mode="upload")
                    if ref_mode == "新しく資料を登録":
                        github_sync_engine(LIB_CSV, mode="upload")

                st.success("✅ 保存および添削ステータスの更新が完了しました。")
                st.balloons()
                time.sleep(1)

                st.session_state.master_mode = "list"
                st.rerun()

            except Exception as e:
                st.error(f"エラーが発生しました: {e}")
# ==========================================
#　クイズ関連
# ==========================================
def show_quiz_page():
    # ゲストフラグを取得（mainで初期化されている前提）
    is_guest = st.session_state.get('is_guest', False)

    # --- サイドバーのデザイン調整 ---
    with st.sidebar:
        st.markdown("### 📋 Main Menu")

        # 1. 初期メニューの決定（ゲストはクイズ一択）
        if 'active_menu' not in st.session_state:
            st.session_state.active_menu = "💊 薬剤と疾患" if is_guest else "⚖ 内規"

        # 2. メニューボタンの配置（ゲストはクイズボタンのみ表示）

        # --- A. 【職員のみ】内規ボタン ---
        if not is_guest:
            if st.button("⚖  薬局内規マニュアル", width='stretch',
                         type="primary" if st.session_state.active_menu == "⚖ 内規" else "secondary"):
                st.session_state.active_menu = "⚖ 内規"
                st.rerun()

        # --- B. 【共通】薬剤・疾患クイズ ---
        if st.button("💊  薬剤・疾患クイズ", width='stretch',
                     type="primary" if st.session_state.active_menu == "💊 薬剤と疾患" else "secondary"):
            st.session_state.active_menu = "💊 薬剤と疾患"
            st.rerun()

        # --- C. 【職員のみ】学習履歴ボタン ---
        if not is_guest:
            if st.button("📊  学習履歴・復習", width='stretch',
                         type="primary" if st.session_state.active_menu == "📊 復習" else "secondary"):
                st.session_state.active_menu = "📊 復習"
                st.rerun()

        st.divider()
        st.caption("Pharmacy Learning System v1.2")

    # --- メインコンテンツの表示 ---
    menu = st.session_state.active_menu

    # カテゴリー定義
    sub_categories = {
        "内規": ["調剤室業務", "注射室業務","ミキシング"],
        "薬剤と疾患": ["精神神経・筋疾患", "骨・関節疾患", "免疫疾患", "心臓・血管系疾患", "腎・泌尿器疾患",
                  "産科婦人科疾患", "呼吸器疾患", "消化器疾患", "血液及び造血器疾患",
                  "感覚器疾患", "内分泌・代謝疾患", "皮膚疾患", "感染症", "悪性腫瘍", "その他"]
    }

    # --- 分岐処理（ゲストによるガード付き） ---

    # 1. 内規（ゲストは弾く）
    if menu == "⚖ 内規":
        if is_guest:
            st.error("ゲストモードでは内規マニュアルは閲覧できません。")
            st.session_state.active_menu = "💊 薬剤と疾患"  # 強制戻し
        else:
            display_category_cards("内規", sub_categories["内規"])

    # 2. クイズ（共通）
    elif menu == "💊 薬剤と疾患":
        display_category_cards("薬剤と疾患", sub_categories["薬剤と疾患"])

    # 3. 復習（ゲストは弾く）
    elif menu == "📊 復習":
        if is_guest:
            st.error("ゲストモードでは履歴機能は利用できません。")
            st.session_state.active_menu = "💊 薬剤と疾患"  # 強制戻し
        else:
            st.markdown("### 📊 復習・統計")
            show_review_page()
def display_category_cards(main_cat, subs):
    """カテゴリー内のカード表示ロジック"""
    st.markdown(f"## {main_cat}")

    if main_cat == "内規":
        st.write("各業務の規定と手順を学習します。")
        for name in subs:
            with st.container(border=True):
                col1, col2 = st.columns([2, 3])
                with col1:
                    st.markdown(f"#### {name}")
                with col2:
                    c1, c2 = st.columns(2)
                    if c1.button("✍ 練習", key=f"prac_{name}", width="stretch"):
                        run_quiz(name, mode="normal")
                    if c2.button("🚀 テスト", key=f"test_{name}", width="stretch"):
                        open_test_settings(name)
    else:
        # 薬剤と疾患：グリッドと総合問題
        with st.container(border=True):
            st.markdown("#### 全範囲からランダムに挑戦")
            if st.button(f"🔥 {main_cat} 総合テストを開始", type="primary", width="stretch"):
                run_quiz(main_cat, mode="normal")

        st.write("分野別に学習する：")
        cols = st.columns(3)
        for i, name in enumerate(subs):
            with cols[i % 3]:
                # カードのようなデザインにするために border=True を使用
                with st.container(border=True):
                    st.write(f"**{name}**")
                    if st.button("開始", key=f"cat_{name}", width="stretch"):
                        run_quiz(name, mode="normal")
def run_quiz(category, mode="normal"):
    """
    クイズを開始するためのセッション状態をセットアップする関数
    """
    st.session_state.quiz_started = True
    st.session_state.quiz_finished = False
    st.session_state.questions = []
    st.session_state.current_index = 0
    st.session_state.correct_count = 0
    st.session_state.test_target = category
    st.session_state.quiz_mode = mode
    # 記述問題などの一時的な状態もリセット
    st.session_state.show_feedback = False
    st.session_state.show_self_check = False
    st.session_state.test_recorded = False
    st.rerun()
@st.dialog("🚀 テスト設定")
def show_test_settings_dialog(category_name):
    st.write(f"**カテゴリー:** {category_name}")
    st.write("合格を目指して頑張りましょう！")

    # 設定項目
    num_q = st.slider("問題数", 5, 20, 10)
    pass_score = st.slider("合格ライン (%)", 50, 100, 80)

    st.divider()

    if st.button("テスト開始！", type="primary", width="stretch"):
        # テスト用の設定をセッションに格納
        st.session_state.quiz_mode = "test"
        st.session_state.test_target = category_name
        st.session_state.num_questions = num_q
        st.session_state.pass_line = pass_score

        # クイズ開始フラグを立てる
        st.session_state.quiz_started = True
        st.session_state.questions = []
        st.session_state.current_index = 0
        st.session_state.correct_count = 0
        st.session_state.quiz_finished = False
        st.session_state.show_feedback = False
        st.session_state.show_self_check = False
        st.session_state.test_recorded = False

        # 画面をリロードして engine を起動
        st.rerun()
def open_test_settings(name):
    """ボタンが押された時にダイアログを開く"""
    show_test_settings_dialog(name)
def save_test_result(category, total, correct, rate, pass_line):
    """テストの最終結果を保存し、GitHubに同期する"""
    u_id = st.session_state['user'].get('id', 'guest')
    path = f"assets/users/{u_id}/my_test_results.csv"

    # フォルダ作成
    os.makedirs(os.path.dirname(path), exist_ok=True)

    is_passed = "合格" if rate >= pass_line else "不合格"
    file_exists = os.path.exists(path)

    # 1. ローカルCSVへ書き込み
    try:
        with open(path, "a", encoding="utf_8_sig", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(["日時", "カテゴリー", "正解数", "全問題数", "正答率", "合格ライン", "判定"])

            # datetime.datetime.now() のエラーを防ぐため安全に呼び出し
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

            writer.writerow([
                now_str,
                category,
                correct,
                total,
                f"{rate}%",
                f"{pass_line}%",
                is_passed
            ])

        # 2. GitHubへ同期（アップロード）
        with st.spinner("テスト結果をクラウドに同期中..."):
            success = github_sync_engine(path, mode="upload")

        if success:
            st.toast(f"✅ クラウド同期完了: {is_passed}")
        else:
            st.warning("⚠️ ローカルに保存しましたが、クラウド同期に失敗しました。")

    except Exception as e:
        st.error(f"保存エラー: {e}")

    print(f"✅ テスト結果を保存しました: {is_passed} ({rate}%)")
def show_quiz_engine():
    """クイズの進行管理（表示・判定・リザルトへの振り分け）"""
    # 状態の取得
    started = st.session_state.get('quiz_started', False)
    finished = st.session_state.get('quiz_finished', False)
    q_list = st.session_state.get('questions', [])
    idx = st.session_state.get('current_index', 0)

    # 1. そもそも問題がない、または未開始ならセットアップへ
    if not started or not q_list:
        print("[DEBUG] 🚩 問題が空のためセットアップを呼び出します")
        setup_quiz_data()
        return

    # 2. 終了フラグが立っている、または全問解き終わっていたらリザルトへ
    if finished or idx >= len(q_list):
        print(f"[DEBUG] 🏁 終了判定: finished={finished}, idx={idx}")
        # インデックスが超えていたら終了フラグを強制的に立てる
        st.session_state.quiz_finished = True
        show_result_screen()
        return

    # 3. 通常のクイズ表示
    print(f"[DEBUG] --- Question {idx + 1} / {len(q_list)} 表示中 ---")

    q = q_list[idx]

    # UI表示部分
    col_header1, col_header2 = st.columns([3, 1])
    col_header1.markdown(f"### ❓ Question {idx + 1} / {len(q_list)}")
    if col_header2.button("✕ 中断", key=f"quit_{idx}"):  # indexをkeyに含めて重複エラー防止
        quit_quiz()

    st.progress(idx / len(q_list))

    with st.container(border=True):
        st.caption(f"カテゴリー: {q[0]} > {q[1]} | 難易度: {q[3]}")
        st.markdown(f"#### {q[4]}")

    st.write("")
    # 回答用UIの呼び出し
    display_answer_ui(q)
def get_question_priorities(u_id):
    """問題ごとの累積正答率と最終出題日時を集計する。

    未出題は別枠で最優先。その後は正答率が低い順、同率なら
    最終出題日時が古い順（日時不明は最も古い扱い）で優先する。
    """
    history_path = f"assets/users/{u_id}/my_all_results.csv"
    stats = {}
    if not os.path.exists(history_path):
        return stats

    try:
        with open(history_path, mode="r", encoding="utf_8_sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                q_text = str(row.get("問題文", "")).strip()
                if not q_text:
                    continue
                item = stats.setdefault(q_text, {"attempts": 0, "correct": 0, "last_attempt": None})
                item["attempts"] += 1
                if str(row.get("判定", "")).strip() == "正解":
                    item["correct"] += 1
                raw_date = str(row.get("日時", "")).strip()
                parsed = None
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
                    try:
                        parsed = datetime.datetime.strptime(raw_date, fmt)
                        break
                    except (TypeError, ValueError):
                        pass
                if parsed and (item["last_attempt"] is None or parsed > item["last_attempt"]):
                    item["last_attempt"] = parsed
    except Exception as e:
        print(f"履歴読み込みエラー: {e}")
    return stats


def get_question_exp(q, is_correct):
    """既存の難易度別EXPルールで、今回の1問分の獲得EXPを返す。"""
    if st.session_state.get("user", {}).get("id", "guest") == "guest":
        return 0
    level_text = str(q[3]).strip() if len(q) > 3 else "★"
    multiplier = {"★★": 1.5, "★★★": 2.0, "★★★★": 3.0}.get(level_text, 1.0)
    return int((100 if is_correct else 20) * multiplier)

def setup_quiz_data():
    """クイズデータをCSVから読み込み、モードに応じた優先順位でセッションにセットする"""
    print("\n" + "=" * 40)
    print("🚀 setup_quiz_data を実行します")
    print("=" * 40)

    # 1. パスの解決
    current_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(current_dir, "assets", "spread_data", "questions.csv")

    # 2. 検索キーワードの取得とクリーニング
    raw_target = st.session_state.get('test_target', "")
    import re
    clean_target = re.sub(r'[^\w・]', '', raw_target).strip()

    print(f"DEBUG: 検索キーワード -> '{clean_target}'")

    if not os.path.exists(path):
        st.error(f"CSVファイルが見つかりません: {path}")
        return

    all_q = []
    try:
        with open(path, mode="r", encoding="utf_8_sig") as f:
            r = csv.reader(f)
            header = next(r, None)  # ヘッダーをスキップ

            for row in r:
                if len(row) < 2:
                    continue

                csv_major = row[0].strip()
                csv_minor = row[1].strip()

                # カテゴリー一致判定
                if clean_target in csv_major or clean_target in csv_minor:
                    all_q.append(row)

    except Exception as e:
        st.error(f"読み込みエラーが発生しました: {e}")
        return

    # 3. 結果の判定
    if not all_q:
        st.error(f"「{clean_target}」に一致する問題がありませんでした。")
        st.session_state.quiz_started = False
        return

    # --- モードに応じた出題ロジック ---
    mode = st.session_state.get('quiz_mode', 'normal')

    if mode == "test":
        # 【テストモード】設定された問題数で完全ランダム出題
        requested_count = int(st.session_state.get("num_questions", 10))
        requested_count = max(1, requested_count)
        selected_questions = random.sample(all_q, min(len(all_q), requested_count))
        print(f"🎲 モード: テスト (完全ランダム / {len(selected_questions)}問)")
    else:
        # 【通常モード】未出題 > 累積正答率が低い > 最終出題から時間が経過
        u_id = st.session_state['user'].get('id', 'guest')
        question_stats = get_question_priorities(u_id)
        now = datetime.datetime.now()
        scored_questions = []
        for q in all_q:
            q_text = str(q[4]).strip()  # 問題文（現行CSVに安定IDがないため問題文をキーにする）
            stat = question_stats.get(q_text)
            if not stat:
                # 未出題は正答率に関係なく最優先
                priority = (0, 0.0, 0.0)
            else:
                accuracy = stat["correct"] / stat["attempts"] if stat["attempts"] else 0.0
                last_attempt = stat["last_attempt"]
                # 古いほど優先。日時不明は最も古い扱い。
                age_seconds = (now - last_attempt).total_seconds() if last_attempt else float("inf")
                priority = (1, accuracy, -age_seconds)
            scored_questions.append((priority, random.random(), q))

        # 同一優先度ではランダム化して偏りを防ぐ
        scored_questions.sort(key=lambda x: (x[0], x[1]))
        selected_questions = [x[2] for x in scored_questions[:10]]
        print("🧠 モード: 未出題 > 低正答率 > 長期間未出題")

    # 4. セッション状態の更新
    st.session_state.questions = selected_questions
    st.session_state.quiz_started = True
    st.session_state.quiz_finished = False
    st.session_state.current_index = 0
    st.session_state.correct_count = 0
    st.session_state.quiz_gained_exp = 0
    u_id = st.session_state.get("user", {}).get("id", "guest")
    st.session_state.quiz_start_level = calculate_user_stats(u_id)[0] if u_id != "guest" else 1

    print(f"✅ セットアップ完了: {len(selected_questions)}問を抽出")
    st.rerun()
def process_answer(user_ans, correct_data, q, is_written=False, written_text=None, display_ans_text=None):
    """
    正誤判定とステート更新、および履歴保存の実行
    """
    # 1. 正解データの抽出（CSV側の正解：番号またはテキスト）
    # 4択の場合はここが「1」〜「4」になる想定
    display_correct_ans = correct_data.split("|")[0] if "|" in correct_data else correct_data

    # 2. 正誤判定のロジック
    if is_written:
        # 記述式：ユーザーの自己申告(True/False)
        is_ok = user_ans
        actual_save_ans = written_text if written_text else "テキスト入力あり"
    else:
        # 選択式（〇×・4択）
        # user_ans に判定用の値（4択なら番号）、display_ans_text に保存用のテキストが入る
        is_ok = (str(user_ans).strip() == str(display_correct_ans).strip())

        # 保存用テキストが別途指定されていればそれを使う（4択用）
        actual_save_ans = display_ans_text if display_ans_text else user_ans

    # 3. ステート（セッション状態）の更新
    st.session_state.last_result = is_ok
    st.session_state.show_feedback = True
    if is_ok:
        st.session_state.correct_count += 1

    # 4. 履歴の保存
    # 4択の場合、CSVの「正解」列には番号ではなく、選択肢の文章を保存したい場合はここで調整可能
    # 今回は既存のロジックを維持し、CSVの正解列はそのまま correct_data の先頭を出力します
    save_quiz_history(q, actual_save_ans, display_correct_ans, is_ok)
    gained_exp = get_question_exp(q, is_ok)
    st.session_state["last_question_gained_exp"] = gained_exp
    st.session_state["quiz_gained_exp"] = int(st.session_state.get("quiz_gained_exp", 0)) + gained_exp

    st.rerun()
def display_answer_ui(q):
    """
    回答用UI（〇×、4択、記述）の表示
    """
    # すでに回答済みで、フィードバック（解説）待機中の場合
    if st.session_state.get('show_feedback'):
        display_feedback(q)
        return

    # --- 以下、通常の回答UI ---
    q_type = q[2]
    correct_data = q[5]
    explanation = q[6] if len(q) > 6 else "なし"
    current_idx = st.session_state.get('current_index', 0)

    # 1. 〇×問題
    if q_type == "〇×問題":
        cols = st.columns(2)
        if cols[0].button("⭕ 〇", width="stretch", key=f"btn_true_{current_idx}"):
            process_answer("〇", correct_data, q)
        if cols[1].button("❌ ×", width="stretch", key=f"btn_false_{current_idx}"):
            process_answer("×", correct_data, q)

    # 2. 4択問題
    elif "4択問題" in q_type:
        options = correct_data.split("|")
        # 構造想定: options[0]=正解番号(1-4), options[1:5]=選択肢1〜4の文章
        choices = options[1:5]

        for i, choice in enumerate(choices):
            # 修正ポイント：
            # user_ans(第1引数) には判定用の「番号(1-4)」を渡す
            # display_ans_text(追加引数) には保存用の「文章」を渡す
            if st.button(f"{i + 1}. {choice}", width="stretch", key=f"btn_choice_{current_idx}_{i}"):
                process_answer(str(i + 1), correct_data, q, display_ans_text=choice)

    # 3. 記述問題
    else:
        user_ans = st.text_input("回答を入力してください", key=f"q_input_{current_idx}")
        if st.button("回答を送信", key=f"btn_submit_{current_idx}"):
            st.session_state.temp_ans = user_ans
            st.session_state.show_self_check = True

        if st.session_state.get('show_self_check'):
            with st.container(border=True):
                st.write(f"あなたの回答: **{st.session_state.temp_ans}**")
                st.write(f"模範解答: **{correct_data}**")
                st.info(f"【解説】\n{explanation}")

                c1, c2 = st.columns(2)
                if c1.button("✅ 正解にする", key=f"btn_ok_{current_idx}"):
                    process_answer(True, correct_data, q, is_written=True, written_text=st.session_state.temp_ans)
                if c2.button("❌ 不正解にする", key=f"btn_ng_{current_idx}"):
                    process_answer(False, correct_data, q, is_written=True, written_text=st.session_state.temp_ans)
def display_feedback(q):
    """正誤・正解・解説・疑義投稿を表示する。"""
    is_ok = st.session_state.last_result
    correct_data = str(q[5]) if len(q) > 5 else ""
    explanation = q[6] if len(q) > 6 else "解説は登録されていません。"
    ref_title = q[7] if len(q) > 7 else ""
    author = q[8] if len(q) > 8 else ""
    q_type = str(q[2]) if len(q) > 2 else ""

    if is_ok:
        st.success("🎉 **正解です！**")
    else:
        st.error("⚡ **不正解...**")

    # 4択は正解番号を選択肢本文に変換して表示
    answer_display = correct_data.split("|")[0].strip()
    if "4択問題" in q_type:
        parts = correct_data.split("|")
        if len(parts) >= 5:
            try:
                answer_index = int(parts[0].strip()) - 1
                if 0 <= answer_index < 4:
                    answer_display = f"{answer_index + 1}. {parts[answer_index + 1]}"
            except (TypeError, ValueError):
                pass

    question_exp = int(st.session_state.get("last_question_gained_exp", 0))
    if question_exp > 0:
        st.markdown(f"<div class='pq-stat-card' style='margin:8px 0;'><div class='pq-stat-label'>今回の獲得経験値</div><div class='pq-stat-value'>✨ +{question_exp} EXP</div></div>", unsafe_allow_html=True)
    elif st.session_state.get("user", {}).get("id", "guest") == "guest":
        st.caption("ゲストモードでは経験値は加算されません。")

    with st.container(border=True):
        st.markdown(f"**【正解】**\n\n{answer_display}")
        st.divider()
        st.markdown(f"**【解説】**\n\n{explanation}")
        if ref_title:
            st.info(f"📚 **関連資料:** {ref_title}")
            if st.button("📖 この資料を確認する"):
                st.session_state.selected_material_title = ref_title
                st.session_state.page = "study"
                st.rerun()
        if author:
            st.caption(f"作成者: {author}")

    # 問題に疑義・不明点がある場合は、そのまま掲示板へ投稿できる
    with st.expander("💬 この問題に疑義・確認したいことがある場合", expanded=False):
        doubt_text = st.text_area("疑義・確認したい内容", key=f"quiz_doubt_{st.session_state.get('current_index', 0)}",
                                  placeholder="どの部分に疑問があるか、理由や根拠も含めて記入してください。")
        if st.button("掲示板に疑義を投稿する", key=f"quiz_doubt_submit_{st.session_state.get('current_index', 0)}",
                     type="primary", disabled=not doubt_text.strip()):
            user = st.session_state.get("user", {})
            uid = str(user.get("id", "guest"))
            if uid == "guest":
                st.warning("疑義の投稿には職員ログインが必要です。")
            else:
                title = f"【問題の疑義】{str(q[4])[:70]}"
                content = f"対象問題：{q[4]}\n\n疑義・確認事項：\n{doubt_text.strip()}"
                master_csv = "assets/spread_data/forum_master.csv"
                user_csv = f"assets/users/{uid}/my_forum.csv"
                save_message(title, content, "問題の異議申し立て", False, True,
                             user.get("name", "職員"), uid, master_csv, user_csv)
                st.success("掲示板に疑義を投稿しました。職員へ通知されます。")
                st.rerun()

    if st.button("次の問題へ ➔", type="primary", width="stretch"):
        st.session_state.current_index += 1
        st.session_state.show_feedback = False
        st.session_state.show_self_check = False
        st.rerun()

def check_answer(user_ans, correct_data, explanation, q):
    """選択形式の正誤判定"""
    ans = correct_data.split("|")[0] if "|" in correct_data else correct_data
    is_ok = (str(user_ans).strip() == str(ans).strip())

    # 判定結果を一時保存して解説表示へ
    st.session_state.last_result = is_ok
    st.session_state.last_explanation = explanation
    st.session_state.show_feedback = True

    if is_ok: st.session_state.correct_count += 1

    # 履歴保存（Tkinter版の _save_result 相当）
    save_quiz_history(q, user_ans, ans, is_ok)
    st.rerun()
def show_result_screen():
    total = len(st.session_state.questions)
    correct = st.session_state.correct_count
    rate = int((correct / total) * 100) if total > 0 else 0
    target = st.session_state.get('test_target', '不明')
    mode = st.session_state.get('quiz_mode', 'normal')

    st.markdown(f"## 🏁 {mode.upper()} 終了")

    # --- 修正：終了時にまとめて同期を実行 ---
    if not st.session_state.get('test_recorded', False):
        u_id = st.session_state['user'].get('id', 'guest')

        with st.status("📊 学習データを同期中...") as status:
            # A. テストモードならテスト結果を保存・同期
            if mode == "test":
                pass_line = st.session_state.get('pass_line', 80)
                save_test_result(target, total, correct, rate, pass_line)

            # B. モードに関わらず、蓄積された全回答履歴(my_all_results.csv)を同期
            history_path = f"assets/users/{u_id}/my_all_results.csv"
            if os.path.exists(history_path):
                github_sync_engine(history_path, mode="upload")

            status.update(label="✅ 全データの同期が完了しました", state="complete")
            st.session_state.test_recorded = True

    # --- UI表示 ---
    col1, col2, col3 = st.columns(3)
    col2.metric("正答率", f"{rate}%", f"{correct} / {total}")
    quiz_gained_exp = int(st.session_state.get("quiz_gained_exp", 0))
    if quiz_gained_exp > 0:
        st.success(f"✨ 今回の学習で **+{quiz_gained_exp} EXP** 獲得しました！")

    if mode == "test":
        pass_line = st.session_state.get('pass_line', 80)
        if rate >= pass_line:
            st.success(f"🎊 **合格！** おめでとうございます！")
            st.balloons()
        else:
            st.error(f"😭 **不合格...** 合格ラインは {pass_line}% です。")

    st.divider()
    if st.button("メニューへ戻る", type="primary", width="stretch"):
        st.session_state.test_recorded = False  # フラグをリセット
        if quiz_gained_exp > 0:
            u_id = st.session_state.get("user", {}).get("id", "guest")
            new_level = calculate_user_stats(u_id)[0] if u_id != "guest" else 1
            old_level = int(st.session_state.get("quiz_start_level", new_level))
            st.session_state["home_exp_event"] = {
                "gained_exp": quiz_gained_exp,
                "old_level": old_level,
                "new_level": new_level,
                "source": "quiz"
            }
        quit_quiz()
def quit_quiz():
    """クイズを中断し、データを同期してからメニューに戻る"""
    u_id = st.session_state['user'].get('id', 'guest')

    # 中断時点までの履歴を同期
    history_path = f"assets/users/{u_id}/my_all_results.csv"
    if os.path.exists(history_path):
        with st.spinner("データを同期して戻ります..."):
            github_sync_engine(history_path, mode="upload")

    st.session_state.quiz_started = False
    st.session_state.page = "quiz"
    st.rerun()
def save_quiz_history(q, user_ans, correct_ans, is_ok):
    """ユーザーフォルダにクイズ結果をCSV保存（ローカルのみに限定して高速化）"""
    try:
        u_id = st.session_state['user'].get('id', 'guest')
        path = f"assets/users/{u_id}/my_all_results.csv"

        # 1. フォルダとファイルの準備
        os.makedirs(os.path.dirname(path), exist_ok=True)
        file_exists = os.path.exists(path)

        # 2. ローカルCSVへ書き込み
        with open(path, "a", encoding="utf_8_sig", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(["日時", "カテゴリー", "判定", "問題文", "自分の回答", "正解"])

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            writer.writerow([
                now_str,
                q[1],  # カテゴリー
                "正解" if is_ok else "不正解",
                q[4],  # 問題文
                user_ans,
                correct_ans
            ])

        # 【修正】1問ごとの github_sync_engine 呼び出しを削除しました
        print(f"✅ ローカル保存完了: {path}")

    except Exception as e:
        print(f"❌ 履歴の保存に失敗しました: {e}")
def sync_quiz_results_to_github():
    """クイズの履歴ファイルをGitHubにピンポイント同期する"""
    u_id = st.session_state['user'].get('id', 'guest')
    if u_id == 'guest': return

    path = f"assets/users/{u_id}/my_all_results.csv"
    if os.path.exists(path):
        with st.spinner("📊 学習データを同期中..."):
            success = github_sync_engine(path, mode="upload")
            if success:
                st.toast("✅ 学習履歴をクラウドに同期しました")
def show_review_page():
    """📊 学習履歴・復習・統計画面（最新日時追加・全幅レイアウト版）"""
    # 画面を広く使う設定（個別のページ設定が難しい場合はコンテナで制御）
    st.markdown("# 📊 学習履歴と復習")

    u_id = st.session_state.get('user', {}).get('id', 'default_user')
    user_dir = f"assets/users/{u_id}"

    if not os.path.exists(user_dir):
        os.makedirs(user_dir, exist_ok=True)

    QUESTIONS_CSV = "assets/spread_data/questions.csv"
    RESULTS_CSV = os.path.join(user_dir, "my_all_results.csv")
    TEST_RESULTS_CSV = os.path.join(user_dir, "my_test_results.csv")

    # --- 1. フィルター状態の保持用初期化 ---
    if 'filter_maj' not in st.session_state: st.session_state.filter_maj = "すべて"
    if 'filter_min' not in st.session_state: st.session_state.filter_min = "すべて"
    if 'filter_lvl' not in st.session_state: st.session_state.filter_lvl = "すべて"
    if 'filter_f_res' not in st.session_state: st.session_state.filter_f_res = "すべて"
    if 'filter_l_res' not in st.session_state: st.session_state.filter_l_res = "すべて"

    # --- 2. 成績データの読み込みと集計 ---
    stats = {}
    if os.path.exists(RESULTS_CSV):
        try:
            with open(RESULTS_CSV, "r", encoding="utf_8_sig") as f:
                r = csv.reader(f)
                header = next(r, None)  # ヘッダー飛ばし
                for row in r:
                    if len(row) >= 6:
                        timestamp = row[0].strip()  # 日時
                        res = row[2].strip()  # 判定
                        q_text = row[3].strip()  # 問題文
                        my_ans = row[4].strip()  # 自分の回答

                        if q_text not in stats:
                            stats[q_text] = {"res": [], "ans": [], "dates": []}
                        stats[q_text]["res"].append(res)
                        stats[q_text]["ans"].append(my_ans)
                        stats[q_text]["dates"].append(timestamp)
        except Exception as e:
            st.error(f"成績データの読み込みに失敗しました: {e}")

    # --- 3. フィルター用サイドバー ---
    with st.sidebar:
        st.markdown("### 🔍 フィルター設定")
        sub_categories = {
            "内規": ["すべて", "調剤室業務", "注射室業務","ミキシング"],
            "薬剤と疾患": ["すべて", "精神神経・筋疾患", "骨・関節疾患", "免疫疾患", "心臓・血管系疾患",
                      "腎・泌尿器疾患", "産科婦人科疾患", "呼吸器疾患", "消化器疾患",
                      "血液及び造血器疾患", "感覚器疾患", "内分泌・代謝疾患", "皮膚疾患",
                      "感染症", "悪性腫瘍", "その他"]
        }

        st.session_state.filter_maj = st.selectbox("大カテゴリー", ["すべて"] + list(sub_categories.keys()),
                                                   index=(["すべて"] + list(sub_categories.keys())).index(
                                                       st.session_state.filter_maj))

        min_options = sub_categories.get(st.session_state.filter_maj,
                                         ["すべて"]) if st.session_state.filter_maj != "すべて" else ["すべて"]
        if st.session_state.filter_min not in min_options: st.session_state.filter_min = "すべて"

        st.session_state.filter_min = st.selectbox("小カテゴリー", min_options,
                                                   index=min_options.index(st.session_state.filter_min))

        lvls = ["すべて", "★", "★★", "★★★", "★★★★"]
        st.session_state.filter_lvl = st.selectbox("難易度", lvls, index=lvls.index(st.session_state.filter_lvl))

        results_opts = ["すべて", "正解", "不正解", "未回答"]
        st.session_state.filter_f_res = st.selectbox("初回成績で絞り込み", results_opts,
                                                     index=results_opts.index(st.session_state.filter_f_res))
        st.session_state.filter_l_res = st.selectbox("最新成績で絞り込み", results_opts,
                                                     index=results_opts.index(st.session_state.filter_l_res))

        if st.button("フィルターをリセット", width='stretch'):
            for key in ['filter_maj', 'filter_min', 'filter_lvl', 'filter_f_res', 'filter_l_res']:
                st.session_state[key] = "すべて"
            st.rerun()

    # --- 4. メインコンテンツ ---
    tab1, tab2 = st.tabs(["📖 問題管理・統計", "🏆 テスト履歴"])

    with tab1:
        if not os.path.exists(QUESTIONS_CSV):
            st.error("問題データが見つかりません。")
        else:
            df_q = read_master_csv(QUESTIONS_CSV, encoding="utf_8_sig")
            total_questions_count = len(df_q)

            display_data = []
            for _, row in df_q.iterrows():
                q_txt = str(row["問題文"]).strip()
                h = stats.get(q_txt, {"res": [], "ans": [], "dates": []})
                results = h["res"]
                answers = h["ans"]
                dates = h["dates"]

                first_res = results[0] if results else "未回答"
                latest_res = results[-1] if results else "未回答"
                first_ans = answers[0] if answers else "-"
                latest_ans = answers[-1] if answers else "-"
                latest_date = dates[-1] if dates else "-"
                total_tries = len(results)
                accuracy_rate = f"{int((results.count('正解') / total_tries) * 100)}%" if total_tries > 0 else "0%"

                # フィルター適用
                if st.session_state.filter_maj != "すべて" and str(row["大項目"]) != st.session_state.filter_maj: continue
                if st.session_state.filter_min != "すべて" and str(row["小項目"]) != st.session_state.filter_min: continue
                if st.session_state.filter_lvl != "すべて" and str(row["レベル"]) != st.session_state.filter_lvl: continue
                if st.session_state.filter_f_res != "すべて" and first_res != st.session_state.filter_f_res: continue
                if st.session_state.filter_l_res != "すべて" and latest_res != st.session_state.filter_l_res: continue

                display_data.append({
                    "最新回答日時": latest_date,
                    "大項目": row["大項目"], "小項目": row["小項目"], "レベル": row["レベル"],
                    "問題文": q_txt, "初回成績": first_res, "初回回答": first_ans,
                    "最新成績": latest_res, "最新回答": latest_ans,
                    "回答回数": total_tries, "正答率": accuracy_rate,
                    "解答": row["解答"], "解説": row["解説"]
                })

            if display_data:
                res_df = pd.DataFrame(display_data)

                # メトリック表示
                col_m1, col_m2, col_m3 = st.columns(3)
                overcome_count = len(res_df[(res_df["初回成績"] == "不正解") & (res_df["最新成績"] == "正解")])
                answered_count = len(res_df[res_df['最新成績'] != '未回答'])
                col_m1.metric("弱点克服数", f"{overcome_count} 問")
                col_m2.metric("既習問題数 / 全問題数", f"{answered_count} / {total_questions_count}")
                progress_percent = int(
                    (answered_count / total_questions_count) * 100) if total_questions_count > 0 else 0
                col_m3.metric("学習進捗率", f"{progress_percent} %")

                st.subheader("📋 問題一覧（最新日時でソート可能）")

                # 表示列の定義（「最新回答日時」を先頭付近に配置）
                view_cols = ["最新回答日時", "大項目", "小項目", "レベル", "問題文", "初回成績", "最新成績", "回答回数", "正答率"]

                # 画面いっぱいに表示するために width='stretch' を適用
                selected_event = st.dataframe(
                    res_df[view_cols],
                    width='stretch',
                    height=500,  # 高さを固定して見やすく
                    hide_index=True,
                    on_select="rerun",
                    selection_mode="multi-row"
                )
                selected_rows = selected_event.selection.rows

                # 復習ボタンエリア
                c_btn1, c_btn2 = st.columns(2)
                with c_btn1:
                    if st.button(f"🔄 選択した {len(selected_rows)} 問を復習", width='stretch', type="primary",
                                 disabled=len(selected_rows) == 0):
                        selected_q_texts = res_df.iloc[selected_rows]["問題文"].tolist()
                        st.session_state.questions = df_q[df_q["問題文"].isin(selected_q_texts)].values.tolist()
                        st.session_state.quiz_started = True
                        st.session_state.quiz_finished = False
                        st.session_state.current_index = 0
                        st.session_state.correct_count = 0
                        st.session_state.page = "quiz"
                        st.rerun()

                with c_btn2:
                    if st.button("📖 表示中の全問題を復習", width='stretch'):
                        st.session_state.questions = df_q[df_q["問題文"].isin(res_df["問題文"])].values.tolist()
                        st.session_state.quiz_started = True
                        st.session_state.quiz_finished = False
                        st.session_state.current_index = 0
                        st.session_state.correct_count = 0
                        st.session_state.page = "quiz"
                        st.rerun()

                # --- 5. プレビューの強化 ---
                if len(selected_rows) == 1:
                    st.divider()
                    q_detail = res_df.iloc[selected_rows[0]]
                    with st.container(border=True):
                        st.markdown(f"### 🔍 詳細プレビュー")
                        st.markdown(f"**【問題文】**\n{q_detail['問題文']}")

                        p_col1, p_col2, p_col3 = st.columns(3)
                        with p_col1:
                            st.write(f"🔹 **初回:** {q_detail['初回成績']} ({q_detail['初回回答']})")
                            st.write(f"🔹 **最新:** {q_detail['最新成績']} ({q_detail['最新回答']})")
                        with p_col2:
                            st.write(f"📈 **正答率:** {q_detail['正答率']}")
                            st.write(f"🔢 **回答回数:** {q_detail['回答回数']} 回")
                        with p_col3:
                            st.write(f"📅 **最終回答:**\n{q_detail['最新回答日時']}")

                        if q_detail['最新成績'] != "未回答":
                            st.success(f"**【模範解答】**\n{q_detail['解答']}")
                            st.info(f"**【解説】**\n{q_detail['解説']}")
            else:
                st.info("条件に一致するデータがありません。")

    with tab2:
        st.markdown("### 🏆 テスト履歴")
        if os.path.exists(TEST_RESULTS_CSV):
            df_test = pd.read_csv(TEST_RESULTS_CSV, encoding="utf_8_sig")
            # 「日時」列が存在することを確認してソート
            if "日時" in df_test.columns:
                df_test = df_test.sort_values(by="日時", ascending=False)
            st.dataframe(df_test, width='stretch', hide_index=True)
        else:
            st.info("テスト履歴がありません。")
# ==========================================
#　メッセージ関連
# ==========================================
def ensure_csv_exists(path, columns):
    """CSVファイルとディレクトリの存在を保証する"""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pd.DataFrame(columns=columns).to_csv(path, index=False, encoding="utf_8_sig")
def save_message(title, content, status, is_anon, is_public, u_name, u_id, MASTER_CSV, USER_CSV):
    """新規投稿をマスターと個人ログの両方に保存する"""
    now = datetime.datetime.now()
    new_data = {
        "ID": now.strftime("%Y%m%d%H%M%S"),
        "日時": now.strftime("%Y/%m/%d %H:%M"),
        "ユーザー": "匿名さん" if is_anon else u_name,
        "ユーザーID": u_id,
        "タイトル": title,
        "内容": content,
        "回答": "",
        "ステータス": status,
        "公開フラグ": "公開" if is_public else "非公開"
    }

    # マスターと個人用、両方に書き込み
    for path in [MASTER_CSV, USER_CSV]:
        ensure_csv_exists(path, ["ID", "日時", "ユーザー", "ユーザーID", "タイトル", "内容", "回答", "ステータス", "公開フラグ"])
        df = pd.read_csv(path, encoding="utf_8_sig")
        df = pd.concat([df, pd.DataFrame([new_data])], ignore_index=True)
        df.to_csv(path, index=False, encoding="utf_8_sig")
        # 各ファイルをGitHubへ同期
        github_sync_engine(path, mode="upload")

    # 掲示板の新規投稿をホーム画面へ通知（投稿者本人を除く）
    if is_public:
        event_type = "問題の疑義" if status == "問題の異議申し立て" else "掲示板"
        create_home_notifications(event_type, f"掲示板：{status}：{title}",
                                   f"投稿者：{new_data['ユーザー']}\n{str(content)[:180]}",
                                   sender_id=u_id, sender_name=u_name, target_id=new_data["ID"])
def submit_answer(m_id, ans_text, is_anon, u_name, u_id, MASTER_CSV):  # 回答者ID(u_id)を追加
    """回答を追記し、投稿者と回答者双方の個人ログにも反映させる"""
    df_master = read_master_csv(MASTER_CSV, encoding="utf_8_sig")
    m_id = str(m_id)

    if m_id not in df_master['ID'].astype(str).values:
        return False

    idx = df_master[df_master['ID'].astype(str) == m_id].index[0]
    post_user_id = df_master.at[idx, 'ユーザーID']  # 投稿者のID

    # 回答文のフォーマット
    display_name = "匿名さん" if is_anon else u_name
    now_str = datetime.datetime.now().strftime("%m/%d %H:%M")
    new_entry = f"【{display_name}】({now_str})\n{ans_text}\n"

    current_ans = str(df_master.at[idx, '回答']) if pd.notna(df_master.at[idx, '回答']) else ""
    updated_ans = current_ans + "\n" + new_entry if current_ans else new_entry

    # A. マスターCSVの更新と同期
    df_master.at[idx, '回答'] = updated_ans
    df_master.at[idx, 'ステータス'] = "回答あり"
    df_master.to_csv(MASTER_CSV, index=False, encoding="utf_8_sig")
    github_sync_engine(MASTER_CSV, mode="upload")

    # B. 投稿者と回答者、それぞれの個人CSVを更新
    # 自分の投稿への回答、または自分が他人の投稿に回答した場合の両方に対応
    target_user_ids = list(set([str(post_user_id), str(u_id)]))  # 重複排除

    for target_id in target_user_ids:
        user_csv_path = f"assets/users/{target_id}/my_forum.csv"
        if os.path.exists(user_csv_path):
            df_user = pd.read_csv(user_csv_path, encoding="utf_8_sig")
            # その投稿が個人ログに存在すれば更新（回答者のログにはまだ無い場合が多いので適宜処理）
            if m_id in df_user['ID'].astype(str).values:
                u_idx = df_user[df_user['ID'].astype(str) == m_id].index[0]
                df_user.at[u_idx, '回答'] = updated_ans
                df_user.at[u_idx, 'ステータス'] = "回答あり"
                df_user.to_csv(user_csv_path, index=False, encoding="utf_8_sig")
                github_sync_engine(user_csv_path, mode="upload")

    return True
def render_post_form(u_name, u_id, u_role, MASTER_CSV, USER_CSV):
    """新規投稿フォーム：異議申し立て引用機能付き"""
    st.subheader("📝 新しいメッセージを投稿")

    type_options = ["質問", "システムの要望", "問題の異議申し立て"]
    if any(r in str(u_role) for r in ["管理者", "メンター", "教育係"]):
        type_options.insert(0, "お知らせ")

    msg_type = st.selectbox("カテゴリー", type_options)

    # 引用ツール
    if msg_type == "問題の異議申し立て":
        Q_CSV = "assets/spread_data/questions.csv"
        if os.path.exists(Q_CSV):
            df_q = pd.read_csv(Q_CSV, encoding="utf_8_sig")
            c1, c2 = st.columns(2)
            maj = c1.selectbox("大項目で絞り込み", ["すべて"] + sorted(df_q["大項目"].unique().tolist()))
            tmp = df_q if maj == "すべて" else df_q[df_q["大項目"] == maj]
            selected_q = st.selectbox("該当の問題を選択してください", ["-- 未選択 --"] + tmp["問題文"].tolist())
            if selected_q != "-- 未選択 --":
                st.session_state.temp_title = f"【異議】{selected_q}"

    with st.form("post_form_final"):
        title = st.text_input("件名", value=st.session_state.get("temp_title", ""))
        content = st.text_area("内容", height=150, placeholder="具体的な内容を記入してください...")
        c1, c2 = st.columns(2)
        is_anon = c1.checkbox("匿名で投稿する")
        is_public = c2.checkbox("全体に公開する", value=True)

        if st.form_submit_button("🚀 投稿する", width="stretch"):
            if title and content:
                save_message(title, content, msg_type, is_anon, is_public, u_name, u_id, MASTER_CSV, USER_CSV)
                st.session_state.temp_title = ""
                st.session_state.forum_view = "list"
                st.success("投稿が完了しました！")
                st.rerun()
            else:
                st.error("件名と本文を入力してください。")

    if st.button("← 戻る"):
        st.session_state.forum_view = "list"
        st.rerun()
def show_message_hub():
    """掲示板メイン：閲覧・回答・削除の統合画面（2026年 UI仕様準拠版）"""
    # ユーザー情報の取得
    u_id = st.session_state.get('user', {}).get('id', 'guest')
    u_name = st.session_state.get('user', {}).get('name', 'Unknown')
    u_role = str(st.session_state.get('user', {}).get('role', '一般'))
    is_admin = any(r in u_role for r in ["管理者", "メンター", "教育係"])

    # 1. パスとカラムの定義
    MASTER_CSV = "assets/spread_data/forum_master.csv"
    USER_CSV = f"assets/users/{u_id}/my_forum.csv"
    cols = ["ID", "日時", "ユーザー", "ユーザーID", "タイトル", "内容", "回答", "ステータス", "公開フラグ"]

    # 2. フォルダの存在保証
    os.makedirs(os.path.dirname(MASTER_CSV), exist_ok=True)
    os.makedirs(os.path.dirname(USER_CSV), exist_ok=True)

    # 3. GitHubから最新データを同期
    if "forum_synced" not in st.session_state:
        github_sync_engine(MASTER_CSV, mode="download")
        st.session_state.forum_synced = True

    # 4. ファイル不在時の生成 & カラム補完
    for path in [MASTER_CSV, USER_CSV]:
        if not os.path.exists(path):
            pd.DataFrame(columns=cols).to_csv(path, index=False, encoding="utf_8_sig")
        else:
            df_tmp = pd.read_csv(path, encoding="utf_8_sig")
            missing_cols = [c for c in cols if c not in df_tmp.columns]
            if missing_cols:
                for c in missing_cols:
                    df_tmp[c] = "guest" if c == "ユーザーID" else ""
                df_tmp.to_csv(path, index=False, encoding="utf_8_sig")

    # 5. 投稿フォームへの切り替え
    if st.session_state.get("forum_view") == "post":
        render_post_form(u_name, u_id, u_role, MASTER_CSV, USER_CSV)
        return

    # 6. サイドバー
    with st.sidebar:
        st.markdown("### 📂 表示フィルター")
        f_cat = st.radio("カテゴリー選択", ["すべて", "お知らせ", "質問", "要望", "異議"])
        st.divider()
        # Streamlitの新しいwidth指定に統一
        if st.button("➕ 新規メッセージ作成", type="primary", width='stretch'):
            st.session_state.forum_view = "post"
            st.rerun()

    # 7. データの読み込み
    df = read_master_csv(MASTER_CSV, encoding="utf_8_sig")

    # 8. 権限フィルタリング
    if not is_admin:
        df = df[(df["公開フラグ"] == "公開") | (df["ユーザーID"].astype(str) == str(u_id))]

    cat_map = {"要望": "システムの要望", "異議": "問題の異議申し立て"}
    if f_cat != "すべて":
        target = cat_map.get(f_cat, f_cat)
        df = df[df["ステータス"] == target]

    # お知らせから指定された掲示板投稿を直接表示
    target_post_id = str(st.session_state.get("notification_target_post_id", "") or "")
    if target_post_id:
        target_rows = df[df["ID"].astype(str) == target_post_id]
        if not target_rows.empty:
            msg = target_rows.iloc[0]
            st.markdown("### 🔔 お知らせから開いた掲示板投稿")
            with st.container(border=True):
                st.markdown(f"#### {msg['タイトル']}")
                st.caption(f"👤 {msg['ユーザー']} | 📅 {msg['日時']}")
                st.write(msg["内容"])
                if pd.notna(msg["回答"]) and str(msg["回答"]).strip():
                    st.markdown("---")
                    st.markdown("##### 💬 コメント履歴")
                    st.info(msg["回答"])
            if st.button("掲示板一覧へ戻る", key=f"notice_post_back_{target_post_id}", type="primary"):
                st.session_state.pop("notification_target_post_id", None)
                st.rerun()
            return
        else:
            st.warning("該当する掲示板投稿が見つかりません。削除されたか、閲覧権限がない可能性があります。")
            if st.button("掲示板一覧へ", key="notice_post_missing_back"):
                st.session_state.pop("notification_target_post_id", None)
                st.rerun()
            return

    # 9. 画面レイアウト
    col_list, col_detail = st.columns([1, 1.2])

    with col_list:
        st.markdown("##### 📨 投稿一覧")
        if df.empty:
            st.info("表示できるメッセージはありません。")
            selected_rows = None
        else:
            view_df = df[["日時", "ユーザー", "タイトル"]].sort_values("日時", ascending=False)
            selected_rows = st.dataframe(
                view_df,
                width='stretch',  # 2026年仕様
                height=550,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row"
            )

    with col_detail:
        st.markdown("##### 📖 詳細内容")
        if selected_rows and len(selected_rows.selection.rows) > 0:
            row_idx = selected_rows.selection.rows[0]
            orig_idx = view_df.index[row_idx]
            msg = df.loc[orig_idx]

            with st.container(border=True):
                st.markdown(f"### {msg['タイトル']}")
                st.caption(f"👤 {msg['ユーザー']} | 📅 {msg['日時']}")
                st.write(msg['内容'])

            if pd.notna(msg['回答']) and str(msg['回答']).strip():
                st.markdown("---")
                st.markdown("##### 💬 コメント履歴")
                st.info(msg['回答'])

            st.divider()
            with st.expander("🗨️ 回答を追記する"):
                ans_text = st.text_area("内容", key=f"ans_area_{msg['ID']}")
                ans_anon = st.checkbox("匿名投稿", key=f"ans_anon_{msg['ID']}")
                # width='stretch' へ置換
                if st.button("回答を送信", key=f"ans_btn_{msg['ID']}", width='stretch'):
                    if ans_text:
                        if submit_answer(msg['ID'], ans_text, ans_anon, u_name, MASTER_CSV):
                            st.success("回答を送信しました！")
                            st.rerun()

            if is_admin or str(msg['ユーザーID']) == str(u_id):
                st.write("")
                # width='stretch' へ置換
                if st.button("🗑️ 投稿を削除", type="secondary", width='stretch'):
                    new_df = df[df['ID'].astype(str) != str(msg['ID'])]
                    new_df.to_csv(MASTER_CSV, index=False, encoding="utf_8_sig")
                    github_sync_engine(MASTER_CSV, mode="upload")
                    st.toast("投稿を削除しました")
                    st.rerun()
        else:
            st.info("左側から選択してください。")
# ==========================================
#　勉強会資料
# ==========================================
def display_pdf(file_path):
    """PDF表示用HTML"""
    try:
        with open(file_path, "rb") as f:
            base64_pdf = base64.b64encode(f.read()).decode('utf-8')
        pdf_display = f'<iframe src="data:application/pdf;base64,{base64_pdf}" width="100%" height="800px" type="application/pdf"></iframe>'
        st.markdown(pdf_display, unsafe_allow_html=True)
    except Exception as e:
        st.error(f"エラー: {e}")
def show_study_page():
    """📚 統合資料ライブラリ：階層フォルダ表示・マルチタイプ対応・即時同期版"""
    st.markdown("## 📚 資料ライブラリ")

    # --- 1. パス・権限・データ読み込み ---
    BASE_DIR = "assets"
    STORAGE_DIR = os.path.join(BASE_DIR, "drive_data", "materials")
    CSV_FILE = os.path.join(BASE_DIR, "spread_data", "integrated_materials.csv")
    os.makedirs(STORAGE_DIR, exist_ok=True)

    if os.path.exists(CSV_FILE):
        df = pd.read_csv(CSV_FILE, encoding="utf_8_sig").fillna("")
    else:
        df = pd.DataFrame(columns=["大カテゴリー", "小カテゴリー", "タイトル", "タイプ", "ファイル名", "URL", "登録者"])

    user = st.session_state.get('user', {})
    u_id = user.get('id', 'default_user')
    u_name = user.get('name', 'Unknown')
    u_role = str(user.get('role', '一般'))
    # 管理者・メンター権限の確認
    is_admin = any(r in u_role for r in ["管理者", "教育係", "メンター"])

    # --- 2. フィルター設定 ---
    sub_cats = {
        "内規": ["調剤室業務", "注射室業務","ミキシング"],
        "薬剤と疾患": ["精神神経・筋疾患", "骨・関節疾患", "免疫疾患", "心臓・血管系疾患", "腎・泌尿器疾患",
                  "産科婦人科疾患", "呼吸器疾患", "消化器疾患", "血液及び造血器疾患",
                  "感覚器疾患", "内分泌・代謝疾患", "皮膚疾患", "感染症", "悪性腫瘍", "その他"],
        "チーム": ["感染(ICT)", "栄養(NST)", "緩和(PCT)"],
        "その他": ["その他"]
    }

    col_f1, col_f2, col_f3 = st.columns([1, 1, 1])
    with col_f1:
        p_filter = st.selectbox("📁 大カテゴリ絞り込み", ["すべて"] + list(sub_cats.keys()))
    with col_f2:
        min_opts = ["すべて"] + sub_cats[p_filter] if p_filter != "すべて" else ["すべて"]
        c_filter = st.selectbox("📂 小カテゴリ絞り込み", min_opts)
    with col_f3:
        st.write("")
        if st.button("➕ 新規資料を登録", width='stretch', type="primary"):
            st.session_state.adding_material = True
            st.session_state.selected_material_idx = None  # 追加時は選択解除
            st.rerun()

    st.divider()

    # --- 3. メインレイアウト ---
    col_tree, col_view = st.columns([1.2, 1.8])

    with col_tree:
        st.markdown(f"#### 📂 フォルダ一覧 ({len(df)}個)")
        target_majors = [p_filter] if p_filter != "すべて" else list(sub_cats.keys())

        for major in target_majors:
            major_df = df[df["大カテゴリー"] == major]
            major_count = len(major_df)

            with st.expander(f"📁 {major} ({major_count}個)", expanded=(p_filter != "すべて")):
                target_minors = [c_filter] if c_filter != "すべて" else sub_cats.get(major, ["その他"])

                for minor in target_minors:
                    minor_df = major_df[major_df["小カテゴリー"] == minor]
                    minor_count = len(minor_df)

                    if minor_count > 0 or c_filter != "すべて":
                        st.markdown(f"&nbsp;&nbsp;&nbsp;&nbsp;**📂 {minor} ({minor_count}個)**")
                        for idx, row in minor_df.iterrows():
                            # タイプと拡張子に応じたラベル
                            if row["タイプ"] == "URL":
                                type_label = "(URL)"
                            else:
                                ext = os.path.splitext(row["ファイル名"])[1].lower()
                                type_label = f"({ext.replace('.', '').upper()})"

                            if st.button(f"📄 {row['タイトル']} {type_label}", key=f"mat_{idx}", width='stretch'):
                                st.session_state.selected_material_idx = idx
                                st.session_state.adding_material = False
                                st.rerun()

    with col_view:
        # --- A. 新規登録画面 ---
        if st.session_state.get('adding_material'):
            with st.container(border=True):
                st.subheader("🆕 新規資料の登録")
                n_p = st.selectbox("大カテゴリ", list(sub_cats.keys()))
                n_c = st.selectbox("小カテゴリ", sub_cats[n_p])
                n_title = st.text_input("タイトル", placeholder="例：2024年度 感染対策マニュアル")
                n_type = st.radio("資料の形式", ["URL(リンク)", "ファイル(PDF/PPT/Word)"], horizontal=True)

                n_url, n_fname = "", ""
                n_up = None
                if n_type == "URL(リンク)":
                    n_url = st.text_input("🌐 URLを入力")
                else:
                    n_up = st.file_uploader("ファイルを選択", type=["pdf", "pptx", "ppt", "docx", "doc"])
                    if n_up: n_fname = n_up.name

                st.divider()
                if st.button("💾 登録して同期", type="primary", width='stretch'):
                    if n_title and (n_url or n_fname):
                        with st.spinner("保存中..."):
                            # ファイル保存
                            if n_type != "URL(リンク)" and n_up:
                                with open(os.path.join(STORAGE_DIR, n_fname), "wb") as f:
                                    f.write(n_up.getbuffer())

                            # CSV更新
                            new_row = {
                                "大カテゴリー": n_p, "小カテゴリー": n_c, "タイトル": n_title,
                                "タイプ": "URL" if n_type == "URL(リンク)" else "FILE",
                                "ファイル名": n_fname, "URL": n_url, "登録者": u_name
                            }
                            df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
                            df.to_csv(CSV_FILE, index=False, encoding="utf_8_sig")

                        # GitHub同期 (GitHubSyncEngineまたはsync_user_assetsを想定)
                        with st.status("📥 GitHubへ同期中...") as status:
                            try:
                                # integrated_materials.csvの同期を明示的に行う
                                if "github_sync_engine" in globals():
                                    github_sync_engine(CSV_FILE, mode="upload")
                                elif "sync_user_assets" in globals():
                                    sync_user_assets(u_id, mode="upload", scope="drive")

                                status.update(label="✅ 同期完了", state="complete")
                                st.success(f"『{n_title}』を登録・同期しました！")
                                time.sleep(1)
                                st.session_state.adding_material = False
                                st.rerun()
                            except Exception as e:
                                status.update(label="❌ 同期失敗", state="error")
                                st.error(f"同期に失敗しました: {e}")
                    else:
                        st.error("タイトルと、URLまたはファイルは必須です。")

                if st.button("キャンセル", width='stretch'):
                    st.session_state.adding_material = False
                    st.rerun()

        # --- B. 詳細表示画面 ---
        elif st.session_state.get('selected_material_idx') is not None:
            idx = st.session_state.selected_material_idx
            if idx in df.index:
                data = df.loc[idx]
                st.subheader(data["タイトル"])
                st.caption(f"📍 {data['大カテゴリー']} > {data['小カテゴリー']} | 👤 登録: {data['登録者']}")

                with st.container(border=True):
                    if data["タイプ"] == "URL":
                        st.success(f"🔗 URL: {data['URL']}")
                        st.link_button("🌐 リンク先を開く", data["URL"], width='stretch')
                    else:
                        f_path = os.path.join(STORAGE_DIR, data["ファイル名"])
                        if os.path.exists(f_path):
                            ext = os.path.splitext(data["ファイル名"])[1].lower()
                            if ext == ".pdf":
                                display_pdf(f_path)
                            elif ext in [".docx", ".doc", ".pptx", ".ppt"]:
                                st.info(f"{ext.replace('.', '').upper()}ファイルはプレビュー非対応です。ダウンロードしてください。")
                                with open(f_path, "rb") as f:
                                    st.download_button(f"📥 ダウンロード ({ext.replace('.', '').upper()})",
                                                       f, file_name=data["ファイル名"], width='stretch')
                        else:
                            st.error("ファイルが見つかりません。")

                # 管理権限または本人のみ削除可能
                if is_admin or data["登録者"] == u_name:
                    st.divider()
                    if st.button("🗑️ この資料を削除して同期", type="secondary", width='stretch'):
                        with st.spinner("削除・同期中..."):
                            # 実ファイルの削除
                            if data["タイプ"] == "FILE":
                                f_real_path = os.path.join(STORAGE_DIR, data["ファイル名"])
                                if os.path.exists(f_real_path):
                                    os.remove(f_real_path)

                            # CSVから削除して保存
                            df = df.drop(idx)
                            df.to_csv(CSV_FILE, index=False, encoding="utf_8_sig")

                            # 削除後の同期実行
                            try:
                                if "github_sync_engine" in globals():
                                    github_sync_engine(CSV_FILE, mode="upload")
                                elif "sync_user_assets" in globals():
                                    sync_user_assets(u_id, mode="upload", scope="drive")
                                st.success("資料を削除し、クラウドと同期しました。")
                                time.sleep(1)
                            except Exception as e:
                                st.error(f"削除後の同期に失敗しました: {e}")

                            st.session_state.selected_material_idx = None
                            st.rerun()
        else:
            st.info("📂 左のフォルダから資料を選択してください。")
# ==========================================
#　検索関連
# ==========================================
def show_search_page():
    st.title("🔍 P-QUEST 統合検索システム")

    # 検索対象ファイルの設定
    target_csvs = {
        "forum_master.csv": "💬 掲示板",
        "materials.csv": "📚 資料マスター",
        "questions.csv": "📝 問題データ"
    }
    pdf_cache_dir = os.path.join(OUT_DATA_DIR, "study", ".pdf_cache")

    # --- レイアウト: 2カラム (メイン検索 | トレンド) ---
    col_main, col_rank = st.columns([3, 1])

    with col_main:
        # 検索入力
        search_query = st.text_input("検索キーワードを入力", placeholder="調べたい用語を入力してEnter", key="search_input")

        if search_query:
            # 履歴の保存
            save_search_log(search_query)

            # 検索実行
            results = []

            # 1. CSV検索
            for filename, label in target_csvs.items():
                path = os.path.join(IN_DATA_DIR, filename)
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf_8_sig", errors="ignore") as f:
                            reader = csv.reader(f)
                            for i, row in enumerate(reader, 1):
                                line_text = " | ".join(row)
                                if search_query.lower() in line_text.lower():
                                    results.append({
                                        "種別": label,
                                        "場所": f"{filename} (L{i})",
                                        "内容抜粋": line_text
                                    })
                    except:
                        pass

            # 2. PDFキャッシュ検索
            if os.path.exists(pdf_cache_dir):
                for file in os.listdir(pdf_cache_dir):
                    if search_query.lower() in file.lower():
                        results.append({
                            "種別": "📄 PDF資料",
                            "場所": ".pdf_cache",
                            "内容抜粋": f"ファイル名: {file}"
                        })

            # 結果表示
            if results:
                st.success(f"{len(results)} 件のヒットがありました。")
                df_res = pd.DataFrame(results)
                st.dataframe(df_res, width='stretch', hide_index=True)
            else:
                st.error("一致する情報が見つかりませんでした。")

    with col_rank:
        st.markdown("### 🔥 検索トレンド")
        ranking = get_search_ranking()
        if ranking:
            for i, (word, freq) in enumerate(ranking, 1):
                # クリックしたら検索される仕組みをボタンで再現
                if st.button(f"{i}. {word} ({freq}回)", key=f"rank_{i}", width='stretch'):
                    # クエリをセットして再実行するためにsession_stateを利用
                    st.session_state.search_input = word
                    st.rerun()
        else:
            st.write("履歴がありません")

    st.divider()
    if st.button("🏠 メインメニューへ戻る", width='stretch'):
        st.session_state.page = "main"
        st.rerun()
def save_search_log(query):
    """個人の検索履歴を保存（assets/users/ID/search_history.csv）"""
    if 'user' not in st.session_state: return

    user_id = st.session_state['user']['id']
    user_dir = os.path.join(ASSETS_DIR, "users", str(user_id))
    os.makedirs(user_dir, exist_ok=True)
    log_path = os.path.join(user_dir, "search_history.csv")

    with open(log_path, "a", encoding="utf_8_sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), query])
def get_search_ranking():
    """全ユーザーの履歴を集計して上位10件を返す"""
    all_queries = []
    users_base = os.path.join(ASSETS_DIR, "users")

    if os.path.exists(users_base):
        for uid in os.listdir(users_base):
            log_path = os.path.join(users_base, uid, "search_history.csv")
            if os.path.exists(log_path):
                try:
                    with open(log_path, "r", encoding="utf_8_sig") as f:
                        reader = csv.reader(f)
                        for row in reader:
                            if len(row) >= 2: all_queries.append(row[1])
                except:
                    pass

    return Counter(all_queries).most_common(10)
# ==========================================
#　シミュレーション関連
# ==========================================
def show_simulation_page():
    # サブページの初期化
    if 'sub_page' not in st.session_state:
        st.session_state['sub_page'] = 'menu'

    # 1. メニュー画面
    if st.session_state['sub_page'] == 'menu':
        st.markdown("## 🎮 シミュレーション・トレーニング")
        st.write("トレーニングしたい項目を選択してください。")

        col1, col2, col3 = st.columns(3)

        with col1:
            with st.container(border=True):
                st.subheader("💊 持参薬鑑別")
                st.write("お薬手帳と現物を確認し、鑑別報告書を作成する練習です。")
                if st.button("持参薬鑑別を始める", width='stretch', type="primary"):
                    st.session_state['sub_page'] = 'kanbetsu'
                    st.rerun()

        with col2:
            with st.container(border=True):
                st.subheader("🧪 レジメン監査")
                st.write("プロトコルに基づき、抗がん剤の処方監査を練習します。")
                if st.button("レジメン監査を始める", width='stretch', type="primary"):
                    st.session_state['sub_page'] = 'regimen'
                    st.rerun()

        with col3:
            with st.container(border=True):
                st.subheader("📈 TDM解析練習")
                st.write("VCM/TEICの血中濃度予測と初期投与設計を練習します。")
                if st.button("TDM練習を始める", width='stretch', type="primary"):
                    st.session_state['sub_page'] = 'tdm_practice'
                    st.rerun()

        st.divider()
        if st.button("🏠 メインメニューへ戻る"):
            st.session_state['page'] = 'main'
            st.rerun()

    # 各ページへのルーティング
    elif st.session_state['sub_page'] == 'kanbetsu':
        show_kanbetsu_practice()
    elif st.session_state['sub_page'] == 'regimen':
        show_regimen_simulation()
    elif st.session_state['sub_page'] == 'tdm_practice':
        show_tdm_simulation()
def show_kanbetsu_practice():
    # --- 1. 厳格なユーザー特定 ---
    if 'user' not in st.session_state or not st.session_state['user'].get('id'):
        st.error("❌ ログイン情報が確認できません。一度ログアウトして再度ログインしてください。")
        if st.button("ログイン画面へ"):
            st.session_state.clear()
            st.rerun()
        return

    user_id = st.session_state['user']['id']
    user_dir = f"assets/users/{user_id}"

    if not os.path.exists(user_dir):
        os.makedirs(user_dir, exist_ok=True)

    st.markdown("### 💊 持参薬鑑別トレーニング")

    # --- 2. データの読み込み (文字化け・KeyError対策版) ---
    @st.cache_data
    def load_data():
        m_path = "assets/spread_data/drug_master.csv"
        # 鑑別用のケースファイル。シミュレーションと共通化している場合はファイル名に注意
        c_path = "assets/spread_data/kanbetsu_cases.csv"

        # BOM付きUTF-8(Excel/PyCharm)を安全に読み込むための encoding='utf-8-sig'
        def safe_read_csv(path):
            if os.path.exists(path):
                tmp_df = pd.read_csv(path, encoding="utf_8_sig")
                # カラム名に含まれるBOMや空白、引用符を徹底的に掃除
                tmp_df.columns = tmp_df.columns.str.strip().str.replace('"', '').str.replace("'", "")
                return tmp_df
            return pd.DataFrame()

        m_df = safe_read_csv(m_path)
        if m_df.empty:
            m_df = pd.DataFrame(columns=["品名"])

        c_df = safe_read_csv(c_path)
        return m_df, c_df

    master_df, cases_df = load_data()

    if cases_df.empty:
        st.error("症例データ(kanbetsu_cases.csv)が見つからないか、空です。")
        return

    # --- 3. 患者選択と状態管理 ---
    # ここで cases_df["case_id"] の KeyError を防ぐため、str.strip() 済みのカラムを使用
    target_id = st.sidebar.selectbox(
        "演習する症例を選択",
        options=cases_df["case_id"].tolist(),
        format_func=lambda x: f"ID:{x}"
    )

    if "last_case_id" not in st.session_state or st.session_state.last_case_id != target_id:
        st.session_state.target_med_idx = 0
        st.session_state.last_case_id = target_id
        st.session_state.show_results = False
        # ウィジェットのキーをリセット
        for key in list(st.session_state.keys()):
            if any(key.startswith(prefix) for prefix in ["sb_", "ds_", "us_", "dy_", "rm_", "cm_"]):
                del st.session_state[key]

    # 症例の抽出
    selected_case = cases_df[cases_df["case_id"] == target_id].iloc[0]

    # 鑑別データ構造の解析 (handbooksカラム)
    parts = selected_case["handbooks"].split(",")
    hospital_name = parts[0]
    raw_meds = parts[1].split("/")

    parsed_handbook = []
    for m_str in raw_meds:
        m = m_str.split(":")
        if len(m) >= 5:
            drug_full = m[0]
            drug_name = drug_full.split(".", 1)[1] if "." in drug_full else drug_full
            parsed_handbook.append({
                "name": drug_name.strip(),
                "dose": m[1].strip(),
                "usage": m[2].strip(),
                "days": m[3].strip(),
                "stock": m[4].strip()
            })

    # --- 4. 上部UI：手帳参照と現物確認 ---
    col_left, col_right = st.columns([1, 1])
    with col_left:
        st.markdown(
            f'<div style="background-color: white; padding: 10px; border: 1px solid #ccc; border-radius: 5px; color: #333; font-family: \'MS Gothic\', sans-serif;"><b>{selected_case["patient_name"]} 様</b> ({hospital_name})</div>',
            unsafe_allow_html=True)
        for i, med in enumerate(parsed_handbook):
            bg = "#f0f8ff" if i == st.session_state.target_med_idx else "transparent"
            st.markdown(
                f'<div style="background-color: {bg}; border-bottom: 1px solid #eee; padding: 4px; font-size: 0.8em; color: #333;">{i + 1}) {med["name"]} {med["dose"]} 【{med["usage"]}】</div>',
                unsafe_allow_html=True)

    with col_right:
        curr_idx = st.session_state.target_med_idx
        target_med = parsed_handbook[curr_idx]
        st.info(f"現物確認中：**{target_med['name']}**")
        c1, c2, c3 = st.columns([1, 1.5, 1])
        if c1.button("⬅️ 前へ", width="stretch") and curr_idx > 0:
            st.session_state.target_med_idx -= 1
            st.rerun()
        c2.write(f"<center>{curr_idx + 1} / {len(parsed_handbook)}剤目</center>", unsafe_allow_html=True)
        if c3.button("次へ ➡️", width="stretch") and curr_idx < len(parsed_handbook) - 1:
            st.session_state.target_med_idx += 1
            st.rerun()

        # アイコン表示 (残薬数に応じて表示)
        try:
            stock_num = int(target_med['stock'])
        except:
            stock_num = 0

        icon = "💊" if "カプセル" in target_med['name'] else "⚪"
        icons_html = "".join(
            [f"<span style='font-size: 20px;'>{icon}</span>" + ("<br>" if (j + 1) % 10 == 0 else "") for j in
             range(stock_num)])
        st.markdown(
            f'<div style="background-color: #f8f9fa; padding: 10px; border: 1px solid #ddd; border-radius: 10px; text-align: center; min-height: 120px;">{icons_html}</div>',
            unsafe_allow_html=True)

    st.divider()

    # --- 5. 入力グリッド ---
    st.markdown("#### 【鑑別登録】")

    def calc_update(idx, mode):
        try:
            def get_val(key):
                s = st.session_state.get(key, "0")
                if not s: return 0.0
                return float(''.join(filter(lambda x: x.isdigit() or x == '.', str(s))))

            dose = get_val(f"ds_{idx}")
            if mode == "days":
                st.session_state[f"rm_{idx}"] = str(int(dose * get_val(f"dy_{idx}")))
            elif mode == "rem":
                if dose > 0:
                    st.session_state[f"dy_{idx}"] = str(int(get_val(f"rm_{idx}") / dose))
        except:
            pass

    usage_list = [
        "", "1日1回起床時", "1日1回朝食前", "1日1回朝食直前", "1日1回朝食直後", "1日1回朝食後",
        "1日1回昼食前", "1日1回昼食直後", "1日1回昼食後", "1日1回夕食前", "1日1回夕食直前", "1日1回夕食直後", "1日1回夕食後",
        "1日1回就寝前", "1日1回空腹時", "1日2回朝食前と就寝前", "1日2回朝食後と就寝前", "1日2回朝昼食前", "1日2回朝昼食後",
        "1日2回朝夕食前", "1日2回朝夕食直前", "1日2回朝夕食直後", "1日2回朝夕食後", "1日2回昼夕食前", "1日2回昼夕食後",
        "1日2回夕食前と就寝前", "1日2回夕食後と就寝前", "1日3回朝昼夕食前", "1日3回朝昼夕食直前", "1日3回朝昼夕食直後", "1日3回朝昼夕食後",
        "1日3回朝食後・昼食後・就寝前", "1日3回朝食後・夕食後・就寝前", "1日4回朝昼夕食前と就寝前", "1日4回朝昼夕食後と就寝前",
        "頓用(疼痛時)", "頓用(発熱時)", "頓用(不眠時)", "頓用(便秘時)", "頓用(発作時)", "1日1回貼付", "1日2回貼付", "1日1回外用"
    ]

    h_cols = st.columns([0.5, 3.0, 0.8, 1.8, 0.7, 0.7, 1.5])
    for col, label in zip(h_cols, ["No", "薬品名", "1日量", "用法", "日数", "残数", "全判定"]):
        col.write(f"**{label}**")

    total_error_cells = 0
    mistake_log_details = []

    for i in range(len(parsed_handbook)):
        ans = parsed_handbook[i]
        cols = st.columns([0.5, 3.0, 0.8, 1.8, 0.7, 0.7, 1.5])
        cols[0].write(f"{i + 1}")

        u_name = cols[1].selectbox(f"drug_{i}", options=[""] + master_df["品名"].tolist(), label_visibility="collapsed",
                                   key=f"sb_{i}")
        u_dose = cols[2].text_input("量", label_visibility="collapsed", key=f"ds_{i}")
        u_usage = cols[3].selectbox("用", options=usage_list, label_visibility="collapsed", key=f"us_{i}")
        u_days = cols[4].text_input("日", label_visibility="collapsed", key=f"dy_{i}", on_change=calc_update,
                                    args=(i, "days"))
        u_rem = cols[5].text_input("残", label_visibility="collapsed", key=f"rm_{i}", on_change=calc_update,
                                   args=(i, "rem"))

        if st.session_state.get("show_results"):
            def norm(v):
                val = str(v).strip().replace("錠", "").replace("g", "")
                return val if val != "" else "EMPTY_VALUE_ERROR"

            err_list = []
            if u_name != ans["name"]: err_list.append("薬")
            if norm(u_dose) != norm(ans["dose"]): err_list.append("量")
            if u_usage != ans["usage"]: err_list.append("法")
            if norm(u_days) != norm(ans["days"]): err_list.append("日")
            if norm(u_rem) != norm(ans["stock"]): err_list.append("残")

            if not err_list:
                cols[6].success("✅ Clear")
            else:
                cols[6].error(f"❌ {' '.join(err_list)}")
                total_error_cells += len(err_list)
                mistake_log_details.append(f"Rp{i + 1}:{''.join(err_list)}")

    if st.button("🏁 判定して記録を保存", width="stretch", type="primary"):
        st.session_state.show_results = True
        log_entry = pd.DataFrame([{
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "case_id": target_id,
            "mistake_count": total_error_cells,
            "details": "|".join(mistake_log_details)
        }])

        log_file = f"assets/users/{user_id}/kanbetsu_history.csv"
        # 保存時も utf_8_sig で保存することで、次に開く時も文字化けしない
        log_entry.to_csv(log_file, mode='a', header=not os.path.exists(log_file), index=False, encoding="utf_8_sig")
        st.rerun()
def show_regimen_simulation():
    # --- 1. スタイル定義 ---
    st.markdown("""
        <style>
        .matrix-table { width: 100%; border-collapse: collapse; font-size: 0.8rem; background-color: white; table-layout: fixed; }
        .matrix-table th, .matrix-table td { border: 1px solid #666 !important; padding: 4px; text-align: center; }
        .row-label { background-color: #e0e0e0 !important; font-weight: bold; text-align: left !important; width: 150px; }
        .sub-label { background-color: #f9f9f9 !important; text-align: left !important; padding-left: 10px !important; width: 120px; }
        .header-dark { background-color: #444 !important; color: white !important; }
        .header-gray { background-color: #eee !important; font-weight: bold; }
        .mark-dot { color: blue !important; font-weight: bold; font-size: 1.1rem; }
        .mark-star { color: orange !important; font-weight: bold; font-size: 1.1rem; }
        .desc-box { font-size: 0.75rem; color: #555; background-color: #f0f2f6; padding: 10px; border-radius: 5px; margin-top: 10px; }
        </style>
    """, unsafe_allow_html=True)

    # --- 2. データロード ---
    current_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(current_dir, "assets", "spread_data")
    # 集約型CSVを使用
    df_cases = read_master_csv(os.path.join(data_dir, "regimen_cases.csv"), encoding="utf-8")

    # 患者選択
    patient_names = df_cases['patient_name'].unique().tolist()
    selected_name = st.sidebar.selectbox("患者氏名", patient_names)

    # 対象患者の全薬剤データを取得
    patient_data = df_cases[df_cases['patient_name'] == selected_name]
    case = patient_data.iloc[0]  # 身体情報は最初の1行から取得
    p_id = str(case['case_id'])

    # --- 3. 最上部：医師連絡 / カルテメモ ---
    st.error(f"📋 **医師連絡 / カルテメモ**\n\n{case['memo'] if pd.notna(case['memo']) else '特記事項なし'}")

    # --- 4. セッション管理 ---
    for key in [f"audit_mark_{p_id}", f"audit_memo_{p_id}", f"check_mark_{p_id}", f"check_memo_{p_id}"]:
        if key not in st.session_state: st.session_state[key] = ""
    if f"show_cust_{p_id}" not in st.session_state: st.session_state[f"show_cust_{p_id}"] = False

    # 各薬剤のカスタム比率（％）を初期化
    for _, drug in patient_data.iterrows():
        k = f"r_{p_id}_{drug['drug_name']}"
        if k not in st.session_state:
            st.session_state[k] = float(drug['cust_curr'])

    # --- 5. 操作パネル ---
    col1, col2 = st.columns(2)
    with col1:
        st.markdown("**🖋️ 判定入力**")
        st.selectbox("監査 判定", ["", "●", "★"], key=f"sel_a_{p_id}")
        st.text_input("監査 備考", key=f"mem_a_{p_id}")
        st.selectbox("当日確認 判定", ["", "●", "★"], key=f"sel_c_{p_id}")
        st.text_input("当日 備考", key=f"mem_c_{p_id}")
        if st.button("反映"):
            st.session_state[f"audit_mark_{p_id}"] = st.session_state[f"sel_a_{p_id}"]
            st.session_state[f"audit_memo_{p_id}"] = st.session_state[f"mem_a_{p_id}"]
            st.session_state[f"check_mark_{p_id}"] = st.session_state[f"sel_c_{p_id}"]
            st.session_state[f"check_memo_{p_id}"] = st.session_state[f"mem_c_{p_id}"]
            st.rerun()
    with col2:
        st.markdown("**⚙️ レジメンカスタム**")
        if st.button("設定を開く/閉じる"):
            st.session_state[f"show_cust_{p_id}"] = not st.session_state[f"show_cust_{p_id}"]
            st.rerun()
        if st.session_state[f"show_cust_{p_id}"]:
            for _, drug in patient_data.iterrows():
                k = f"r_{p_id}_{drug['drug_name']}"
                st.session_state[k] = st.number_input(f"{drug['drug_name']} (%)", value=st.session_state[k],
                                                      key=f"num_{k}")

    # --- 6. 日付・Day設定 ---
    prev_label, today_label, next_label = "前回", "2/20", "2/21 (明日)"

    # CSVのcycle_daysを「今日のDay数」として取得
    today_day_count = case['cycle_days']
    today_day_val = f"Day {today_day_count}"

    # --- 7. 計算関数 ---
    def calc_bsa(w, h):
        return 0.007184 * (w ** 0.425) * (h ** 0.725)

    def calc_ccr(age, w, cre, sex):
        res = ((140 - age) * w) / (72 * cre)
        return res * 0.85 if sex == '女' else res

    def get_reco_mg(drug_row, weight, cre):
        base = float(drug_row['base_dose'])
        if drug_row['calc_type'] == 'bsa':
            return base * calc_bsa(weight, drug_row['height'])
        if drug_row['calc_type'] == 'calvert':
            ccr = calc_ccr(drug_row['age'], weight, cre, drug_row['sex'])
            return base * (min(ccr, 125) + 25)
        return base

    # --- 8. HTML構築 ---
    h = "<table class='matrix-table'>"
    h += f"<tr class='header-dark'><th colspan='2'>日付</th><th>{prev_label}</th><th>{today_label}</th><th>{next_label}</th></tr>"

    # day行の修正：今日はDay [cycle_days]、明日はDay 1
    h += f"<tr class='header-gray'><th colspan='2'>day</th><td>Day 1</td><td>{today_day_val}</td><td>Day 1</td></tr>"

    h += f"<tr><td colspan='2' class='row-label'>監査判定</td><td></td><td></td><td><span class='mark-dot'>{st.session_state[f'audit_mark_{p_id}']}</span></td></tr>"
    h += f"<tr><td colspan='2' class='row-label'>備考 (監査)</td><td></td><td></td><td>{st.session_state[f'audit_memo_{p_id}']}</td></tr>"
    h += f"<tr><td colspan='2' class='row-label'>当日確認</td><td></td><td></td><td><span class='mark-star'>{st.session_state[f'check_mark_{p_id}']}</span></td></tr>"
    h += f"<tr><td colspan='2' class='row-label'>備考 (当日)</td><td></td><td></td><td>{st.session_state[f'check_memo_{p_id}']}</td></tr>"

    h += "<tr class='header-gray'><td colspan='5' style='text-align:left; padding-left:10px;'>【身体情報】</td></tr>"
    h += f"<tr><td colspan='2' class='sub-label'>体重 (kg) / Cre</td><td>{case['weight_prev']} / {case['cre_prev']}</td><td></td><td>{case['weight_curr']} / {case['cre_curr']}</td></tr>"
    h += f"<tr><td colspan='2' class='sub-label'>BSA (m²)</td><td>{calc_bsa(case['weight_prev'], case['height']):.2f}</td><td></td><td>{calc_bsa(case['weight_curr'], case['height']):.2f}</td></tr>"

    for _, drug in patient_data.iterrows():
        # 推奨量(100%)の算出
        reco_prev_100 = get_reco_mg(drug, drug['weight_prev'], drug['cre_prev'])
        reco_curr_100 = get_reco_mg(drug, drug['weight_curr'], drug['cre_curr'])

        # カスタム比率適用後の推奨
        c_ratio_curr = st.session_state[f"r_{p_id}_{drug['drug_name']}"]
        reco_final_curr = reco_curr_100 * (c_ratio_curr / 100)
        reco_final_prev = reco_prev_100 * (drug['cust_prev'] / 100)

        # 実際のOrder量
        prev_order = drug['order_prev']
        curr_order = drug['order_curr']

        # パーセンテージ計算
        p_ratio_prev = (prev_order / reco_prev_100 * 100) if reco_prev_100 > 0 else 0
        p_ratio_curr = (curr_order / reco_curr_100 * 100) if reco_curr_100 > 0 else 0
        s_ratio_prev = (prev_order / reco_final_prev * 100) if reco_final_prev > 0 else 0
        s_ratio_curr = (curr_order / reco_final_curr * 100) if reco_final_curr > 0 else 0

        # 単位ラベル
        unit = "AUC" if drug['calc_type'] == 'calvert' else "mg/m²"
        dose_label = f"{drug['base_dose']} {unit}"

        h += f"<tr class='header-gray'><td colspan='5' style='text-align:left; padding-left:10px;'>【{drug['drug_name']}】</td></tr>"
        h += f"<tr><td rowspan='3' class='row-label'>投与量確認</td><td class='sub-label'>設定用量</td><td>{dose_label}</td><td></td><td>{dose_label}</td></tr>"
        h += f"<tr><td class='sub-label'>推奨 (mg)</td><td>{reco_prev_100:.1f} ({p_ratio_prev:.1f}%)</td><td></td><td>{reco_curr_100:.1f} ({p_ratio_curr:.1f}%)</td></tr>"
        h += f"<tr><td class='sub-label'>Order (mg)</td><td>{prev_order:.1f} ({s_ratio_prev:.1f}%)</td><td></td><td>{curr_order:.1f} ({s_ratio_curr:.1f}%)</td></tr>"

    h += "</table>"
    st.markdown(h, unsafe_allow_html=True)

    # --- 9. 説明追記 ---
    st.markdown("""
        <div class='desc-box'>
            <strong>【パーセンテージの定義】</strong><br>
            ・<strong>推奨量(mg)の隣</strong>：標準量(100% dose)の推奨量に対して、実際のオーダー量が何％にあたるかを表示。<br>
            ・<strong>Order(mg)の隣</strong>：カスタム設定(○○% dose)で算出された推奨量に対して、実際のオーダー量が何％にあたるかを表示。
        </div>
    """, unsafe_allow_html=True)

    st.divider()
# ==========================================
# TDMシミュレーション
# ==========================================
def model_2comp_infusion(y, t, k10, k12, k21, v1, r_inf):
    C1, C2 = y
    dc1dt = (r_inf / v1) - (k10 + k12) * C1 + k21 * C2
    dc2dt = k12 * C1 - k21 * C2
    return [dc1dt, dc2dt]
def solve_pk_single(dose_df, pk, max_t):
    t_eval = np.arange(0, float(max_t) + 0.5, 0.5)
    # 最終的な濃度を入れる箱（0で初期化）
    total_conc = np.zeros_like(t_eval)

    # パラメータの取り出し
    k10, k12, k21, v1 = pk['k10'], pk['k12'], pk['k21'], pk['V1']

    # 2コンパートメントモデルの解析解（点滴静注）に必要な定数を計算
    sum_k = k10 + k12 + k21
    prod_k = k10 * k21
    alpha = 0.5 * (sum_k + np.sqrt(sum_k ** 2 - 4 * prod_k))
    beta = 0.5 * (sum_k - np.sqrt(sum_k ** 2 - 4 * prod_k))

    A = (alpha - k21) / (v1 * (alpha - beta))
    B = (k21 - beta) / (v1 * (alpha - beta))

    # 全ての投与指示をループして「重ね掛け」
    for _, d in dose_df.iterrows():
        # --- ここからガードレール ---
        # 必須項目がNaN（空）または不完全な場合は、この行の計算をスキップする
        try:
            if pd.isna(d['1回量(mg)']) or pd.isna(d['回数']) or pd.isna(d['rel_t']) or pd.isna(d['投与時間(h)']):
                continue

            # 数値変換を試みる（ここで失敗しても計算が止まらないようにする）
            dose_amt = float(d['1回量(mg)'])
            inf_time = float(d['投与時間(h)'])
            rel_t = float(d['rel_t'])
            num_doses = int(float(d['回数']))
            interval = float(d['投与間隔(h)']) if not pd.isna(d['投与間隔(h)']) else 0

            # 意味のないデータ（1回量0や回数0）は無視
            if dose_amt <= 0 or num_doses <= 0 or inf_time <= 0:
                continue
        except (ValueError, TypeError):
            # 万が一数値変換に失敗しても、エラーを出さずに次の行へ
            continue
        # --- ここまでガードレール ---

        r_inf = dose_amt / inf_time
        t_inf = inf_time

        for n in range(num_doses):
            t_start = rel_t + n * interval

            # 各時間点での濃度を計算して足す
            for i, t in enumerate(t_eval):
                dt = t - t_start
                if dt <= 0:
                    continue  # まだ投与前

                # 点滴中と点滴終了後で式を分ける
                if dt <= t_inf:
                    # 点滴中
                    c = (r_inf * A / alpha * (1 - np.exp(-alpha * dt)) +
                         r_inf * B / beta * (1 - np.exp(-beta * dt)))
                else:
                    # 点滴終了後
                    c = (r_inf * A / alpha * (1 - np.exp(-alpha * t_inf)) * np.exp(-alpha * (dt - t_inf)) +
                         r_inf * B / beta * (1 - np.exp(-beta * t_inf)) * np.exp(-beta * (dt - t_inf)))

                total_conc[i] += c

    return t_eval, total_conc
def solve_vcm_yasuhara_mc(dose_df, weight, ccr, max_t, n_sim=10):
    t_eval = np.arange(0, float(max_t) + 0.5, 0.5)
    tv_cl = (0.797 * ccr) * 0.06 if ccr < 85 else 4.06 * ((weight / 55) ** 0.68)
    tv_vss = 60.7 * (weight / 55)
    tv_k12, tv_k21 = 0.525, 0.213
    om = {'CL': 0.385, 'Vss': 0.254, 'K21': 0.286}
    cl_sims = tv_cl * np.random.lognormal(-(om['CL'] ** 2) / 2, om['CL'], n_sim)
    vss_sims = tv_vss * np.random.lognormal(-(om['Vss'] ** 2) / 2, om['Vss'], n_sim)
    k21_sims = tv_k21 * np.random.lognormal(-(om['K21'] ** 2) / 2, om['K21'], n_sim)
    all_results = []
    for s in range(n_sim):
        v1_s = vss_sims[s] * (k21_sims[s] / (tv_k12 + k21_sims[s]))
        pk_s = {'k10': cl_sims[s] / v1_s, 'k12': tv_k12, 'k21': k21_sims[s], 'V1': v1_s}
        _, c = solve_pk_single(dose_df, pk_s, max_t)
        all_results.append(c)
    return t_eval, np.array(all_results), {'CL': tv_cl, 'Vss': tv_vss, 'k12': tv_k12, 'k21': tv_k21, 'om': om}
def solve_teic_nakayama_mc(dose_df, weight, ccr, max_t, n_sim=10):
    t_eval = np.arange(0, float(max_t) + 0.5, 0.5)
    tv_cl = 0.00498 * ccr + 0.00426 * weight
    tv_v1 = 10.4  # 中央容積は固定値
    tv_k12 = 0.380
    tv_k21 = 0.0485
    om = {'CL': 0.221, 'V1': 0.267, 'K21': 0.245}
    cl_sims = tv_cl * np.random.lognormal(-(om['CL'] ** 2) / 2, om['CL'], n_sim)
    v1_sims = tv_v1 * np.random.lognormal(-(om['V1'] ** 2) / 2, om['V1'], n_sim)
    k21_sims = tv_k21 * np.random.lognormal(-(om['K21'] ** 2) / 2, om['K21'], n_sim)
    all_results = []
    for s in range(n_sim):
        k10_s = cl_sims[s] / v1_sims[s]
        pk_s = {
            'k10': k10_s,
            'k12': tv_k12,
            'k21': k21_sims[s],
            'V1': v1_sims[s]
        }
        # solve_pk_single は内部で y0 = [0, 0] から開始するため、
        # 正しい初期値 0 からのシミュレーションになります。
        _, c_profile = solve_pk_single(dose_df, pk_s, max_t)
        all_results.append(c_profile)
    return t_eval, np.array(all_results), {'CL': tv_cl, 'V1': tv_v1, 'k12': tv_k12, 'k21': tv_k21, 'om': om}
def show_tdm_simulation():
    # Session State の維持
    if "dose_h" not in st.session_state:
        st.session_state.dose_h = pd.DataFrame(columns=["Day", "時刻", "1回量(mg)", "投与時間(h)", "投与間隔(h)", "回数", "rel_t"])
    if "obs_h" not in st.session_state:
        st.session_state.obs_h = pd.DataFrame(columns=["Day", "時刻", "実測値", "rel_t"])
    if "patient_info" not in st.session_state:
        st.session_state.patient_info = {"drug": "VCM (Yasuhara)", "age": 70, "weight": 60, "scr": 0.8}
    if "calc_ready" not in st.session_state:
        st.session_state.calc_ready = False

    def sync_time(df):
        # 入力中のNone対策: 必要な列がない、または中身が空ならそのまま返す
        if df is None or (isinstance(df, pd.DataFrame) and df.empty): return df
        if st.session_state.dose_h.empty: return df
        try:
            # 常に dose_h の 有効な1 行目を絶対的な基準（0時間）にする
            base_df = st.session_state.dose_h.dropna(subset=['Day', '時刻'])
            if base_df.empty: return df
            base_row = base_df.iloc[0]
            base_t = datetime.datetime.strptime(f"{int(base_row['Day'])} {base_row['時刻']}", "%d %H:%M")

            df['rel_t'] = df.apply(
                lambda r: (datetime.datetime.strptime(f"{int(r['Day'])} {r['時刻']}", "%d %H:%M") - base_t).total_seconds() / 3600
                if pd.notna(r['Day']) and pd.notna(r['時刻']) else np.nan,
                axis=1)
        except:
            pass
        return df

    # サイドバー：症例読み込み機能
    with st.sidebar:
        st.header("📂 症例選択")
        path_p, path_d, path_o = "assets/spread_data/tdm_patients.csv", "assets/spread_data/tdm_doses.csv", "assets/spread_data/tdm_observations.csv"
        if os.path.exists(path_p):
            df_p_all = pd.read_csv(path_p)
            selected_case = st.selectbox("症例を選択", df_p_all['CaseID'].unique())
            if st.button("症例データを読み込む"):
                p_match = df_p_all[df_p_all['CaseID'] == selected_case].iloc[0]
                st.session_state.patient_info = {
                    "drug": "VCM (Yasuhara)" if "VCM" in str(p_match['Drug']) else "TEIC (Nakayama)",
                    "age": int(p_match['Age']), "weight": float(p_match['Weight']), "scr": float(p_match['sCr'])}
                if os.path.exists(path_d):
                    d_all = pd.read_csv(path_d)
                    d_rows = d_all[d_all['CaseID'] == selected_case]
                    st.session_state.dose_h = pd.DataFrame(
                        {"Day": d_rows['Day'], "時刻": d_rows['Time'], "1回量(mg)": d_rows['Amount'],
                         "投与時間(h)": d_rows['InfTime'], "投与間隔(h)": d_rows['Interval'],
                         "回数": d_rows['Count']}).reset_index(drop=True)
                if os.path.exists(path_o):
                    o_all = pd.read_csv(path_o)
                    o_rows = o_all[o_all['CaseID'] == selected_case]
                    st.session_state.obs_h = pd.DataFrame(
                        {"Day": o_rows['Day'], "時刻": o_rows['Time'], "実測値": o_rows['Value']}).reset_index(drop=True)

                st.session_state.dose_h = sync_time(st.session_state.dose_h)
                st.session_state.obs_h = sync_time(st.session_state.obs_h)
                st.session_state.calc_ready = False
                st.rerun()

        st.divider()
        st.header("👤 患者パラメータ")
        p = st.session_state.patient_info
        drug_choice = st.radio("採用モデル", ["VCM (Yasuhara)", "TEIC (Nakayama)"], index=0 if "VCM" in p['drug'] else 1)
        age, weight, scr = st.number_input("年齢", 1, 120, p['age']), st.number_input("体重(kg)", 10, 150,
                                                                                    int(p['weight'])), st.number_input(
            "sCr(mg/dL)", 0.1, 10.0, p['scr'])
        ccr = (((140 - age) * weight) / (72 * max(scr, 0.6)))

        st.divider()
        show_pop, show_ci, show_bay = st.checkbox("母集団平均を表示", True), st.checkbox("95%信頼区間を表示", True), st.checkbox(
            "ベイズ推定を表示", True)
        x_max = st.slider("表示時間(h)", 24, 336, 120)

        # 【修正：計算ボタン】
        if st.button("🚀 計算実行", width="stretch"):
            # 1. エディタから最新のDataFrameを取得し、時間に同期させる
            st.session_state.dose_h = sync_time(st.session_state.current_dose_df)
            st.session_state.obs_h = sync_time(st.session_state.current_obs_df)
            # 2. 計算フラグをON
            st.session_state.calc_ready = True
            st.rerun()

    # メイン画面：入力エディタ
    c1, c2 = st.columns(2)
    amount_list = list(range(0, 3050, 50))
    time_list = [f"{h:02d}:{m:02d}" for h in range(24) for m in [0, 30]]

    with c1:
        st.subheader("💉 投与スケジュール")
        # 戻り値を temporary な変数（current_dose_df）に受けることで、session_state.dose_h への即時書き込みを防ぎ、None問題を回避
        st.session_state.current_dose_df = st.data_editor(st.session_state.dose_h, key="ed_d", num_rows="dynamic",
                                                          column_config={
                                                              "Day": st.column_config.SelectboxColumn(
                                                                  options=list(range(1, 31))),
                                                              "時刻": st.column_config.SelectboxColumn(options=time_list),
                                                              "1回量(mg)": st.column_config.SelectboxColumn(
                                                                  options=amount_list),
                                                              "投与時間(h)": st.column_config.SelectboxColumn(
                                                                  options=[0.5, 1.0, 1.5, 2.0]),
                                                              "投与間隔(h)": st.column_config.SelectboxColumn(
                                                                  options=[8, 12, 24, 48]),
                                                              "回数": st.column_config.SelectboxColumn(
                                                                  options=list(range(1, 100)))
                                                          })

    with c2:
        st.subheader("🧪 TDM実測値")
        st.session_state.current_obs_df = st.data_editor(st.session_state.obs_h, key="ed_o", num_rows="dynamic",
                                                         column_config={
                                                             "Day": st.column_config.SelectboxColumn(
                                                                 options=list(range(1, 31))),
                                                             "時刻": st.column_config.SelectboxColumn(options=time_list)
                                                         })

    # 重い可視化・最適化ライブラリは、TDMグラフを描画するときだけ読み込む
    if st.session_state.calc_ready and not st.session_state.dose_h.empty:
        import plotly.graph_objects as go
        from scipy.optimize import minimize

        if "VCM" in drug_choice:
            t_plot, sims, base_params = solve_vcm_yasuhara_mc(st.session_state.dose_h, weight, ccr, x_max)
            v_label, v_prior_key = "Vss", "Vss"
        else:
            t_plot, sims, base_params = solve_teic_nakayama_mc(st.session_state.dose_h, weight, ccr, x_max)
            v_label, v_prior_key = "V1", "V1"

        fig = go.Figure()
        if show_ci:
            up, lo = np.percentile(sims, 97.5, axis=0), np.percentile(sims, 2.5, axis=0)
            fig.add_trace(
                go.Scatter(x=np.concatenate([t_plot, t_plot[::-1]]), y=np.concatenate([up, lo[::-1]]), fill='toself',
                           fillcolor='rgba(0,100,255,0.1)', line=dict(color='rgba(0,0,0,0)'), name="95% CI"))
        if show_pop:
            fig.add_trace(go.Scatter(x=t_plot, y=np.mean(sims, axis=0), name="母集団平均", line=dict(color='Red', width=2)))

        v_obs = st.session_state.obs_h.dropna(subset=['実測値', 'rel_t'])
        pk_bayes_final = None
        if show_bay and not v_obs.empty:
            om = base_params['om']

            def bayesian_objective(params):
                cl_ind, v_ind, k21_ind = params
                v1_ind = v_ind * (k21_ind / (base_params['k12'] + k21_ind)) if "VCM" in drug_choice else v_ind
                pk_f = {'k10': cl_ind / v1_ind, 'k12': base_params['k12'], 'k21': k21_ind, 'V1': v1_ind}
                _, cp = solve_pk_single(st.session_state.dose_h, pk_f, x_max)
                c_pred = np.interp(v_obs['rel_t'], t_plot, cp)
                err = np.sum(((v_obs['実測値'] - c_pred) ** 2) / (c_pred * 0.2 + 0.1) ** 2)
                pen = ((np.log(cl_ind) - np.log(base_params['CL'])) ** 2 / om['CL'] ** 2) + \
                      ((np.log(v_ind) - np.log(base_params[v_prior_key])) ** 2 / om[v_prior_key] ** 2) + \
                      ((np.log(k21_ind) - np.log(base_params['k21'])) ** 2 / om['K21'] ** 2)
                return err + pen

            init = [base_params['CL'], base_params[v_prior_key], base_params['k21']]
            res_b = minimize(bayesian_objective, init, bounds=[(x * 0.1, x * 10) for x in init])
            b_cl, b_v, b_k21 = res_b.x
            b_v1 = b_v * (b_k21 / (base_params['k12'] + b_k21)) if "VCM" in drug_choice else b_v
            pk_bayes_final = {'CL': b_cl, v_label: b_v, 'k21': b_k21}
            _, c_bay = solve_pk_single(st.session_state.dose_h,
                                       {'k10': b_cl / b_v1, 'k12': base_params['k12'], 'k21': b_k21, 'V1': b_v1}, x_max)
            fig.add_trace(go.Scatter(x=t_plot, y=c_bay, name="ベイズ推定", line=dict(color='orange', width=4, dash='dot')))

        if not v_obs.empty:
            fig.add_trace(go.Scatter(x=v_obs['rel_t'], y=v_obs['実測値'], mode='markers', name="実測値",
                                     marker=dict(color='red', size=12, symbol='x')))

        fig.update_layout(xaxis_title="時間 (h)", yaxis_title="濃度 (μg/mL)", template="plotly_white", height=600)
        st.plotly_chart(fig, width="stretch")

        if pk_bayes_final:
            st.subheader("📊 推定パラメータ比較")
            st.table(pd.DataFrame({"Parameter": ["CL (L/h)", f"{v_label} (L)", "k21 (1/h)"],
                                   "Population": [base_params['CL'], base_params[v_prior_key], base_params['k21']],
                                   "Bayesian": [pk_bayes_final['CL'], pk_bayes_final[v_label],
                                                pk_bayes_final['k21']]}).style.format("{:.3f}", subset=["Population",
                                                                                                        "Bayesian"]))
# ==========================================
# ==========================================
# ==========================================
#　main
# ==========================================
# ==========================================
# ==========================================


def apply_pquest_theme():
    """P-Quest 2.0: responsive, accessible visual system."""
    st.markdown(r"""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&family=Noto+Sans+JP:wght@400;500;600;700;800;900&display=swap');
    :root {
      --pq-forest:#123f38; --pq-green:#147d68; --pq-mint:#dff4ed;
      --pq-ink:#172b2a; --pq-muted:#687b78; --pq-line:#e2ebe8;
      --pq-bg:#f5f8f7; --pq-card:#ffffff; --pq-orange:#e99a45;
      --pq-shadow:0 10px 30px rgba(20,55,48,.055);
    }
    html, body, [class*="css"] { font-family:Inter,"Noto Sans JP","Yu Gothic UI",sans-serif; }
    .stApp { background:var(--pq-bg); color:var(--pq-ink); }
    [data-testid="stHeader"] { background:rgba(245,248,247,.88); backdrop-filter:blur(14px); }
    [data-testid="stToolbar"] { right:1rem; }
    .block-container { max-width:1440px; padding:2.35rem clamp(.8rem,2.5vw,2.3rem) 3.5rem; }
    h1,h2,h3,h4 { color:var(--pq-ink); letter-spacing:-.035em; font-weight:800; }
    h1 { font-size:clamp(1.75rem,3vw,2.45rem); }
    h2 { font-size:clamp(1.35rem,2.2vw,1.8rem); }
    h3 { font-size:1.18rem; }
    p, label, [data-testid="stCaptionContainer"] { color:var(--pq-muted); }
    [data-testid="stSidebar"] { background:#fff; border-right:1px solid var(--pq-line); }
    [data-testid="stSidebar"] > div:first-child { padding-top:1rem; }
    [data-testid="stVerticalBlockBorderWrapper"] {
      border:1px solid var(--pq-line)!important; border-radius:18px!important;
      background:var(--pq-card); box-shadow:var(--pq-shadow);
    }
    [data-testid="stMetric"] { background:#fff; border:1px solid var(--pq-line); border-radius:16px; padding:14px 16px; }
    [data-testid="stMetricLabel"] { color:var(--pq-muted); font-weight:650; }
    [data-testid="stMetricValue"] { color:var(--pq-forest); font-weight:850; }
    div.stButton > button, div.stDownloadButton > button, div.stLinkButton > a {
      border:1px solid #0e6958 !important; border-radius:12px; min-height:2.85rem;
      padding:.58rem .9rem; font-weight:800; color:#fff !important;
      background:linear-gradient(135deg,#147d68,#0e6958) !important;
      transition:transform .16s ease,box-shadow .16s ease,border-color .16s ease;
      box-shadow:0 5px 13px rgba(20,125,104,.14);
    }
    div.stButton > button *, div.stDownloadButton > button *, div.stLinkButton > a * { color:#fff !important; }
    div.stButton > button:hover, div.stDownloadButton > button:hover, div.stLinkButton > a:hover {
      border-color:#084f43 !important; color:#fff !important; background:#105e50 !important;
      transform:translateY(-1px); box-shadow:0 7px 18px rgba(20,125,104,.22);
    }
    div.stButton > button[kind="primary"] {
      color:#fff !important; border-color:#0e6958 !important;
      background:linear-gradient(135deg,#147d68,#0e6958) !important;
      box-shadow:0 6px 15px rgba(20,125,104,.17);
    }
    div.stButton > button[kind="primary"] *,
    div.stButton > button[kind="primary"] p,
    div.stButton > button[kind="primary"] span {
      color:#fff !important; opacity:1 !important; font-weight:800 !important;
    }
    div.stButton > button[kind="primary"]:hover { color:#fff !important; background:#105e50 !important; }
    .pq-hero, .pq-hero * { color:#fff !important; }
    .pq-hero .pq-hero-kicker, .pq-hero .pq-hero-sub { color:rgba(255,255,255,.96) !important; }
    .pq-hero-tag { color:#fff !important; background:rgba(255,255,255,.19); }
    .pq-stat-card { background:#fff;border:1px solid var(--pq-line);border-radius:16px;padding:14px 16px;min-height:92px; }
    .pq-stat-label { color:#627873;font-size:.78rem;font-weight:700; }
    .pq-stat-value { color:#174d43;font-size:clamp(1.25rem,2vw,1.8rem);font-weight:900;line-height:1.25;margin-top:5px;white-space:normal;overflow-wrap:anywhere; }
    .pq-stat-help { color:#82928d;font-size:.72rem;margin-top:3px; }
    .pq-dashboard-alert { border-left:4px solid #d99b45;background:#fff8ed;padding:12px 15px;border-radius:10px;color:#704b1b;font-size:.86rem; }
    div[data-baseweb="input"]>div, div[data-baseweb="select"]>div, textarea {
      border-radius:11px!important; border-color:#d9e5e1!important; background:#fff!important;
    }
    [data-testid="stDataFrame"], [data-testid="stTable"] { border:1px solid var(--pq-line); border-radius:13px; overflow:hidden; }
    [data-testid="stProgressBar"]>div>div { background:linear-gradient(90deg,#147d68,#68c7a7); border-radius:20px; }
    [data-testid="stTabs"] button { font-weight:700; }
    [data-testid="stAlert"] { border-radius:13px; }
    hr { border-color:var(--pq-line); }
    .pq-brand { display:flex; align-items:center; gap:10px; padding:8px 4px 16px; }
    .pq-brand-mark { width:39px;height:39px;display:flex;align-items:center;justify-content:center;
      border-radius:13px;background:linear-gradient(145deg,#174d43,#159477);color:white;font-size:20px;font-weight:900; }
    .pq-brand-name { font-size:1.12rem;font-weight:900;color:var(--pq-forest);letter-spacing:-.04em; }
    .pq-brand-sub { font-size:.68rem;color:#84938f;letter-spacing:.08em;font-weight:700; }
    .pq-hero {
      position:relative;overflow:hidden;padding:clamp(23px,3.5vw,40px);
      border-radius:25px;margin:0 0 22px;color:white;
      background:radial-gradient(circle at 85% 12%,rgba(255,255,255,.19),transparent 24%),
      linear-gradient(118deg,#103d36 0%,#126b59 58%,#1a9b79 100%);
      box-shadow:0 16px 36px rgba(13,75,62,.16);
    }
    .pq-hero:after { content:"";position:absolute;width:270px;height:270px;right:-85px;bottom:-175px;
      border:1px solid rgba(255,255,255,.23);border-radius:50%;
      box-shadow:0 0 0 28px rgba(255,255,255,.045),0 0 0 58px rgba(255,255,255,.035); }
    .pq-hero-kicker { color:rgba(255,255,255,.72);font-size:.7rem;font-weight:850;letter-spacing:.19em; }
    .pq-hero-title { color:white;font-size:clamp(1.8rem,4vw,2.8rem);font-weight:900;letter-spacing:-.055em;margin:.25rem 0 .4rem; }
    .pq-hero-sub { color:rgba(255,255,255,.84);font-size:.94rem;margin:0;max-width:650px; }
    .pq-hero-tag { display:inline-block;margin-top:17px;padding:6px 11px;border-radius:999px;
      background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.2);
      color:#fff;font-size:.76rem;font-weight:750; }
    .pq-section-head { display:flex;align-items:end;justify-content:space-between;gap:12px;margin:1.65rem 0 .8rem; }
    .pq-section-kicker { color:var(--pq-green);font-size:.68rem;font-weight:900;letter-spacing:.16em;margin-bottom:3px; }
    .pq-section-title { color:var(--pq-ink);font-size:1.28rem;font-weight:850;letter-spacing:-.035em;margin:0; }
    .pq-section-note { color:var(--pq-muted);font-size:.82rem;margin:3px 0 0; }
    .pq-card-icon { width:43px;height:43px;display:flex;align-items:center;justify-content:center;
      border-radius:14px;background:#eaf6f1;font-size:21px;margin-bottom:12px; }
    .pq-card-title { color:var(--pq-ink);font-size:1.03rem;font-weight:850;margin:0 0 5px; }
    .pq-card-desc { color:var(--pq-muted);font-size:.81rem;line-height:1.6;min-height:2.7em;margin:0 0 12px; }
    .pq-card-meta { color:#82928d;font-size:.7rem;font-weight:700;letter-spacing:.04em; }
    .pq-quick { border:1px solid #cfe6dc;border-radius:18px;padding:17px 18px;background:linear-gradient(135deg,#f1faf6,#fff); }
    .pq-quick-label { color:#16765f;font-size:.7rem;font-weight:900;letter-spacing:.13em; }
    .pq-quick-title { color:#173d35;font-size:1.15rem;font-weight:850;margin:4px 0; }
    .pq-quick-text { color:#6a8179;font-size:.82rem;margin:0; }
    .pq-user-pill { display:inline-flex;align-items:center;gap:7px;padding:7px 11px;border-radius:999px;
      background:#e9f5f0;color:#155d4e;font-size:.8rem;font-weight:800; }
    .pq-training-snapshot { box-sizing:border-box; width:100%; height:430px; min-height:430px; padding:14px 15px;
      border:1px solid #d8e4df; border-radius:15px; background:var(--pq-card,#fff); margin:0 0 10px;
      display:flex; flex-direction:column; gap:8px; }
    .pq-training-head { display:flex; align-items:center; justify-content:space-between; gap:8px; padding-bottom:8px; border-bottom:1px solid #e5ece8; }
    .pq-training-dept { font-weight:900; font-size:1rem; color:var(--pq-ink,#173d35); }
    .pq-training-period { white-space:nowrap; border-radius:999px; padding:4px 10px; background:#eaf3ff; color:#245a91; font-size:.78rem; font-weight:850; }
    .pq-training-target-title { font-size:.78rem; font-weight:900; color:#526a63; margin-top:1px; }
    .pq-training-targets { min-height:60px; max-height:120px; overflow:auto; font-size:.78rem; line-height:1.45; }
    .pq-training-goal { padding:2px 0; overflow-wrap:anywhere; }
    .pq-training-empty { color:#87958f; font-size:.78rem; }
    .pq-training-counts { display:flex; flex-wrap:wrap; gap:6px; padding-top:7px; border-top:1px solid #e5ece8; font-size:.76rem; font-weight:900; }
    .pq-training-green { color:#16834a; }
    .pq-training-red { color:#c62828; }
    .pq-training-status-list { display:grid; grid-template-columns:1fr; gap:4px; overflow-y:auto; min-height:0; padding-right:2px; }
    .pq-training-status { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; padding:4px 7px; border-radius:7px; font-size:.75rem; line-height:1.35; }
    .pq-training-status span { overflow-wrap:anywhere; }
    .pq-training-status b { white-space:nowrap; flex-shrink:0; }
    .pq-training-status.is-independent { background:#edf8f1; color:#16834a; }
    .pq-training-status.is-double { background:#fff0f0; color:#c62828; }
    @media(max-width:700px) { .pq-training-snapshot { height:auto; min-height:0; } .pq-training-targets { max-height:none; } .pq-training-status-list { overflow:visible; } }
    /* 操作できるボタンは緑色で統一 */
    div.stButton > button {
      background:#16834a !important;
      color:#ffffff !important;
      border:1px solid #16834a !important;
      border-radius:10px !important;
      font-weight:700 !important;
    }
    div.stButton > button:hover {
      background:#116b3b !important;
      border-color:#116b3b !important;
      color:#ffffff !important;
    }
    div.stButton > button:disabled {
      background:#a8cbb7 !important;
      border-color:#a8cbb7 !important;
      color:#ffffff !important;
    }
    /* Responsive layout: Streamlit columns become comfortable full-width blocks on phones. */
    [data-testid="stHorizontalBlock"] { gap:clamp(.55rem,1.3vw,1rem); }
    @media(max-width:1100px) {
      .block-container { padding-left:1.25rem; padding-right:1.25rem; }
      .pq-hero { border-radius:20px; }
    }
    /* タブレット：カードは2列、本文は読みやすい幅に */
    @media(min-width:701px) and (max-width:1100px) {
      [data-testid="stHorizontalBlock"] { flex-wrap:wrap; }
      [data-testid="stHorizontalBlock"] > [data-testid="column"] {
        min-width:calc(50% - .6rem)!important; flex:1 1 calc(50% - .6rem)!important;
      }
    }
    @media(max-width:700px) {
      .block-container { padding:1.35rem .65rem 7.2rem; }
      [data-testid="stHorizontalBlock"] { flex-wrap:wrap; }
      [data-testid="stHorizontalBlock"] > [data-testid="column"] {
        min-width:100%!important;width:100%!important;flex:1 1 100%!important;
      }
      div.stButton>button,div.stDownloadButton>button { min-height:3.15rem;font-size:.96rem; }
      [data-testid="stMetric"] { padding:11px 12px; }
      .pq-hero { padding:22px 18px;border-radius:17px; }
      .pq-card-desc { min-height:0; }
      .pq-section-head { margin-top:1.25rem; }
      [data-testid="stSidebar"] { max-width:min(84vw, 320px); }
      [data-testid="stSidebarCollapsedControl"] { z-index:10000!important; }
      .st-key-pq_mobile_nav {
        position:fixed!important; left:0!important; right:0!important; bottom:0!important;
        z-index:9999!important; width:100%!important; padding:.42rem .35rem calc(.42rem + env(safe-area-inset-bottom))!important;
        background:rgba(255,255,255,.97)!important; border-top:1px solid #dce8e3!important;
        box-shadow:0 -8px 24px rgba(20,55,48,.10)!important; backdrop-filter:blur(14px);
      }
      .st-key-pq_mobile_nav [data-testid="stHorizontalBlock"] { flex-wrap:nowrap!important; gap:.15rem!important; }
      .st-key-pq_mobile_nav [data-testid="column"] { min-width:0!important;width:20%!important;flex:1 1 20%!important; }
      .st-key-pq_mobile_nav div.stButton>button {
        min-height:3.2rem!important;height:3.2rem!important;padding:.2rem .05rem!important;
        border:0!important;border-radius:11px!important;background:transparent!important;
        box-shadow:none!important;color:#526a63!important;font-size:.68rem!important;
        white-space:pre-line!important;line-height:1.25!important;
      }
      .st-key-pq_mobile_nav div.stButton>button[kind="primary"] {
        background:#e8f5ef!important;color:#116b57!important;border:1px solid #cce8dc!important;
      }
      .st-key-pq_mobile_nav div.stButton>button p { font-size:.68rem!important;font-weight:800!important; }
      [data-testid="stForm"] { border-radius:14px!important; }
    }
    @media(min-width:701px) { .st-key-pq_mobile_nav { display:none!important; } }
    @media(prefers-reduced-motion:reduce) { * { transition:none!important;animation:none!important; } }
    </style>
    """, unsafe_allow_html=True)


def render_global_navigation(current_page, is_guest=False, role="一般", user=None):
    """Simple, consistent navigation for desktop and mobile."""
    user = user or {}
    privileged = any(x in str(role) for x in ["管理者", "教育係", "メンター"])
    nav_groups = [
        ("ホーム", [("🏠", "ホーム", "main")]),
        ("学習する", [
            ("📝", "問題演習", "quiz"),
            ("📊", "学習履歴・復習", "review"),
            ("☑️", "実務チェックリスト", "checklist"),
            ("🗺️", "新人教育プログラム", "training_map"),
            ("📔", "おまとめノート", "diary"),
        ]),
        ("実践・情報", [
            ("🧪", "シミュレーション", "simulation"),
            ("📚", "資料ライブラリ", "study"),
            ("💬", "掲示板", "board"),
            ("🔎", "統合検索", "search"),
        ]),
    ]
    if not is_guest:
        nav_groups.append(("新人育成", [("📝", "新人業務の承認", "training_approvals")]))
    if privileged:
        nav_groups.append(("管理・育成", [
            ("🎓", "教育ダッシュボード", "mentor_dashboard"),
            ("⚙️", "マスター管理", "master_editor"),
        ]))
    if is_guest:
        nav_groups = [
            ("ホーム", [("🏠", "ホーム", "main")]),
            ("体験する", [("📝", "問題演習", "quiz"), ("🔎", "統合検索", "search")]),
        ]

    with st.sidebar:
        st.markdown(
            "<div class='pq-brand'><div class='pq-brand-mark'>P</div>"
            "<div><div class='pq-brand-name'>P-QUEST</div>"
            "<div class='pq-brand-sub'>PHARMACY LEARNING</div></div></div>",
            unsafe_allow_html=True
        )
        st.markdown(
            f"<div class='pq-user-pill'>👤 {user.get('name','ゲスト')}　"
            f"{'ゲスト利用' if is_guest else str(role)}</div>",
            unsafe_allow_html=True
        )
        st.divider()
        for group_name, items in nav_groups:
            st.caption(group_name)
            for icon, label, page_id in items:
                is_active = current_page == page_id or (page_id == "mentor_dashboard" and current_page == "mentor")
                if st.button(
                    f"{icon}  {label}" + ("  ·" if is_active else ""),
                    key=f"pq_nav_{page_id}",
                    width="stretch",
                    type="primary" if is_active else "secondary"
                ):
                    st.session_state["page"] = page_id
                    if page_id == "master_editor":
                        st.session_state.master_mode = "list"
                    if page_id == "main":
                        st.session_state["sub_page"] = "menu"
                    st.rerun()
        st.divider()
        st.caption("P-Quest · Pharmacy Learning")
        if st.button("🚪 ログアウト", key="pq_nav_logout", width="stretch"):
            logout_user()


def render_mobile_navigation(current_page, is_guest=False):
    """スマホ用の固定ボトムナビ。主要画面へワンタップで移動できる。"""
    if is_guest:
        items = [("🏠\nホーム", "main"), ("📝\n問題演習", "quiz"), ("🔎\n検索", "search"), ("☰\nメニュー", "more")]
    else:
        items = [("🏠\nホーム", "main"), ("📝\n問題演習", "quiz"), ("🎓\n教育", "training_map"), ("☑️\nチェック", "checklist"), ("☰\nメニュー", "more")]
    with st.container(key="pq_mobile_nav"):
        cols = st.columns(len(items), gap="small")
        for col, (label, page_id) in zip(cols, items):
            with col:
                active = (current_page == page_id
                      or (page_id == "checklist" and current_page == "checklist_detail")
                      or (page_id == "more" and current_page in {"study", "meeting", "diary", "simulation", "board", "search", "mentor", "mentor_dashboard", "mentor_matrix", "mentor_users", "master_editor", "training_approvals"}))
                if st.button(label, key=f"pq_mobile_{page_id}", width="stretch",
                             type="primary" if active else "secondary"):
                    st.session_state["page"] = page_id
                    if page_id == "main":
                        st.session_state["sub_page"] = "menu"
                    st.rerun()


def show_more_page(is_guest=False, role="一般"):
    """スマホの「その他」画面。主要ナビに収まらない機能をまとめる。"""
    st.markdown("## ☰ その他のメニュー")
    st.caption("必要な機能を選んでください。")
    if is_guest:
        items = [
            ("🔎", "統合検索", "公開されている問題・資料を検索", "search"),
        ]
    else:
        items = [
            ("🗺️", "新人教育プログラム", "部署ごとの現在期間と業務目標・独り立ち状況を確認", "training_map"),
            ("📝", "新人業務の承認", "新人から提出された業務を確認・承認", "training_approvals"),
            ("📔", "おまとめノート", "学んだことや気づきを記録", "diary"),
            ("🧪", "シミュレーション", "持参薬鑑別・レジメン監査・TDM", "simulation"),
            ("📚", "資料ライブラリ", "マニュアルや学習資料を確認", "study"),
            ("💬", "掲示板", "質問・相談・情報共有", "board"),
            ("🔎", "統合検索", "問題・資料・掲示板を検索", "search"),
        ]
    if not is_guest and any(r in str(role) for r in ["管理者", "教育係", "メンター"]):
        items.extend([
            ("🎓", "教育ダッシュボード", "新人の期間位置・習得状況を確認して管理", "mentor_dashboard"),
            ("⚙️", "マスター管理", "問題やマスターを管理", "master_editor"),
        ])
    for icon, title, desc, page_id in items:
        with st.container(border=True):
            st.markdown(f"**{icon} {title}**")
            st.caption(desc)
            if st.button(f"{title}を開く →", key=f"pq_more_{page_id}", width="stretch"):
                st.session_state["page"] = page_id
                if page_id == "master_editor":
                    st.session_state.master_mode = "list"
                st.rerun()
    if st.button("🚪 ログアウト", key="pq_more_logout", width="stretch"):
        logout_user()


def render_home_card(icon, title, description, page_id, tag=""):
    with st.container(border=True):
        st.markdown(f"<div class='pq-card-icon'>{icon}</div>", unsafe_allow_html=True)
        st.markdown(f"<div class='pq-card-title'>{title}</div>", unsafe_allow_html=True)
        st.markdown(f"<div class='pq-card-desc'>{description}</div>", unsafe_allow_html=True)
        if tag:
            st.markdown(f"<div class='pq-card-meta'>{tag}</div>", unsafe_allow_html=True)
        if st.button("この機能を開く  →", key=f"pq_home_{page_id}", width="stretch",
                     type="primary" if page_id == "quiz" else "secondary"):
            st.session_state["page"] = page_id
            if page_id == "master_editor":
                st.session_state.master_mode = "list"
            st.rerun()


def show_guest_menu():
    """Guest home: limited, clearly explained experience."""
    st.markdown(
        "<section class='pq-hero'><div class='pq-hero-kicker'>WELCOME TO P-QUEST</div>"
        "<div class='pq-hero-title'>薬剤科の学びを、体験しよう。</div>"
        "<p class='pq-hero-sub'>問題演習や公開資料を通して、P-Questの学習コンテンツを体験できます。</p>"
        "<span class='pq-hero-tag'>ゲストモード · 学習履歴は保存されません</span></section>",
        unsafe_allow_html=True
    )
    st.markdown("<div class='pq-section-head'><div><div class='pq-section-kicker'>GUEST WORKSPACE</div>"
                "<div class='pq-section-title'>体験できるメニュー</div>"
                "<p class='pq-section-note'>利用できる機能を選んでください。</p></div></div>",
                unsafe_allow_html=True)
    cols = st.columns(2)
    with cols[0]:
        render_home_card("📝", "問題演習", "薬剤・疾患などの問題に挑戦できます。回答履歴は保存されません。", "quiz", "LEARNING")
    with cols[1]:
        render_home_card("🔎", "統合検索", "公開されている問題や資料情報をキーワードで探します。", "search", "SEARCH")



@st.cache_data(ttl=20, show_spinner=False)
@st.cache_data(ttl=15, show_spinner=False)
def _build_newcomer_progress_summary_cached(login_mtime, task_mtime, users_root):
    """新人進捗の読み取り専用集計を短時間キャッシュする。"""
    return _build_newcomer_progress_summary_uncached()


def _build_newcomer_progress_summary():
    """CSV更新を検知しながら新人進捗の集計結果を短時間キャッシュする。"""
    try:
        login_stat = os.stat(LOGIN_CSV)
        task_stat = os.stat(TASK_CSV)
        return _build_newcomer_progress_summary_cached(
            login_stat.st_mtime_ns, task_stat.st_mtime_ns, USERS_DIR
        )
    except OSError:
        return _build_newcomer_progress_summary_uncached()


def _build_newcomer_progress_summary_uncached():
    """Build a safe, read-only progress summary from the existing CSV structure."""
    if not os.path.exists(LOGIN_CSV) or not os.path.exists(TASK_CSV):
        return [], None
    df_users = pd.read_csv(LOGIN_CSV, encoding="utf_8_sig").fillna("")
    df_tasks = read_master_csv(TASK_CSV, encoding="utf_8_sig").fillna("")
    if not {"id", "name", "role"}.issubset(df_users.columns):
        return [], df_tasks
    newcomers = df_users[df_users["role"].astype(str).str.contains("新人|新採|研修生", regex=True, na=False)].copy()
    categories = ["調剤室業務", "注射室業務", "DI室", "製剤室", "ミキシング", "麻薬"]
    summaries = []
    for _, person in newcomers.iterrows():
        uid = str(person["id"])
        progress_path = os.path.join(USERS_DIR, uid, "my_progress.csv")
        try:
            user_progress = pd.read_csv(progress_path, encoding="utf_8_sig").fillna("") if os.path.exists(progress_path) else pd.DataFrame(columns=["カテゴリ", "項目", "習得度"])
        except Exception:
            user_progress = pd.DataFrame(columns=["カテゴリ", "項目", "習得度"])
        row = {"新人氏名": str(person["name"]), "ID": uid}
        category_values = []
        for category in categories:
            master_subset = df_tasks[df_tasks.get("カテゴリ", pd.Series(dtype=str)).astype(str) == category]
            total = len(master_subset)
            if total == 0:
                row[f"{category} 進捗"] = 0
                continue
            if {"カテゴリ", "項目", "習得度"}.issubset(user_progress.columns):
                user_subset = user_progress[user_progress["カテゴリ"].astype(str) == category][["項目", "習得度"]]
            else:
                user_subset = pd.DataFrame(columns=["項目", "習得度"])
            merged = pd.merge(master_subset[["項目"]], user_subset, on="項目", how="left")
            scores = pd.to_numeric(merged["習得度"], errors="coerce").fillna(1).clip(1, 5)
            percent = int(round(((scores.sum() - total) / (total * 4)) * 100))
            percent = max(0, min(100, percent))
            row[f"{category} 進捗"] = percent
            category_values.extend([percent] * total)
        row["全体進捗"] = int(round(sum(category_values) / len(category_values))) if category_values else 0
        summaries.append(row)
    return summaries, df_tasks


def _training_independence_counts(uid):
    total = 0
    independent = 0
    for dept, items in TRAINING_INDEPENDENCE_ITEMS.items():
        total += len(items)
        for item_name in items:
            is_independent, _ = _training_independence_status(uid, dept, item_name)
            independent += int(bool(is_independent))
    return independent, total

def show_mentor_home_dashboard():
    """教育者ホーム：新人ごとに期間・今期目標・独り立ち状態・チェックリストを一枚で確認。"""
    mentor_uid = str(st.session_state.get("user", {}).get("id", "guest"))
    summaries, df_tasks = _build_newcomer_progress_summary()
    programs = _training_read_json()
    positions = _training_read_positions()

    st.markdown(
        "<section class='pq-hero'>"
        "<div class='pq-hero-kicker'>EDUCATION WORKSPACE</div>"
        "<div class='pq-hero-title'>新人育成ダッシュボード</div>"
        "<p class='pq-hero-sub'>新人ごとの現在期間・今期目標・独り立ち状況を一覧で確認できます。</p>"
        "<span class='pq-hero-tag'>教育係・管理者向け</span></section>",
        unsafe_allow_html=True
    )

    current_user = st.session_state.get("user", {})
    current_uid = str(current_user.get("id", "guest"))
    mentor_unread = _notification_unread_count(current_uid)
    if st.button("🔔 お知らせ一覧を開く", key="mentor_notice_center", type="primary", width="stretch"):
        st.session_state["page"] = "notifications"
        st.rerun()
    st.caption(f"未読のお知らせ：{mentor_unread}件")
    render_home_notifications(show_list=False)

    profile_toggle_key = f"show_educator_profile_{current_uid}"
    if st.button("🏷️ 自分のプロフィールを登録・編集", key=f"open_educator_profile_{current_uid}", type="primary", width="stretch"):
        st.session_state[profile_toggle_key] = not st.session_state.get(profile_toggle_key, False)
    if st.session_state.get(profile_toggle_key, False):
        render_staff_profile(current_uid, editable=True, key_prefix=f"educator_profile_{current_uid}")

    st.markdown("### 👥 新人ごとの教育状況")
    st.caption("各新人のカード内に、部署ごとの期間・今期目標・業務別の独り立ち状態と、実務チェックリストの進捗をまとめています。")

    if not summaries:
        st.info("新人薬剤師がまだ登録されていません。")
    else:
        # 新人区分を付与し、教育者ホーム上でも絞り込み・並び替えできるようにする。
        category_map = _load_learner_categories()
        category_order_options = {
            "新卒 → 中途 → 復帰": ["新卒", "中途", "復帰"],
            "中途 → 復帰 → 新卒": ["中途", "復帰", "新卒"],
            "復帰 → 中途 → 新卒": ["復帰", "中途", "新卒"],
        }
        for person in summaries:
            person["新人区分"] = category_map.get(str(person["ID"]), "新卒")

        st.markdown("#### 🔎 表示条件")
        filter_col, sort_col, order_col = st.columns([1.2, 1.3, 1.5])
        with filter_col:
            home_category_filter = st.multiselect(
                "新人区分",
                LEARNER_CATEGORY_OPTIONS,
                default=LEARNER_CATEGORY_OPTIONS,
                key="mentor_home_category_filter_v1",
            )
        with sort_col:
            home_sort_order = st.selectbox(
                "並び替え",
                ["区分順", "氏名順", "全体進捗が高い順", "全体進捗が低い順"],
                key="mentor_home_sort_order_v1",
            )
        with order_col:
            home_category_order = st.selectbox(
                "区分の並び順",
                list(category_order_options.keys()),
                key="mentor_home_category_order_v1",
            )

        visible_summaries = [
            person for person in summaries
            if person.get("新人区分", "新卒") in home_category_filter
        ]
        category_rank = {
            value: index
            for index, value in enumerate(category_order_options[home_category_order])
        }
        if home_sort_order == "氏名順":
            visible_summaries.sort(key=lambda person: str(person.get("新人氏名", "")))
        elif home_sort_order == "全体進捗が高い順":
            visible_summaries.sort(
                key=lambda person: int(person.get("全体進捗", 0)), reverse=True
            )
        elif home_sort_order == "全体進捗が低い順":
            visible_summaries.sort(
                key=lambda person: int(person.get("全体進捗", 0))
            )
        else:
            visible_summaries.sort(
                key=lambda person: (
                    category_rank.get(person.get("新人区分", "新卒"), 99),
                    str(person.get("新人氏名", "")),
                )
            )

        st.caption(
            f"表示中：{len(visible_summaries)}名 ／ 登録新人：{len(summaries)}名"
            "　｜　新卒は区分表示を省略"
        )
        if not visible_summaries:
            st.info("選択した新人区分に該当する新人はいません。")

        for person in visible_summaries:
            uid = str(person["ID"])
            name = str(person["新人氏名"])
            profile = load_staff_profile(uid)
            checklist_progress = max(0, min(100, int(person.get("全体進捗", 0))))

            with st.container(border=True):
                category_label = _learner_category_label(person.get("新人区分", "新卒"))
                category_suffix = f"　<small>({html.escape(category_label)})</small>" if category_label else ""
                st.markdown(
                    f"#### 👤 {html.escape(name)}{category_suffix}",
                    unsafe_allow_html=True,
                )
                # 部署ごとの教育プログラムを同じ新人カード内に集約
                if programs:
                    dept_cols = st.columns(max(1, min(3, len(programs))))
                    for i, (dept, program) in enumerate(programs.items()):
                        with dept_cols[i % len(dept_cols)]:
                            idx, period_label, current_items, unassigned_items, configured = _training_current_period_info(
                                uid, dept, program, positions
                            )
                            goals = current_items if current_items else unassigned_items
                            goal_text = "／".join(
                                str(item.get("goal") or item.get("name") or "")
                                for item in goals
                                if str(item.get("goal") or item.get("name") or "").strip()
                            ) or "この期間の目標はありません"

                            st.markdown(f"**{html.escape(str(dept))}**")
                            st.markdown(f"<span class='pq-training-period'>{html.escape(str(period_label))}</span>",
                                        unsafe_allow_html=True)
                            st.caption("今期の目標")
                            st.markdown(
                                f"<div style='font-size:0.88rem;line-height:1.45;margin-bottom:8px'>{html.escape(goal_text)}</div>",
                                unsafe_allow_html=True
                            )

                            status_items = []
                            for item_name in TRAINING_INDEPENDENCE_ITEMS.get(dept, []):
                                independent, state = _training_independence_status(uid, dept, item_name)
                                label = "独り立ち" if independent else "ダブルチェック"
                                color = "#16834a" if independent else "#c62828"
                                status_items.append(
                                    f"<div style='display:flex;justify-content:space-between;gap:6px;"
                                    f"padding:3px 0;border-bottom:1px solid rgba(128,128,128,.18);font-size:.82rem'>"
                                    f"<span>{html.escape(item_name)}</span>"
                                    f"<b style='color:{color};white-space:nowrap'>{label}</b></div>"
                                )
                            if status_items:
                                st.markdown("".join(status_items), unsafe_allow_html=True)
                            else:
                                st.caption("独り立ち項目は未登録")

                # 実務チェックリストは部署・カテゴリ別に横棒で表示
                st.markdown("---")
                st.markdown("**☑️ 実務チェックリスト**")
                checklist_categories = [
                    ("調剤室業務", "調剤室業務 進捗"),
                    ("注射室業務", "注射室業務 進捗"),
                    ("DI室", "DI室 進捗"),
                    ("製剤室", "製剤室 進捗"),
                    ("ミキシング", "ミキシング 進捗"),
                    ("麻薬", "麻薬 進捗")
                ]
                available_checklists = [(label, key, max(0, min(100, int(person.get(key, 0)))))
                                         for label, key in checklist_categories
                                         if key in person]
                if available_checklists:
                    checklist_cols = st.columns(3)
                    for i, (label, key, percent) in enumerate(available_checklists):
                        with checklist_cols[i % 3]:
                            st.markdown(f"**{label}：{percent}%**")
                            st.progress(percent / 100)
                else:
                    st.caption("チェックリストの進捗データがありません。")

                st.markdown("**興味のある分野**")
                interests = _profile_lines(profile.get("interest_fields_text", ""))
                st.write(" ／ ".join(interests) if interests else "未登録")

                with st.expander("資格・得意分野・経験を確認"):
                    for label, key in [
                        ("資格・認定", "qualifications_text"),
                        ("得意・経験のある分野", "experience_fields_text")
                    ]:
                        st.markdown(f"**{label}**")
                        values = _profile_lines(profile.get(key, ""))
                        st.write(" ／ ".join(values) if values else "未登録")

                if st.button("詳細記録を開く", type="primary", width="stretch",
                             key=f"pq_open_person_detail_{uid}"):
                    st.session_state["pq_detail_user_id"] = uid
                    st.session_state["pq_show_newcomer_detail"] = True
                if st.session_state.get("pq_show_newcomer_detail") and st.session_state.get("pq_detail_user_id") == uid:
                    render_individual_detail(person, df_tasks)
                    if st.button("詳細記録を閉じる", key=f"pq_close_person_detail_{uid}"):
                        st.session_state["pq_show_newcomer_detail"] = False
                        st.session_state.pop("pq_detail_user_id", None)
                        st.rerun()

    st.markdown("### ⚙️ 教育・管理メニュー")
    a, b, c = st.columns(3)
    with a:
        render_home_card("📊", "全員比較マトリックス", "新人同士の習得状況をカテゴリ別に比較します。", "mentor_matrix", "COMPARISON")
    with b:
        render_home_card("⚙️", "マスターデータ管理", "問題・実務項目などの教育コンテンツを管理します。", "master_editor", "CONTENT")
    with c:
        render_home_card("👤", "ユーザー権限管理", "職員アカウントと役割を確認します。", "mentor_users", "ACCOUNT")


# ==========================================
# 職員プロフィール・称号（自由記載）
# ==========================================
def _profile_path(uid):
    return os.path.join(USERS_DIR, str(uid), "profile.json")

def load_staff_profile(uid):
    path = _profile_path(uid)
    default = {
        "qualifications_text": "", "experience_fields_text": "", "interest_fields_text": "",
        # 旧バージョン互換用。旧プロフィールがあれば自由記載欄へ引き継ぐ。
        "interests": "", "qualifications": [], "teams": [], "fields": [], "other_titles": ""
    }
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                default.update(saved)
    except Exception as e:
        print(f"プロフィール読み込みエラー: {e}")

    if not default.get("qualifications_text"):
        legacy = list(default.get("qualifications", []) or [])
        if default.get("other_titles"):
            legacy.append(str(default["other_titles"]))
        default["qualifications_text"] = "\n".join(str(x) for x in legacy if str(x).strip())
    if not default.get("experience_fields_text"):
        legacy = list(default.get("teams", []) or []) + list(default.get("fields", []) or [])
        default["experience_fields_text"] = "\n".join(str(x) for x in legacy if str(x).strip())
    if not default.get("interest_fields_text"):
        default["interest_fields_text"] = str(default.get("interests", "") or "")
    return default

def save_staff_profile(uid, profile):
    path = _profile_path(uid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(profile, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        github_sync_engine(path, mode="upload")
    except Exception as e:
        print(f"プロフィール同期エラー: {e}")

def _profile_lines(value):
    if isinstance(value, list):
        values = value
    else:
        values = re.split(r"[\n,、;；]+", str(value or ""))
    return [str(x).strip() for x in values if str(x).strip()]

PROFILE_CATALOG_PATH = os.path.join(SPREAD_DIR, "profile_item_catalog.json")

def _load_profile_catalog():
    default = {"資格・認定": [], "得意・経験のある分野": [], "興味のある分野": []}
    try:
        if os.path.exists(PROFILE_CATALOG_PATH):
            with open(PROFILE_CATALOG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for key in default:
                    default[key] = sorted(set(_profile_lines(saved.get(key, []))), key=str.casefold)
    except Exception as e:
        print(f"プロフィール共通項目の読み込みエラー: {e}")
    return default

def _save_profile_catalog(catalog):
    os.makedirs(os.path.dirname(PROFILE_CATALOG_PATH), exist_ok=True)
    tmp = PROFILE_CATALOG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROFILE_CATALOG_PATH)
    try:
        github_sync_engine(PROFILE_CATALOG_PATH, mode="upload")
    except Exception as e:
        print(f"プロフィール共通項目の同期エラー: {e}")

def render_staff_profile(uid, editable=False, key_prefix="profile"):
    profile = load_staff_profile(uid)
    catalog = _load_profile_catalog()
    fields = [
        ("資格・認定", "qualifications_text", "例：感染制御認定薬剤師"),
        ("得意・経験のある分野", "experience_fields_text", "例：腎臓領域、化学療法チーム"),
        ("興味のある分野", "interest_fields_text", "例：循環器、糖尿病")
    ]

    if editable:
        st.markdown("### 🌱 職員プロフィール")
        st.caption("項目は1つずつ追加できます。自分で新しい項目を登録すると、共通リストに追加され、他の職員も引用できます。")
        selected_values = {}
        for label, key, placeholder in fields:
            st.markdown(f"**{label}**")
            current = _profile_lines(profile.get(key, ""))
            options = sorted(set(catalog.get(label, []) + current), key=str.casefold)
            selected_values[key] = st.multiselect(
                f"{label}から登録する項目を選択",
                options=options,
                default=[x for x in current if x in options],
                key=f"{key_prefix}_{key}_select",
                placeholder="共通リストから項目を選択"
            )
            new_item = st.text_input(
                f"{label}に新しい項目を追加",
                placeholder=placeholder,
                key=f"{key_prefix}_{key}_new"
            )
            if st.button(f"「{new_item.strip()}」を共通リストに追加", key=f"{key_prefix}_{key}_add",
                         disabled=not bool(new_item.strip()), width="stretch"):
                item = new_item.strip()
                catalog.setdefault(label, [])
                if item not in catalog[label]:
                    catalog[label].append(item)
                    catalog[label] = sorted(set(catalog[label]), key=str.casefold)
                    _save_profile_catalog(catalog)
                selected = list(selected_values[key])
                if item not in selected:
                    selected.append(item)
                profile[key] = selected
                save_staff_profile(uid, profile)
                st.success(f"「{item}」を共通項目に追加し、プロフィールに登録しました。")
                st.rerun()

        if st.button("プロフィールを保存", type="primary", width="stretch",
                     key=f"{key_prefix}_save"):
            save_staff_profile(uid, {key: list(values) for key, values in selected_values.items()})
            st.success("プロフィールを保存しました。")
            st.rerun()
    else:
        st.markdown("### 🏷️ プロフィール")
        for label, key, _ in fields:
            st.markdown(f"**{label}**")
            values = _profile_lines(profile.get(key, ""))
            if values:
                st.markdown("　".join(f"`{html.escape(x)}`" for x in values))
            else:
                st.caption("未登録")

def show_main_menu():
    """Role-aware home: educators land on newcomer progress, staff on learning."""
    user = st.session_state.get("user", {})
    u_id = user.get("id", "default_user")
    role = str(user.get("role", "一般"))
    name = user.get("name", "職員")
    is_mentor_staff = any(r in role for r in ["管理者", "教育係", "メンター"])

    # Educators should see the newcomer status immediately, not a learner-focused CTA.
    if is_mentor_staff:
        show_mentor_home_dashboard()
        return

    try:
        level, exp, points = calculate_user_stats(u_id)
    except Exception:
        level, exp, points = 1, 0, 0

    # クイズ／チェックリストで獲得したEXPをホーム復帰時に一度だけ通知
    home_exp_event = st.session_state.pop("home_exp_event", None)
    if home_exp_event:
        gained = int(home_exp_event.get("gained_exp", 0))
        old_level = int(home_exp_event.get("old_level", level))
        new_level = int(home_exp_event.get("new_level", level))
        if new_level > old_level:
            st.balloons()
            st.success(f"🎉 レベルアップ！ Lv.{old_level} → Lv.{new_level}！ 今回 **+{gained} EXP** 獲得しました！")
            st.toast("新しいレベルに到達しました！")
        elif gained > 0:
            source_label = "問題演習" if home_exp_event.get("source") == "quiz" else "チェックリスト"
            st.success(f"✨ {source_label}で **+{gained} EXP** 獲得しました！")

    st.markdown(
        f"<section class='pq-hero'><div class='pq-hero-kicker'>YOUR PHARMACY LEARNING SPACE</div>"
        f"<div class='pq-hero-title'>おかえりなさい、{name} さん</div>"
        f"<p class='pq-hero-sub'>今日の小さな学びを、明日の確かな実践力へ。</p>"
        f"<span class='pq-hero-tag'>P-QUEST · 薬剤科 学習プラットフォーム</span></section>",
        unsafe_allow_html=True
    )

    # お知らせボタンは挨拶の直下、レベル・ポイント表示の直前に配置
    learner_unread = _notification_unread_count(u_id)
    if st.button("🔔 お知らせ一覧を開く", key="home_notice_center", type="primary", width="stretch"):
        st.session_state["page"] = "notifications"
        st.rerun()
    st.caption(f"未読のお知らせ：{learner_unread}件")
    render_home_notifications(show_list=False)

    stat_cols = st.columns(3)
    remaining_exp = max(0, 1000 - int(exp))
    stat_cards = [
        ("現在のレベル", f"Lv. {int(level)}", "現在の到達レベル"),
        ("次のレベルまで", f"あと {remaining_exp} EXP", f"現在 {int(exp)} / 1,000 EXP"),
        ("獲得ポイント", f"{int(points)} pt", "これまでの累計"),
    ]
    for col, (label, value, help_text) in zip(stat_cols, stat_cards):
        with col:
            st.markdown(
                f"<div class='pq-stat-card'><div class='pq-stat-label'>{label}</div>"
                f"<div class='pq-stat-value'>{value}</div><div class='pq-stat-help'>{help_text}</div></div>",
                unsafe_allow_html=True
            )
    st.progress(min(1.0, max(0.0, int(exp) / 1000)), text=f"次のレベルまで：{int(exp)} / 1,000 EXP")

    # プロフィールは新人・教育者とも自分で編集可能。教育者ホームでは他者の公開プロフィールを閲覧。
    profile_toggle_key = f"show_my_profile_{u_id}"
    if st.button("🏷️ 自分のプロフィールを登録・編集", key=f"open_my_profile_{u_id}", type="primary", width="stretch"):
        st.session_state[profile_toggle_key] = not st.session_state.get(profile_toggle_key, False)
    if st.session_state.get(profile_toggle_key, False):
        render_staff_profile(u_id, editable=True, key_prefix=f"my_profile_{u_id}")

    render_training_home_progress(is_educator=False)

    # 新人本人の実務チェックリスト進捗をホームに一覧表示
    st.markdown("### ☑️ 自分のチェックリスト進捗")
    try:
        my_summaries, _ = _build_newcomer_progress_summary_uncached()
        my_summary = next((x for x in my_summaries if str(x.get("ID")) == str(u_id)), None)
        categories = ["調剤室業務", "注射室業務", "DI室", "製剤室", "ミキシング", "麻薬"]
        if my_summary:
            progress_cols = st.columns(3)
            for i, category in enumerate(categories):
                percent = max(0, min(100, int(my_summary.get(f"{category} 進捗", 0))))
                with progress_cols[i % 3]:
                    st.markdown(f"**{category}：{percent}%**")
                    st.progress(percent / 100)
        else:
            st.caption("チェックリストの進捗データがありません。")
    except Exception as e:
        st.caption(f"進捗を読み込めませんでした：{e}")
    if st.button("☑️ チェックリストを更新する", key=f"home_open_checklist_{u_id}", type="primary", width="stretch"):
        st.session_state["page"] = "checklist"
        st.rerun()

    st.markdown("<div class='pq-quick'><div class='pq-quick-label'>START HERE · まずはここから</div>"
                "<div class='pq-quick-title'>今日の学習を始めましょう</div>"
                "<p class='pq-quick-text'>問題演習から始めると、苦手分野や復習したい内容を見つけやすくなります。</p></div>",
                unsafe_allow_html=True)
    if st.button("📝  問題演習を始める", key="pq_start_learning", type="primary", width="stretch"):
        st.session_state["page"] = "quiz"
        st.rerun()

    st.markdown("<div class='pq-section-head'><div><div class='pq-section-kicker'>LEARN & GROW</div>"
                "<div class='pq-section-title'>学習メニュー</div>"
                "<p class='pq-section-note'>目的に合わせて、使いたい機能を選んでください。</p></div></div>",
                unsafe_allow_html=True)
    learn_cols = st.columns(3)
    learn_items = [
        ("📊", "学習履歴・復習", "これまでの回答や正答率を確認し、間違えた問題を復習します。", "review", "REVIEW"),
        ("☑️", "実務チェックリスト", "日々の業務スキルを記録し、習得状況を確認します。", "checklist", "SKILL CHECK"),
        ("📔", "おまとめノート", "学んだことや気づきを記録し、指導者のコメントを確認します。", "diary", "MY NOTE"),
    ]
    for i, item in enumerate(learn_items):
        with learn_cols[i]:
            render_home_card(*item)

    st.markdown("<div class='pq-section-head'><div><div class='pq-section-kicker'>PRACTICE & DISCOVER</div>"
                "<div class='pq-section-title'>実践・情報メニュー</div>"
                "<p class='pq-section-note'>実際の業務を想定した練習や、必要な資料の検索に使えます。</p></div></div>",
                unsafe_allow_html=True)
    practice_cols = st.columns(3)
    practice_items = [
        ("🧪", "シミュレーション", "持参薬鑑別・レジメン監査・TDMの練習を行います。", "simulation", "PRACTICE"),
        ("📚", "資料ライブラリ", "マニュアルや院内資料など、学習に必要な情報を確認します。", "study", "LIBRARY"),
        ("💬", "掲示板", "質問や相談を投稿し、職員同士で知識を共有します。", "board", "COMMUNITY"),
    ]
    for i, item in enumerate(practice_items):
        with practice_cols[i]:
            render_home_card(*item)
    extra_cols = st.columns(3)
    with extra_cols[0]:
        render_home_card("🔎", "統合検索", "問題・資料・掲示板などからキーワードで探します。", "search", "SEARCH")


def main():
    apply_pquest_theme()
    # --- 1. 状態の初期化 --- (省略なし)
    if 'user' not in st.session_state:
        st.session_state['user'] = {'name': 'ゲスト', 'id': 'guest'}
    if 'is_staff_confirmed' not in st.session_state: st.session_state['is_staff_confirmed'] = False
    if 'is_guest' not in st.session_state: st.session_state['is_guest'] = False
    if 'logged_in' not in st.session_state: st.session_state['logged_in'] = False
    if 'view' not in st.session_state: st.session_state['view'] = 'login'
    if 'page' not in st.session_state: st.session_state['page'] = 'main'

    # 共通変数の初期化
    if 'correct_count' not in st.session_state: st.session_state.correct_count = 0
    if 'total_count' not in st.session_state: st.session_state.total_count = 0
    if "forum_view" not in st.session_state: st.session_state.forum_view = "list"
    if "temp_title" not in st.session_state: st.session_state.temp_title = ""

    # 記憶Cookieから復帰。必ず本人確認画面を経由する。
    if not st.session_state.get("logged_in") and not st.session_state.get("is_guest"):
        cookie_controller = _get_cookie_controller()
        if cookie_controller is not None:
            try:
                saved_token = cookie_controller.get(REMEMBER_COOKIE_NAME)
                remembered_user = _read_remember_token(saved_token) if saved_token else None
                if remembered_user:
                    _finish_login(remembered_user, remember=False)
                    st.session_state["identity_confirmation_required"] = True
            except Exception:
                pass
    # 無操作30分は次の操作・再接続時に判定
    if st.session_state.get("logged_in"):
        now_ts = time.time()
        last_ts = float(st.session_state.get("last_activity_at", now_ts))
        if now_ts - last_ts > SESSION_IDLE_SECONDS:
            _delete_remember_cookie()
            st.session_state.clear()
            st.warning("一定時間操作がなかったためログアウトしました。")
            st.rerun()
        st.session_state["last_activity_at"] = now_ts
    if st.session_state.get("identity_confirmation_required") and st.session_state.get("logged_in"):
        show_identity_confirmation_page()
        return

    # --- 2. ゲートキーパー（ログイン制限） ---
    if not st.session_state['is_staff_confirmed'] and not st.session_state['is_guest']:
        show_staff_confirmation_page()
        return

    if st.session_state['is_staff_confirmed'] and not st.session_state['logged_in']:
        if st.session_state['view'] == 'signup':
            show_signup_page()
        else:
            show_staff_confirmation_page()
        return

    # --- 📥 ログイン直後のデータロード（これだけは残す） ---
    if st.session_state['logged_in'] and not st.session_state.get('github_loaded', False):
        u_id = st.session_state['user'].get('id')
        if u_id and u_id != 'guest':
            with st.status("📥 最新データを取得中...", expanded=False) as status:
                sync_all_assets_recursive(u_id, mode="download")
                status.update(label="✅ 同期完了", state="complete")
            st.session_state['github_loaded'] = True

    # --- 3. 共通ナビゲーション ---
    current_page = st.session_state['page']
    u_role = str(st.session_state.get('user', {}).get('role', '一般'))
    is_mentor_staff = any(r in u_role for r in ["管理者", "教育係", "メンター"])

    # 教育者画面は権限確認＋パスワード再認証（有効15分）を必須にする。
    privileged_pages = {"mentor", "mentor_dashboard", "mentor_matrix", "mentor_users", "master_editor"}
    if current_page in privileged_pages and not is_mentor_staff:
        st.error("この画面は教育係・メンター・管理者専用です。")
        if st.button("ホームへ戻る", key="unauthorized_mentor_back"):
            st.session_state["page"] = "main"
            st.rerun()
        return
    if current_page in privileged_pages and is_mentor_staff:
        reauth_at = float(st.session_state.get("mentor_reauth_at", 0) or 0)
        if time.time() - reauth_at > MENTOR_REAUTH_SECONDS:
            st.session_state["pending_mentor_page"] = current_page
            st.session_state["page"] = "mentor_reauth"
            current_page = "mentor_reauth"
    if current_page == "mentor_reauth":
        show_mentor_reauth_page()
        return

    # 全画面共通のナビゲーション
    render_global_navigation(
        current_page=current_page,
        is_guest=st.session_state.get("is_guest", False),
        role=u_role,
        user=st.session_state.get("user", {})
    )

    # --- 4. ページ分岐ロジック ---
    if current_page == 'main':
        if st.session_state['is_guest']:
            show_guest_menu()
        else:
            # show_main_menu内での「終了」ボタンは、
            # すでに都度同期しているので、単にログアウト処理だけでOKにできます。
            show_main_menu()

    elif current_page in ['study', 'meeting']:
        show_study_page()

    elif current_page == 'notifications':
        st.title("🔔 お知らせ一覧")
        if st.button("← ホームへ戻る", key="notifications_back_home"):
            st.session_state["page"] = "main"
            st.rerun()
        render_home_notifications(show_list=True)

    elif current_page == 'checklist':
        if st.session_state['is_guest']:
            st.error("ゲストモードではチェックリスト機能は利用できません。")
        else:
            show_checklist_menu()  # 部署選択画面（5つのボタンがある画面）

    elif current_page == 'training_map':
        show_training_map()

    elif current_page == 'training_approvals':
        if not st.session_state.get('is_guest', False):
            render_training_approval_queue()
        else:
            st.error('ゲストモードでは利用できません。')

    elif current_page == 'checklist_detail':
        show_progress_page()  # 個別の習得度入力画面（調剤室 or 注射室）

    elif current_page == 'quiz':
        if st.session_state.get('quiz_started'):
            show_quiz_engine()
        else:
            show_quiz_page()

    elif current_page == 'review':
        if st.session_state['is_guest']:
            st.warning("ゲストモードでは履歴機能は利用できません。")
        else:
            show_review_page()

    elif current_page == 'board':
        if st.session_state['is_guest']:
            st.error("この機能は職員専用です。")
        else:
            show_message_hub()

    elif current_page == 'diary':
        if st.session_state['is_guest']:
            st.error("ゲストモードでは日誌機能は利用できません。")
        else:
            show_diary_page()

    elif current_page == 'search':
        show_search_page()


    elif current_page in ['mentor', 'mentor_dashboard', 'mentor_matrix', 'mentor_users']:
        if is_mentor_staff:
            if current_page == 'mentor_matrix':
                render_matrix_view()
            elif current_page == 'mentor_users':
                render_user_role_editor()
            else:
                show_mentor_page()
        else:
            st.error("アクセス権限がありません。")

    elif current_page == 'simulation':
        show_simulation_page()

    elif current_page == 'more':
        show_more_page(
            is_guest=st.session_state.get("is_guest", False),
            role=u_role
        )

    elif current_page == 'master_editor':
        # フォーム編集モードならエディタを、それ以外（"list"など）なら一覧画面を表示する
        if st.session_state.get("master_mode") == "form":
            render_questions_form_editor()
        else:
            render_master_editor()  # ← ここを追加！

    else:
        st.warning(f"不明なページです: {current_page}")
        if st.button("ホームへ戻る"):
            st.session_state['page'] = 'main'
            st.rerun()

    # スマホでは下部固定ナビを表示（デスクトップではCSSで非表示）
    render_mobile_navigation(
        current_page=st.session_state.get("page", "main"),
        is_guest=st.session_state.get("is_guest", False)
    )

if __name__ == "__main__":
    main()
