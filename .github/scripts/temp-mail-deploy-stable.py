"""Deploy already-verified stable release artifacts to the existing tempemail services.
Only invoked by the trusted default-branch workflow, using its production environment.
No database, DNS, routes, bindings or variable-write API is used.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile

UPSTREAM = "dreamhunter2333/cloudflare_temp_email"
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
ID = re.compile(r"[0-9a-f-]{36}")
ASSETS = Path("release-assets")
PROJECT = "tempemail"
PREFIX = "Deploy upstream stable "


class Block(Exception):
    pass


def tagged_tuple(value):
    if not isinstance(value, str) or not TAG.fullmatch(value):
        raise Block("A stable release tag was not verified")
    return tuple(map(int, value[1:].split(".")))


def origin(value):
    if not re.fullmatch(r"https://[A-Za-z0-9][A-Za-z0-9.-]+", value or ""):
        raise Block("A required HTTPS origin is missing or malformed")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, headers=None, method="GET", data=None):
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": "temp-mail-stable-production", **(headers or {})
    }, method=method)
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=35) as resp:
        return resp.read(60 * 1024 * 1024 + 1)


def api_at(account, token):
    if not re.fullmatch(r"[0-9a-f]{32}", account or "") or not token:
        raise Block("Production account or narrow deployment token missing")
    root = f"https://api.cloudflare.com/client/v4/accounts/{account}"
    def cf(path, method="GET", data=None, content_type="application/json"):
        h = {"Authorization": "Bearer " + token, "Content-Type": content_type}
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        result = json.loads(request(root + path, headers=h, method=method, data=data))
        if not result.get("success"):
            raise Block("Cloudflare rejected an API operation")
        return result["result"]
    return cf


def check_diff(base, target, changes):
    if tagged_tuple(base) >= tagged_tuple(target):
        raise Block("Candidate is not newer than production")
    files = changes.get("files")
    if (changes.get("status") != "ahead" or changes.get("behind_by") != 0
            or not isinstance(files, list) or not 0 < len(files) < 300):
        raise Block("No complete forward-only upstream comparison; manual review required")
    for row in files:
        if not isinstance(row, dict) or not row.get("filename"):
            raise Block("Incomplete change entry")
        for name in filter(None, (row.get("filename"), row.get("previous_filename"))):
            if name.startswith("db/") or name.endswith(".sql"):
                raise Block("Database changes; manual review required")
            if name.startswith(("worker/", "frontend/", "pages/", ".github/config/")):
                if re.search(r"migrat|schema|db_api|wrangler|/\.env|(?:^|/)config(?:\.|/)|"
                             r"bindings?|pnpm-lock\.yaml", name, re.I):
                    raise Block("Schema, deployment config or dependency change; manual review required")
                if name.endswith(("/constants.ts", "/package.json")):
                    patch = row.get("patch")
                    if not isinstance(patch, str):
                        raise Block("Undisclosed runtime config diff")
                    changed = [line[1:].strip() for line in patch.splitlines()
                               if line.startswith(("+", "-"))]
                    if not changed or not all(re.fullmatch(
                        r"""(?:["']?version["']?|VERSION):\s*(?:['"]v['"]\s*\+\s*)?['"]v?\d+\.\d+\.\d+['"],?""",
                        line) for line in changed):
                        raise Block("Runtime config or dependency change; manual review required")


def multipart_script(code):
    b = "cf-release-" + uuid.uuid4().hex
    start = f"--{b}\r\n".encode()
    body = (start + b'Content-Disposition: form-data; name="metadata"\r\n'
            b'Content-Type: application/json\r\n\r\n{"main_module":"worker.js"}\r\n'
            + start + b'Content-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
            b'Content-Type: application/javascript+module\r\n\r\n' + code
            + f"\r\n--{b}--\r\n".encode())
    return f"multipart/form-data; boundary={b}", body


