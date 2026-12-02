"""Install and run the upstream PSD2Live MCP in an isolated project store."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
from contextlib import contextmanager
from urllib.request import Request, urlopen
import zipfile


VERSION = "3.8.5"
RELEASE = f"https://github.com/tsunehimatoi/psd2live/releases/download/v{VERSION}"
PROXY_URL = "https://raw.githubusercontent.com/tsunehimatoi/psd2live/ed7f0ee75d1a9eb74564105f21b00b0810938010/tools/mcp_proxy.py"
PROXY_SHA256 = "ae6df5898bc9927f2fbad6ce93f22ff14430210164cf080ea5395a093686692c"
ASSETS = {
    ("Windows", "x64"): ("windows-x64-portable.zip", "62974820b87298a11bfcb6817ea3d6fc42610caa4a0763a31138b53b87c940ac"),
    ("Windows", "arm64"): ("windows-arm64-portable.zip", "5a34521b04d6a8908cd44fd0cfc57f76f45fd930e5cbf451a5a953507fd4b9ff"),
    ("Linux", "x64"): ("linux-x64.tar.gz", "cf981b34aa91ab5df99b55495d8af96f700f51c649c9530adea96a4c4d050ec7"),
    ("Linux", "arm64"): ("linux-arm64.tar.gz", "582c312144c88c1a9573eb19618e97a25ac6cfea24a6a7269dbbf8ec9e1457c8"),
}
WINDOWS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def add_commands(commands):
    # AI_NOTE: Production setup is an explicit subcommand. Existing preview commands keep their entry points.
    mcp = commands.add_parser("mcp", help="PSD2Liveの制作MCPを導入・確認する")
    mcp.add_argument("--cache-dir", type=Path, help="ダウンロード・作業ストアの保存先")
    mcp.add_argument("--app", type=Path, help="既存のPSD2Live配布フォルダーまたはmacOSの.app")
    actions = mcp.add_subparsers(dest="action", required=True)
    actions.add_parser("install", help="上流の固定版とstdioプロキシを用意する")
    actions.add_parser("check", help="画面を開かずにサンプルへキーを打って書き出す")
    actions.add_parser("config", help="AIクライアントのMCP登録用JSONを出す")
    serve = actions.add_parser("serve", help="stdioでMCPクライアントに接続する")
    serve.add_argument("--store", type=Path, help="同じ作業ストアから再開する場合に指定")


def platform_key():
    # AI_NOTE: Match architecture names used by Python and by upstream release files.
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Windows" and not machine:
        machine = sysconfig.get_platform().removeprefix("win-")
    architecture = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    return system, architecture


def sha256(path):
    # AI_NOTE: Stream checksum reads so release archives never need to fit in memory.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(url, destination, checksum):
    # AI_NOTE: Commit a download to the cache only after its published SHA-256 matches.
    if destination.is_file() and sha256(destination) == checksum:
        return False
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        partial = Path(directory) / "download"
        request = Request(url, headers={"User-Agent": "live2d-portrait-motion-bootstrap"})
        with urlopen(request, timeout=60) as response, partial.open("wb") as output:
            shutil.copyfileobj(response, output)
        if sha256(partial) != checksum:
            raise ValueError(f"ダウンロードした {destination.name} のSHA-256が一致しません")
        partial.replace(destination)
    return True


def launcher(root):
    # AI_NOTE: Use the packaged Java console on Windows so no desktop window is needed.
    system, _ = platform_key()
    if system == "Windows":
        candidates = [root, *root.glob("*/")]
        for directory in candidates:
            java = directory / "runtime/bin/java.exe"
            app = directory / "app"
            if java.is_file() and list(app.glob("*.jar")):
                return [
                    str(java), "-Djava.awt.headless=true",
                    f"-Dcompose.application.resources.dir={app / 'resources'}",
                    f"-Dskiko.library.path={app}", "-cp", str(app / "*"), "io.github.psd2live.MainKt",
                ]
    elif system == "Linux":
        for binary in (root / "bin/PSD2Live", *root.glob("*/bin/PSD2Live")):
            if binary.is_file() and os.access(binary, os.X_OK):
                return [str(binary)]
    elif system == "Darwin":
        binary = root / "Contents/MacOS/PSD2Live"
        if binary.is_file() and os.access(binary, os.X_OK):
            return [str(binary)]
    raise ValueError(f"PSD2Liveの起動ファイルが見つかりません: {root}")


def install(cache, application, proxy):
    # AI_NOTE: Keep the official distribution separate from both the Git checkout and personal system installations.
    cache.mkdir(parents=True, exist_ok=True)
    if application is None:
        key = platform_key()
        if key not in ASSETS:
            raise ValueError(
                f"自動導入の対象外です ({key[0]} / {key[1]})。"
                "上流の配布物を用意し、mcp --app <パス> install を実行してください"
            )
        suffix, checksum = ASSETS[key]
        filename = f"PSD2Live-{VERSION}-{suffix}"
        archive = cache / filename
        application = cache / f"psd2live-{VERSION}"
        if application.is_dir():
            launcher(application)
        else:
            download(f"{RELEASE}/{filename}", archive, checksum)
            with tempfile.TemporaryDirectory(dir=cache) as temporary:
                extracted = Path(temporary) / "app"
                extracted.mkdir()
                if suffix.endswith(".zip"):
                    with zipfile.ZipFile(archive) as package:
                        package.extractall(extracted)
                else:
                    with tarfile.open(archive) as package:
                        package.extractall(extracted, filter="data")
                launcher(extracted)
                try:
                    extracted.rename(application)
                except OSError:
                    if not application.is_dir():
                        raise
                    launcher(application)
    launcher(application)
    download(PROXY_URL, proxy, PROXY_SHA256)
    print(f"PASS PSD2Live {VERSION} の配布物とMCPプロキシを用意しました")
    print("次に python bootstrap.py mcp check を実行してください。")


@contextmanager
def headless(application, store):
    # AI_NOTE: Let PSD2Live bind port zero so parallel launches cannot contend for a reserved port.
    token = secrets.token_urlsafe(48)
    store.mkdir(parents=True, exist_ok=True)
    command = launcher(application) + ["mcp", "--port", "0", "--token", token, "--store", str(store), "--profile", "core"]
    with tempfile.TemporaryDirectory(prefix="live2d-mcp-log-") as temporary:
        log_path = Path(temporary) / "server.log"
        with log_path.open("wb") as output:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output, creationflags=WINDOWS_FLAGS)
        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and process.poll() is None:
                detail = log_path.read_text(encoding="utf-8", errors="replace")
                ready = re.search(r"^endpoint (http://127\.0\.0\.1:[1-9]\d*/mcp)$", detail, re.MULTILINE)
                if ready:
                    break
                time.sleep(0.15)
            else:
                detail = log_path.read_text(encoding="utf-8", errors="replace").replace(token, "[TOKEN]").strip()
                raise ValueError(f"PSD2LiveのヘッドレスMCPを起動できませんでした\n{detail[-1600:]}")
            yield ready.group(1), token
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=8)


def load_proxy(proxy, endpoint):
    # AI_NOTE: Use the pinned upstream client for protocol negotiation and its asynchronous job handling.
    spec = importlib.util.spec_from_file_location("psd2live_proxy", proxy)
    if spec is None or spec.loader is None:
        raise ValueError(f"MCPプロキシを読み込めません: {proxy}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    setattr(module, "ENDPOINT", endpoint)
    return module


def check(app, proxy, root):
    # AI_NOTE: Exercise the actual MCP authoring path on a clone-tracked sample and disposable output.
    sample = root / "live2d-face-rig-v1" / "face-rig.cmo3"
    with tempfile.TemporaryDirectory(prefix="live2d-mcp-check-") as temporary:
        work = Path(temporary)
        target = work / "export"
        target.mkdir()
        with headless(app, work / "store") as (endpoint, token):
            module = load_proxy(proxy, endpoint)
            try:
                with module.Client(endpoint=endpoint, token=token) as client:
                    if "workspace_call" not in client.tools():
                        raise ValueError("予定していたPSD2Live MCPの操作がありません")
                    client.edit("project_import_cmo3", path=str(sample), mode="new")
                    client.edit("motion_put", clip={"id": "bootstrap_blink", "name": "Bootstrap blink", "duration": 1.0, "fps": 30})
                    for second, value in ((0, 1.0), (0.5, 0.0), (1, 1.0)):
                        client.edit("motion_set_key", id="bootstrap_blink", parameter="ParamEyeLOpen", key={"time": second, "value": value})
                    client.edit("project_export_model", output_directory=str(target))
            except module.McpError as error:
                raise ValueError(str(error)) from error
        pairs = list(target.glob("*.can3"))
        if len(pairs) != 1 or not pairs[0].with_suffix(".cmo3").is_file():
            raise ValueError("MCPの書き出しに .cmo3/.can3 が揃っていません")
        from scripts.live2d.cubism_export_check import ExpectedKey, verify_export

        verdict = verify_export(
            str(pairs[0].with_suffix(".cmo3")), str(pairs[0]),
            [ExpectedKey("ParamEyeLOpen", 15, 0.0)], expect_free_atlas=False,
        )
        if not verdict["ok"]:
            raise ValueError(f"書き出したキーを読み戻せません: {verdict.get('errors')}")
    print("PASS ヘッドレスMCP接続、サンプル読込、瞬きキー3点、CMO3/CAN3の実書き出しと中間キー")


def run(args, root):
    # AI_NOTE: Stdio mode keeps diagnostics on stderr and gives the unmodified upstream proxy the MCP stream.
    if sys.version_info < (3, 11):
        print("FAIL PSD2Live MCPの導入にはPython 3.11以降が必要です", file=sys.stderr)
        return 1
    cache = (args.cache_dir or root / ".live2d-tools").resolve()
    explicit_app = args.app.resolve() if args.app else None
    app = explicit_app or cache / f"psd2live-{VERSION}"
    proxy = cache / f"mcp_proxy-{VERSION}.py"
    try:
        if args.action == "install":
            install(cache, explicit_app, proxy)
            return 0
        if args.action == "config":
            flags = ["--cache-dir", str(cache)]
            if explicit_app:
                flags += ["--app", str(explicit_app)]
            print(json.dumps({"mcpServers": {"psd2live": {
                "command": sys.executable,
                "args": [str(root / "bootstrap.py"), "mcp", *flags, "serve"],
            }}}, ensure_ascii=False, indent=2))
            return 0
        if not proxy.is_file() or sha256(proxy) != PROXY_SHA256:
            raise ValueError("PSD2LiveのMCPプロキシを用意してください。先に mcp install を実行します")
        if args.action == "check":
            check(app, proxy, root)
            return 0
        stores = cache / "stores"
        stores.mkdir(parents=True, exist_ok=True)
        store = args.store.resolve() if args.store else Path(tempfile.mkdtemp(prefix="session-", dir=stores))
        with headless(app, store) as (endpoint, token):
            env = {**os.environ, "PSD2LIVE_MCP_ENDPOINT": endpoint, "PSD2LIVE_MCP_TOKEN": token, "PYTHONIOENCODING": "utf-8"}
            return subprocess.call(
                [sys.executable, str(proxy)],
                stdin=sys.stdin.buffer, stdout=sys.stdout.buffer, stderr=sys.stderr.buffer,
                env=env, creationflags=WINDOWS_FLAGS,
            )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
