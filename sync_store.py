#!/usr/bin/env python3
"""GitHub 私有仓库持久化（Render 免费版磁盘是临时的，休眠/重启/重新部署都会清空）。

启用方式（环境变量）：
    GITHUB_TOKEN  必填。对 DATA_REPO 有 Contents 读写权限的 GitHub token
    DATA_REPO     可选，默认 5hd89y7rrt-art/dance-vote-data
    DATA_BRANCH   可选，默认 main

工作原理：
    - 启动时先把私有仓库里的 data.db 和 uploads/ 拉回本地，再初始化数据库；
    - 后台线程每 ~1 秒检查一次本地是否有变化，有变化就提交到私有仓库；
    - Render 休眠 / 重启 / 重新部署后，启动时自动从仓库恢复，数据不丢。
"""

import base64
import hashlib
import json
import os
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request

DEFAULT_REPO = "5hd89y7rrt-art/dance-vote-data"
DEFAULT_BRANCH = "main"


def _make_ssl_context():
    """优先用系统默认 CA；某些 macOS Python 没装证书包时退回系统证书。"""
    try:
        paths = ssl.get_default_verify_paths()
        if paths.openssl_cafile and os.path.exists(paths.openssl_cafile):
            return ssl.create_default_context()
    except Exception:
        pass
    for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.exists(candidate):
            try:
                return ssl.create_default_context(cafile=candidate)
            except Exception:
                pass
    return ssl.create_default_context()


_SSL_CTX = _make_ssl_context()