def local_asset(path, max_size=50 * 1024 * 1024):
    if not path.is_file() or not 0 < path.stat().st_size <= max_size:
        raise Block("Invalid prepared release asset")
    return path.read_bytes()


def ready_assets():
    tag = (ASSETS / "RELEASE.txt").read_text().splitlines()[0]
    tagged_tuple(tag)
    # Re-read the official latest release so an outdated or replaced artifact never publishes.
    off = json.loads(request(f"https://api.github.com/repos/{UPSTREAM}/releases/latest"))
    if off.get("tag_name") != tag or off.get("draft") or off.get("prerelease"):
        raise Block("Prepared release is no longer the official current stable release")
    data = {}
    for name in ("worker.js", "frontend.zip"):
        files = [x for x in off["assets"] if x["name"] == name]
        content = local_asset(ASSETS / name)
        if (len(files) != 1
                or files[0].get("digest") != "sha256:" + hashlib.sha256(content).hexdigest()):
            raise Block("Prepared bytes do not match the official release")
        data[name] = content
    return tag, data["worker.js"]


def configure_pages(path, worker_origin):
    with zipfile.ZipFile(ASSETS / "frontend.zip") as z:
        entries = z.infolist()
        if len(entries) > 3000 or sum(i.file_size for i in entries) > 100 * 1024 * 1024:
            raise Block("Frontend package expands beyond the allowed size")
        for i in entries:
            name = PurePosixPath(i.filename)
            if name.is_absolute() or ".." in name.parts or "\\" in i.filename or ":" in i.filename:
                raise Block("Unexpected archive path")
            # Only static assets; don't deploy an unexpected Pages Function.
            if name.parts[0] in {"functions", "_worker.js"}:
                raise Block("Unexpected server-side Pages code")
        z.extractall(path)
    index = path / "index.html"
    body = index.read_text(encoding="utf-8")
    pattern = r'(<script\b[^>]*\bid=["\']app-config["\'][^>]*>)(.*?)(</script>)'
    hits = list(re.finditer(pattern, body, re.S))
    if len(hits) != 1:
        raise Block("Unknown frontend runtime configuration format")
    hit = hits[0]
    cfg = json.loads(hit[2])
    cfg.update(API_BASE=worker_origin, DEFAULT_LANG="zh")
    index.write_text(body[:hit.start(2)] + json.dumps(cfg).replace("<", r"\u003c")
                     + body[hit.end(2):], encoding="utf-8")
    js = re.search(r'<script\b[^>]*type="module"[^>]*src="(/assets/[^"]+)"', body)
    if not js or not re.fullmatch(r"/assets/[a-zA-Z0-9_.-]+\.js", js[1]):
        raise Block("Unknown frontend entry script")
    return js[1], hashlib.sha256((path / js[1][1:]).read_bytes()).hexdigest()