class GitHubStore:
    """最小化的 GitHub Git Data API 客户端（只用标准库）。"""

    def __init__(self, repo, branch, token):
        self.repo = repo
        self.branch = branch
        self.token = token
        self.base = f"https://api.github.com/repos/{repo}"

    def _request(self, method, url, payload=None):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dance-vote-sync",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=25, context=_SSL_CTX) as resp:
                raw = resp.read()
                if resp.status == 204 or not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"GitHub API {e.code} {method} {url}: {body}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"GitHub API 网络异常: {e.reason}") from None

    def head(self):
        ref = self._request("GET", f"{self.base}/git/ref/heads/{self.branch}")
        commit_sha = ref["object"]["sha"]
        commit = self._request("GET", f"{self.base}/git/commits/{commit_sha}")
        return commit_sha, commit["tree"]["sha"]

    def list_managed(self):
        """返回 (commit_sha, {path: blob_sha})，只关心 data.db 和 uploads/。"""
        commit_sha, tree_sha = self.head()
        tree = self._request("GET", f"{self.base}/git/trees/{tree_sha}?recursive=1")
        out = {}
        for item in tree.get("tree", []):
            path = item.get("path") or ""
            if item.get("type") != "blob":
                continue
            if path == "data.db" or (path.startswith("uploads/") and "/" not in path[len("uploads/"):]):
                out[path] = item["sha"]
        return commit_sha, out

    def read_blob(self, sha):
        blob = self._request("GET", f"{self.base}/git/blobs/{sha}")
        content = blob.get("content") or ""
        return base64.b64decode(content)

    def fetch_all(self):
        """拉取全部受管文件，返回 (commit_sha, {path: bytes})。"""
        commit_sha, managed = self.list_managed()
        files = {path: self.read_blob(sha) for path, sha in managed.items()}
        return commit_sha, files

    def push(self, changed, deleted):
        """把 changed={path: bytes} 写入仓库，并删除 deleted 中的路径。"""
        if not changed and not deleted:
            return None
        commit_sha, tree_sha = self.head()
        items = []
        for path, content in sorted(changed.items()):
            blob = self._request("POST", f"{self.base}/git/blobs", {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            })
            items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        for path in sorted(deleted):
            items.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
        tree = self._request("POST", f"{self.base}/git/trees", {
            "base_tree": tree_sha,
            "tree": items,
        })
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        commit = self._request("POST", f"{self.base}/git/commits", {
            "message": f"自动备份 {stamp}",
            "tree": tree["sha"],
            "parents": [commit_sha],
        })
        self._request("PATCH", f"{self.base}/git/refs/heads/{self.branch}", {
            "sha": commit["sha"],
            "force": False,
        })
        return commit["sha"]


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class SyncManager:
    def __init__(self, db_path, upload_dir, repo=None, branch=None, token=None,
                 log=print, interval=1.0):
        self.db_path = db_path
        self.upload_dir = upload_dir
        self.log = log
        self.interval = interval
        self.store = GitHubStore(
            repo or os.environ.get("DATA_REPO") or DEFAULT_REPO,
            branch or os.environ.get("DATA_BRANCH") or DEFAULT_BRANCH,
            token or os.environ.get("GITHUB_TOKEN") or "",
        )
        self._tracked = {}      # path -> sha256（当前远端已同步的版本）
        self._stop = threading.Event()
        self._thread = None
        self._sync_lock = threading.Lock()

    # ---- 本地快照 ----
    def snapshot_db(self):
        """用 SQLite backup API 生成一致的数据库快照（包含 WAL 中已提交的数据）。"""
        tmp = self.db_path + ".sync.tmp"
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(tmp + suffix)
            except OSError:
                pass
        src = sqlite3.connect(self.db_path, timeout=15)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        try:
            with open(tmp, "rb") as f:
                data = f.read()
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    os.remove(tmp + suffix)
                except OSError:
                    pass
        return data

    def collect_local(self):
        files = {}
        if os.path.isfile(self.db_path):
            files["data.db"] = self.snapshot_db()
        if os.path.isdir(self.upload_dir):
            for name in sorted(os.listdir(self.upload_dir)):
                if not name or name.startswith("."):
                    continue
                path = os.path.join(self.upload_dir, name)
                if not os.path.isfile(path):
                    continue
                with open(path, "rb") as f:
                    files[f"uploads/{name}"] = f.read()
        return files

    # ---- 启动拉取 ----
    def pull_on_startup(self):
        """从私有仓库恢复数据。返回是否有 data.db 被恢复。"""
        _, files = self.store.fetch_all()
        db_bytes = files.get("data.db")
        if db_bytes:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    os.remove(self.db_path + suffix)
                except OSError:
                    pass
            tmp = self.db_path + ".restore.tmp"
            with open(tmp, "wb") as f:
                f.write(db_bytes)
            os.replace(tmp, self.db_path)
        os.makedirs(self.upload_dir, exist_ok=True)
        for path, blob in files.items():
            if not path.startswith("uploads/"):
                continue
            name = path[len("uploads/"):]
            if not name or "/" in name or name.startswith("."):
                continue
            with open(os.path.join(self.upload_dir, name), "wb") as f:
                f.write(blob)
        # 基线：远端现有的受管文件
        self._tracked = {path: _sha256(blob) for path, blob in files.items()}
        return bool(db_bytes)

    # ---- 后台自动推送 ----
    def start(self):
        self._thread = threading.Thread(target=self._run, name="gh-sync", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def sync_once(self):
        """检查并同步一次，返回是否推送了新提交。"""
        with self._sync_lock:
            local = self.collect_local()
            local_hashes = {path: _sha256(blob) for path, blob in local.items()}
            changed = {path: local[path] for path, h in local_hashes.items()
                       if self._tracked.get(path) != h}
            deleted = [path for path in self._tracked if path not in local_hashes]
            if not changed and not deleted:
                return False
            self.store.push(changed, deleted)
            for path in changed:
                self._tracked[path] = local_hashes[path]
            for path in deleted:
                self._tracked.pop(path, None)
            self.log(f"[sync] 已自动备份到 GitHub 私有仓库："
                     f"更新 {len(changed)} 个文件，删除 {len(deleted)} 个")
            return True

    def _run(self):
        failures = 0
        while not self._stop.is_set():
            try:
                self.sync_once()
                failures = 0
                wait = self.interval
            except Exception as e:
                failures += 1
                self.log(f"[sync] 同步失败（将自动重试）: {e}")
                wait = min(10, 1.5 * failures)
            self._stop.wait(wait)