def main():
    wid = f"/workers/scripts/{PROJECT}"
    pid = f"/pages/projects/{PROJECT}"
    cf = api_at(os.environ.get("CLOUDFLARE_ACCOUNT_ID"), os.environ.get("CLOUDFLARE_API_TOKEN"))
    worker_origin = origin(os.environ.get("TEMPMAIL_WORKER_ORIGIN"))
    pages_origin = origin(os.environ.get("TEMPMAIL_PAGES_ORIGIN"))
    tag, code = ready_assets()

    def web_worker_version():
        return json.loads(request(worker_origin + "/open_api/settings"))["version"]

    def worker_live():
        result = cf(wid + "/deployments")["deployments"][0]
        versions = result["versions"]
        if len(versions) != 1 or versions[0]["percentage"] != 100:
            raise Block("Existing Worker deployment is not single-version")
        version = versions[0]["version_id"]
        if not ID.fullmatch(version):
            raise Block("Worker rollback version missing")
        return version

    def pages_live():
        project = cf(pid)
        current = project["canonical_deployment"]
        if project["production_branch"] != "main" or current["latest_stage"]["status"] != "success":
            raise Block("Stable production Pages deployment missing")
        if not ID.fullmatch(current["id"]):
            raise Block("Pages rollback deployment missing")
        return current["id"], current["deployment_trigger"]["metadata"]["commit_message"]

    old_pages, message = pages_live()
    old_worker = worker_live()
    baseline = web_worker_version()
    tagged_tuple(baseline)
    if message != PREFIX + baseline:
        raise Block("Worker and Pages are not on the same verified production baseline")
    if tag == baseline:
        print(f"{tag} is already live; no writes.")
        return
    comparison = json.loads(request(f"https://api.github.com/repos/{UPSTREAM}/compare/{baseline}...{tag}"))
    check_diff(baseline, tag, comparison)

    with tempfile.TemporaryDirectory(prefix="temp-mail-pages-") as temp:
        path = Path(temp)
        script_path, expected = configure_pages(path, worker_origin)
        if worker_live() != old_worker or pages_live()[0] != old_pages or web_worker_version() != baseline:
            raise Block("Production changed during preflight; no writes")
        new_worker = None
        sent_worker = sent_pages = False
        try:
            ctype, body = multipart_script(code)
            sent_worker = True
            cf(wid + "/content", "PUT", body, ctype)
            new_worker = worker_live()
            if new_worker == old_worker:
                raise Block("Worker did not move to a new verified deployment")
            for _ in range(6):
                if web_worker_version() == tag:
                    break
                time.sleep(3)
            else:
                raise Block("New Worker version did not pass the settings check")
            sent_pages = True
            # Never print subprocess output containing account-specific details or URLs.
            result = subprocess.run([os.environ["WRANGLER_CLI"], "pages", "deploy",
                                     temp, "--project-name", PROJECT, "--branch", "main",
                                     "--commit-message", PREFIX + tag],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=240)
            if result.returncode != 0:
                raise Block("Pages publication failed")
            now_id, now_msg = pages_live()
            if now_id == old_pages or now_msg != PREFIX + tag:
                raise Block("New Pages deployment not confirmed")
            for _ in range(6):
                landing = request(pages_origin + "/").decode()
                if script_path in landing and hashlib.sha256(request(pages_origin + script_path)).hexdigest() == expected:
                    break
                time.sleep(3)
            else:
                raise Block("Public Pages assets did not match the prepared release")
            print(f"Production Worker and Pages verified at {tag}; no database writes.")
        except Exception:
            # Never revert an unrelated concurrent change. If the result cannot be
            # attributed to this job, stop and have the owner review live state.
            if sent_pages:
                try:
                    now_id, now_msg = pages_live()
                    if now_id != old_pages and now_msg == PREFIX + tag:
                        cf(pid + f"/deployments/{old_pages}/rollback", "POST")
                    elif now_id != old_pages:
                        print("Pages changed independently; no automatic rollback for it.")
                except Exception:
                    print("Pages rollback not verified; inspect Cloudflare before any retry.")
            if sent_worker:
                try:
                    live = worker_live()
                    if live != old_worker and (live == new_worker or (new_worker is None and web_worker_version() == tag)):
                        cf(wid + "/deployments", "POST", {"strategy": "percentage",
                           "versions": [{"version_id": old_worker, "percentage": 100}]})
                        print("Requested Worker rollback to the saved version.")
                    elif live != old_worker:
                        print("Worker change could not be attributed; no automatic rollback.")
                except Exception:
                    print("Worker rollback not verified; inspect Cloudflare before any retry.")
            raise Block("Publication stopped; verify current deployments before rerunning") from None


if __name__ == "__main__":
    try:
        main()
    except Block as error:
        print(f"Stopped: {error}")
        raise SystemExit(1)
    except Exception as error:
        print(f"Stopped without exposing request details ({type(error).__name__}); review the workflow.")
        raise SystemExit(1)
