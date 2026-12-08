from __future__ import annotations

import hashlib
import json
import os
import re
import platform as py_platform
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tarfile
import time
import zipfile
import shlex
from uuid import uuid4

from app_paths import resource_root, runtime_home, is_frozen
from external_process import external_env, external_libraries
from installer.cpu_variants import choose_engine
from https_client import verified_urlopen


def repo_root() -> Path:
    return resource_root()


# ---------- console language ----------
def _ui_is_japanese() -> bool:
    """Japanese Windows display language / ja locale -> Japanese console messages, else English."""
    forced = (os.environ.get("SHOGI_ANALYZER_LANG") or "").strip().lower()
    if forced:
        return forced.startswith("ja")
    if os.name == "nt":
        try:
            import ctypes

            return (ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF) == 0x11  # LANG_JAPANESE
        except Exception:
            pass
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(key)
        if value:
            return value.lower().startswith("ja")
    try:
        import locale

        return (locale.getlocale()[0] or "").lower().startswith(("ja", "japanese"))
    except Exception:
        return False


UI_JA = _ui_is_japanese()
# the server (started from run.py) prints in the same language
os.environ.setdefault("SHOGI_ANALYZER_LANG", "ja" if UI_JA else "en")


def tr(ja: str, en: str) -> str:
    return ja if UI_JA else en


def run_streamed(cmd: list[str], cwd: str | None = None, env: dict[str, str] | None = None) -> int:
    """Run a command and forward its output line by line through sys.stdout.

    Child processes write to the console directly, so without this their output
    would bypass the console log (sys.stdout is tee'd to console.log by run.py).
    """
    env = external_env(env)
    env.setdefault("PYTHONIOENCODING", "utf-8")  # read as UTF-8 below
    with external_libraries():
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
    return proc.wait()


def _server_data_dir(root: Path) -> Path:
    return runtime_home() / "server" / "data"


# ---------- settings file (.env) ----------
# keys whose relative values are resolved against the folder of the .env file
_ENV_PATH_KEYS = {"SHOGI_ANALYZER_ENGINE_PATH", "SHOGI_ANALYZER_ENGINE_EVAL_DIR"}


def portable_path(path: str | Path, base: Path) -> str:
    """Path to store in .env / engine_config.json: relative to base (with "/") when it lies
    inside base, so the whole folder can be moved; otherwise absolute (with "/")."""
    if not str(path).strip():
        return ""
    p = Path(path).expanduser()
    try:
        return p.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return p.resolve().as_posix()


def resolve_portable(value: str, base: Path) -> str:
    """Inverse of portable_path: relative values are taken from base."""
    if not (value or "").strip():
        return ""
    p = Path(value).expanduser()
    return str(p if p.is_absolute() else (base / p).resolve())


def env_file_path() -> Path:
    """<repo>/.env (ignored by git)."""
    return runtime_home() / ".env"


def ensure_env_file(root: Path) -> tuple[Path, bool]:
    """Create <runtime>/.env from .env.template on first run. Returns (path, created)."""
    path = env_file_path()
    if path.exists():
        return path, False
    template = root / ".env.template"
    path.parent.mkdir(parents=True, exist_ok=True)
    if template.exists():
        shutil.copyfile(template, path)
    else:
        path.write_text("# ShogiAnalyzer settings\n", encoding="utf-8")
    return path, True


def read_env_value(path: Path, key: str) -> str:
    """Value of KEY in the settings file ("" when missing or empty)."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return ""
    for raw in lines:
        line = raw.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip("'\"")
    return ""


def _write_settings(path: Path, values: dict[str, str]) -> None:
    content = "".join(f"{line}\n" for line in _settings_lines(path, values)).encode("utf-8")
    tmp = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as temporary:
            temporary.write(content)
        if path.exists():
            tmp.chmod(path.stat().st_mode & 0o777)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _settings_lines(path: Path, values: dict[str, str]) -> list[str]:
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    remaining = set(values)
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in values:
                # Rewrite every occurrence so an old duplicate cannot override an empty value.
                lines[index] = f"{key}={values[key]}"
                remaining.discard(key)
    lines.extend(f"{key}={value}" for key, value in values.items() if key in remaining)
    return lines


def fill_env_value(path: Path, key: str, value: str) -> bool:
    """Write KEY=value into the settings file if KEY is missing or empty there.

    Values the user typed are never overwritten. Returns True when the file changed.
    """
    if not value or read_env_value(path, key):
        return False
    _write_settings(path, {key: value})
    return True


def load_env_file(path: Path) -> dict[str, str]:
    """Apply KEY=VALUE lines from the settings file to os.environ.

    - variables already set in the real environment win
    - empty values are ignored (= use the default / automatic setting)
    - relative paths are taken from the folder of the .env file
    """
    applied: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return applied
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if not key or not value or key in os.environ:
            continue
        if key in _ENV_PATH_KEYS:
            p = Path(value).expanduser()
            if not p.is_absolute():
                p = (path.parent / p).resolve()
            value = str(p)
        os.environ[key] = value
        applied[key] = value
    return applied


def _db_path(root: Path) -> Path:
    return _server_data_dir(root) / "app.db"


def load_manifest(root: Path) -> dict:
    p = root / "installer" / "manifest.json"
    return json.loads(p.read_text(encoding="utf-8"))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with verified_urlopen(url) as r, tmp.open("wb") as f:
        shutil.copyfileobj(r, f)
    tmp.replace(dst)


def _log_installer_event(root: Path, *, kind: str, payload: dict) -> None:
    db_path = _db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS installer_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at TEXT NOT NULL,
              kind TEXT NOT NULL,
              payload_json TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO installer_events (created_at, kind, payload_json) VALUES (?,?,?)",
            (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), kind, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def _arch_key() -> str:
    arch = py_platform.machine().lower()
    return {"x86_64": "amd64", "x64": "amd64", "aarch64": "arm64"}.get(arch, arch)


def _platform_key() -> str:
    return f"{_os_key()}_{_arch_key()}"


def ensure_requirements(root: Path) -> bool:
    """Install server requirements into the active venv (current python).

    run.bat は system python で起動され得るので、installer/run.py が venv python に
    リランしてから、この関数を呼ぶ前提。
    """
    req = root / "server" / "requirements.txt"
    if not req.exists():
        print(tr(f"[installer] エラー: requirements.txt が見つかりません: {req}", f"[installer] ERROR: requirements not found: {req}"))
        return False

    marker_dir = Path(sys.prefix)
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = marker_dir / ".requirements_sha256"
    want = _sha256_file(req)
    have = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
    if have == want:
        return True

    print(tr("[installer] Python のパッケージをインストールしています（.venv）...", "[installer] Installing Python requirements into .venv ..."))
    rc = run_streamed([sys.executable, "-m", "pip", "install", "-U", "pip"], cwd=str(root))
    if rc != 0:
        print(tr("[installer] エラー: pip の更新に失敗しました", "[installer] ERROR: pip upgrade failed"))
        return False
    # Always upgrade to ensure extras/websocket deps are installed even if uvicorn was previously installed without extras.
    rc = run_streamed([sys.executable, "-m", "pip", "install", "--upgrade", "-r", str(req)], cwd=str(root))
    if rc != 0:
        print(tr("[installer] エラー: Python パッケージのインストールに失敗しました", "[installer] ERROR: requirements install failed"))
        return False
    marker.write_text(want + "\n", encoding="utf-8")
    return True


def ensure_cloudflared(root: Path) -> Path | None:
    """Return path to cloudflared binary, downloading it if needed."""
    manifest = load_manifest(root)
    urls = manifest.get("cloudflared") or {}
    url = urls.get(f"{_platform_key()}_url")
    if not url:
        print(tr("[installer] cloudflared: この環境用のダウンロード先がないため Quick Tunnel は使えません", "[installer] cloudflared: manifest has no download url; Quick Tunnel disabled"))
        return None

    bin_dir = runtime_home() / "tools" / "cloudflared"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    dst = bin_dir / exe_name
    if dst.exists() and dst.stat().st_size > 0:
        return dst

    print(tr("[installer] cloudflared をダウンロードしています ...", "[installer] Downloading cloudflared ..."))
    try:
        if str(url).endswith(".tgz"):
            archive = bin_dir / "cloudflared.tgz"
            _download(str(url), archive)
            # Copy exactly the executable, never extract arbitrary archive paths.
            with tarfile.open(archive, "r:gz") as package:
                member = next((item for item in package.getmembers()
                    if item.name.lstrip("./") == "cloudflared" and item.isfile()), None)
                if member is None:
                    raise RuntimeError("cloudflared missing from archive")
                with package.extractfile(member) as source, dst.with_suffix(".tmp").open("wb") as target:
                    shutil.copyfileobj(source, target)
                dst.with_suffix(".tmp").replace(dst)
        else:
            _download(str(url), dst)
        if os.name != "nt":
            dst.chmod(dst.stat().st_mode | 0o111)
        _log_installer_event(root, kind="download", payload={"asset": "cloudflared", "url": url, "path": str(dst)})
        return dst
    except Exception as exc:
        print(tr(f"[installer] cloudflared のダウンロードに失敗しました: {exc}", f"[installer] cloudflared download failed: {exc}"))
        _log_installer_event(root, kind="download_error", payload={"asset": "cloudflared", "url": url, "error": str(exc)})
        return None


def list_existing_tunnels(cloudflared: Path) -> str | None:
    """Best-effort: list locally-managed tunnels (requires login)."""
    try:
        with external_libraries():
            res = subprocess.run(
                [str(cloudflared), "tunnel", "list"],
                env=external_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=6,
            )
        if res.returncode != 0:
            return None
        out = (res.stdout or "").strip()
        return out if out else None
    except Exception:
        return None


def _print_license(license_name: str, links: list[tuple[str, str]]) -> None:
    """License line + links (terms / license pages) of a third-party download."""
    print(tr(f"  ライセンス: {license_name or '配布元に明記なし'}", f"  license: {license_name or 'not stated by the distributor'}"))
    for label_ja_en, url in links:
        if url:
            ja, en = label_ja_en.split("|")
            print(tr(f"  {ja}: {url}", f"  {en}: {url}"))


def _prompt_consent(what_ja: str, what_en: str) -> bool:
    """y only when the user agrees to the distributor's terms / license (default: no)."""
    print(tr(
        f"  ※ {what_ja}の利用の範囲は、配布元の規約・ライセンス条項に従います。\n"
        "     上のリンク先の内容に同意する場合のみ y を入力してください（同意しない場合は Enter / n）。",
        f"  * Use of this {what_en} is governed by the distributor's terms and license.\n"
        "    Enter y only if you agree to them (see the links above); Enter / n to decline.",
    ))
    return _prompt_yes_no(tr(
        f"配布元の規約・ライセンスに同意して{what_ja}をダウンロードしますか？",
        f"Agree to the distributor's terms/license and download this {what_en}?",
    ))


def ask_password_protection(env_path: Path) -> None:
    """First run: ask whether to turn password protection on; the answer goes into .env.

    Only the ON/OFF choice is made here. The password itself is set on the first browser
    screen that connects (see server/app/auth.py).
    """
    key = "SHOGI_ANALYZER_PASSWORD"
    if read_env_value(env_path, key):
        return  # already chosen (edit .env to change it)
    if (os.environ.get(key) or "").strip():
        return  # given as an OS environment variable
    if not sys.stdin.isatty():
        return  # cannot ask now: stays OFF and is asked on the next interactive start
    print(tr(
        "\n[installer] パスワード保護\n"
        "  公開アドレス（Quick Tunnel / 固定アドレス）で使う場合は、有効にすることをおすすめします。\n"
        "  有効にした場合、パスワードは最初にブラウザで接続した画面で設定します（ログインは 30 日間有効）。\n"
        "  あとから .env の SHOGI_ANALYZER_PASSWORD（TRUE / FALSE）で変更できます。",
        "\n[installer] Password protection\n"
        "  Recommended when you use a public address (Quick Tunnel / fixed address).\n"
        "  If enabled, you set the password on the first browser screen that connects (logins last 30 days).\n"
        "  You can change it later with SHOGI_ANALYZER_PASSWORD (TRUE / FALSE) in .env.",
    ))
    value = "TRUE" if _prompt_yes_no(tr("パスワード保護を有効にしますか？", "Enable password protection?")) else "FALSE"
    if fill_env_value(env_path, key, value):
        print(tr(f"[installer] .env に保存: {key}={value}", f"[installer] Saved in .env: {key}={value}"))
    os.environ[key] = value


def _prompt_yes_no(msg: str, default_no: bool = True) -> bool:
    # NOTE: On some terminals (and on Windows in some launchers) isatty() can be false
    # even though input() works. Prefer to try prompting and gracefully fall back.
    if not sys.stdin.isatty():
        print(f"{msg} {'[y/N]' if default_no else '[Y/n]'} " + tr("（入力できない環境を検出）", "(non-interactive detected)"))
        # If stdin is truly non-interactive, input() will raise EOFError.
    suffix = "[y/N]" if default_no else "[Y/n]"
    try:
        ans = input(f"{msg} {suffix} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False if default_no else True
    if not ans:
        return not default_no
    return ans in {"y", "yes"}


def find_existing_cloudflared_config() -> list[Path]:
    """Return candidate cloudflared config paths on this machine."""
    candidates: list[Path] = []
    try:
        home = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or str(Path.home()))
    except Exception:
        home = Path.home()
    cfdir = home / ".cloudflared"
    for name in ("config.yml", "config.yaml"):
        p = cfdir / name
        if p.exists() and p.is_file():
            candidates.append(p)
    # project-local override
    for name in ("cloudflared.yml", "cloudflared.yaml", "config.yml", "config.yaml"):
        p = runtime_home() / name
        if p.exists() and p.is_file() and p not in candidates:
            candidates.append(p)
    return candidates


def parse_cloudflared_config(config_path: Path) -> dict:
    """Best-effort YAML parsing without dependencies.

    We only need:
    - tunnel: <NAME or UUID>
    - credentials-file: <path>
    - ingress[].hostname
    """
    text = config_path.read_text(encoding="utf-8", errors="ignore")
    tunnel = None
    creds = None
    hostnames: list[str] = []

    # tunnel: xxx
    m = re.search(r"^\s*tunnel\s*:\s*([^#\n]+)", text, re.MULTILINE)
    if m:
        tunnel = m.group(1).strip().strip('"').strip("'")
    m = re.search(r"^\s*credentials-file\s*:\s*([^#\n]+)", text, re.MULTILINE)
    if m:
        creds = m.group(1).strip().strip('"').strip("'")

    for m in re.finditer(r"^\s*hostname\s*:\s*([^#\n]+)", text, re.MULTILINE):
        h = m.group(1).strip().strip('"').strip("'")
        if h and h not in hostnames:
            hostnames.append(h)

    return {
        "config_path": str(config_path),
        "tunnel": tunnel,
        "credentials_file": creds,
        "hostnames": hostnames,
    }


def _engine_config_path(root: Path) -> Path:
    return _server_data_dir(root) / "engine_config.json"


_CONFIG_PATH_KEYS = ("engine_path", "engine_eval_dir")


def _load_engine_config(root: Path) -> dict:
    """Saved engine choice; paths are stored relative to the app folder and returned absolute."""
    p = _engine_config_path(root)
    if not p.exists():
        return {}
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if not isinstance(cfg, dict):
        return {}
    for key in _CONFIG_PATH_KEYS:
        if cfg.get(key):
            cfg[key] = resolve_portable(str(cfg[key]), runtime_home())
    return cfg


def _save_engine_config(root: Path, cfg: dict) -> None:
    p = _engine_config_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    out = dict(cfg)
    for key in _CONFIG_PATH_KEYS:
        if out.get(key):
            out[key] = portable_path(str(out[key]), runtime_home())
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _os_key() -> str:
    return {"win32": "windows", "darwin": "darwin", "linux": "linux"}.get(sys.platform, sys.platform)


def _has_os_variant(engine: dict) -> bool:
    return _pick_engine_variant(engine) is not None


def _pick_engine_variant(engine: dict) -> dict | None:
    system, arch = _os_key(), _arch_key()
    cpu_flags = None
    for variant in engine.get("platforms") or []:
        if variant["os"] != system or variant["arch"] != arch:
            continue
        if (minimum := variant.get("glibc_min")) and not _has_glibc(minimum):
            continue
        if required := variant.get("cpu_flags"):
            if cpu_flags is None:
                cpu_flags = {f.replace("_", "").replace(".", "") for f in _cpu_flags()}
                if "bmi" in cpu_flags:
                    cpu_flags.add("bmi1")
            if not set(required) <= cpu_flags:
                continue
        return variant
    return None


def _has_glibc(minimum: str) -> bool:
    # platform.libc_ver() scans the current executable, not the host's runtime.
    try:
        version = os.confstr("CS_GNU_LIBC_VERSION") or ""
    except (OSError, ValueError):
        return False
    match = re.fullmatch(r"glibc (\d+)\.(\d+).*", version)
    return bool(match and tuple(map(int, match.groups())) >= tuple(map(int, minimum.split("."))))


def _sha256_verify_if_present(path: Path, sha256_hex: str) -> None:
    sha256_hex = (sha256_hex or "").strip().lower()
    if not sha256_hex:
        return
    got = _sha256_file(path).lower()
    if got != sha256_hex:
        raise RuntimeError(f"sha256 mismatch for {path.name}: got {got} expected {sha256_hex}")


def _extract_archive(archive: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    suf = archive.suffix.lower()
    if suf == ".zip":
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest_dir)
        return
    if suf == ".7z":
        try:
            import py7zr  # type: ignore
        except Exception as e:
            raise RuntimeError(
                "py7zr is required to extract .7z archives. It should be installed automatically; "
                "please re-run run.bat/run.sh."
            ) from e
        with py7zr.SevenZipFile(str(archive), mode="r") as z:
            z.extractall(path=str(dest_dir))
        return
    # fallback
    shutil.unpack_archive(str(archive), str(dest_dir))


def _cpu_flags() -> set[str]:
    flags: set[str] = set()
    # imported here, not at module load: on the first run py-cpuinfo is installed only after
    # this module was imported, and a missing module meant "no AVX2" (slow SSE4.2 build/exe)
    try:
        import cpuinfo as _cpuinfo  # type: ignore

        info = _cpuinfo.get_cpu_info()
        flags = {str(f).lower() for f in (info.get("flags") or [])}
    except Exception:
        flags = set()
    if not flags and Path("/proc/cpuinfo").exists():
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("flags"):
                    flags = set(line.split(":", 1)[1].lower().split())
                    break
        except OSError:
            pass
    return flags


def _choose_best_engine_exe(engine_root: Path, type_hint: str = "") -> Path | None:
    return choose_engine(engine_root, _os_key(), _arch_key(), _cpu_flags(), type_hint)


def guess_eval_dir_from_exe(exe_path: Path) -> Path | None:
    """Best-effort guess of eval directory for NNUE engines.

    This repo's installer extracts engine binaries under:
      engines/<engine_id>/_engine_extract/<exe>
    and places nn.bin under:
      engines/<engine_id>/eval/nn.bin

    Many USI engines also default to <exe_dir>/eval.
    """

    exe_path = Path(exe_path)
    candidates: list[Path] = []
    try:
        candidates.append(exe_path.parent / "eval")
        candidates.append(exe_path.parent.parent / "eval")
        candidates.append(exe_path.parent.parent.parent / "eval")
    except Exception:
        pass

    seen: set[str] = set()
    for parent in exe_path.parents:
        # Staged engine folders have a sibling eval directory at the package root,
        # even if the author's binary is nested in more than two directories.
        if parent.name == "_engine_extract":
            candidates.append(parent.parent / "eval")
            break

    for d in candidates:
        try:
            key = str(d.resolve())
        except Exception:
            key = str(d)
        if key in seen:
            continue
        seen.add(key)

        try:
            if (d / "nn.bin").exists():
                return d
            if d.exists() and d.is_dir():
                # Any files under eval/ are acceptable as a directory hint.
                for p in d.iterdir():
                    if p.is_file():
                        return d
        except Exception:
            continue

    return None


def _download_eval_if_needed(root: Path, engine: dict, engines_dir: Path) -> Path | None:
    """Download and extract eval assets to engines_dir/eval, returning eval_dir."""
    eval_meta = engine.get("eval") or {}
    eval_id = (eval_meta.get("id") or "").strip()
    if not eval_id:
        return None

    manifest = load_manifest(root)
    evals = manifest.get("evals") or []
    item = next((e for e in evals if (e.get("id") or "").strip() == eval_id), None)
    if not item:
        return None

    url = (item.get("url") or "").strip()
    if not url:
        return None

    print(tr("\n[installer] 評価関数のダウンロード", "\n[installer] Evaluation download"))
    print(tr(f"  名前      : {item.get('name') or eval_id}", f"  name   : {item.get('name') or eval_id}"))
    if item.get("author"):
        print(tr(f"  作者      : {item.get('author')}", f"  author : {item.get('author')}"))
    _print_license(
        str(item.get("license") or ""),
        [("配布ページ|page", str(item.get("license_url") or "")), ("規約|terms", str(item.get("terms_url") or ""))],
    )
    print(tr(f"  ダウンロード元: {url}", f"  download: {url}"))
    if not _prompt_consent("評価関数", "evaluation file"):
        return None

    eval_dir = engines_dir / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    filename = Path(url.split("?")[0]).name or "eval.bin"
    dst = engines_dir / filename
    try:
        _download(url, dst)
        _sha256_verify_if_present(dst, str(item.get("sha256") or ""))
        _log_installer_event(root, kind="download", payload={"asset": "eval", "eval_id": eval_id, "url": url, "path": str(dst)})
    except Exception as exc:
        print(tr(f"[installer] 評価関数のダウンロードに失敗しました: {exc}", f"[installer] eval download failed: {exc}"))
        _log_installer_event(root, kind="download_error", payload={"asset": "eval", "eval_id": eval_id, "url": url, "error": str(exc)})
        return None

    # Extract if archive
    if dst.suffix.lower() in {".zip", ".7z"}:
        try:
            tmp = engines_dir / "_eval_extract"
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            _extract_archive(dst, tmp)
            # find nn.bin
            nn = None
            for p in tmp.rglob("nn.bin"):
                if p.is_file():
                    nn = p
                    break
            if nn is None:
                raise RuntimeError("Missing nn.bin")
            # The files next to nn.bin contain matching evaluation settings and data.
            for p in nn.parent.iterdir():
                if p.is_file():
                    shutil.copy2(p, eval_dir / p.name)
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception as exc:
            print(tr(f"[installer] 評価関数の展開に失敗しました: {exc}", f"[installer] eval extract failed: {exc}"))
            return None
    else:
        # direct file: if it is nn.bin, put it
        if dst.name.lower() == "nn.bin":
            shutil.copy2(dst, eval_dir / "nn.bin")
    return eval_dir if (eval_dir / "nn.bin").is_file() else None


def _download_engine_variant(root: Path, engine: dict) -> Path | None:
    variant = _pick_engine_variant(engine)
    if not variant:
        return None
    url = (variant.get("url") or "").strip()
    build = variant.get("build") or {}
    if not url and not build:
        return None

    name = (engine.get("name") or engine.get("id") or "engine").strip()
    lic = (engine.get("license_url") or "").strip()
    terms = (engine.get("terms_url") or "").strip()

    eval_meta = engine.get("eval") or {}
    eval_in_archive = bool(eval_meta.get("in_archive"))

    engine_dir = runtime_home() / "engines" / engine["id"]
    # Match the selected platform/CPU and archive revision before reusing a managed installation.
    key = hashlib.sha256(json.dumps(variant, sort_keys=True).encode()).hexdigest()[:16]
    for cached in sorted(engine_dir.glob(f"{key}-*")):
        if cached.is_dir():
            candidate = _installed_engine(cached, engine, variant)
            if candidate:
                print(tr("[installer] 導入済みのファイルを使います。", "[installer] Using the installed engine."))
                return candidate

    if build.get("target_cpu"):
        missing = [tool for tool in ("make", "clang++" if _os_key() == "darwin" else "c++") if not shutil.which(tool)]
        if missing:
            help_text = "xcode-select --install" if _os_key() == "darwin" else "sudo apt install build-essential"
            print(tr(f"[installer] ビルドツールが必要です: {', '.join(missing)}。導入例: {help_text}",
                     f"[installer] Build tools required: {', '.join(missing)}. Example: {help_text}"))
            return None

    print(tr("\n[installer] エンジンのダウンロード", "\n[installer] Engine download"))
    print(tr(f"  名前      : {name}", f"  name   : {name}"))
    if engine.get("author"):
        print(tr("  作者      : ", "  author : ") + engine["author"])
    _print_license(str(engine.get("license") or ""), [("ライセンス条項|license text", lic), ("規約|terms", terms)])
    if eval_in_archive:
        # the evaluation file comes in the same download: its terms are shown here, before the one consent
        print(tr(f"  評価関数  : {eval_meta.get('name') or eval_meta.get('id')}（同じファイルに入っています）",
                 f"  eval   : {eval_meta.get('name') or eval_meta.get('id')} (in the same download)"))
        _print_license(str(eval_meta.get("license") or ""), [("評価関数の配布ページ|eval page", str(eval_meta.get("license_url") or ""))])
    if url:
        print(tr(f"  ダウンロード元: {url}", f"  download: {url}"))
        if build:
            print(tr("  （この環境向けの実行ファイルはないため、同じファイルに入っているソースからビルドします）",
                     "  (no binary for this platform: built from the source in the same download)"))
        what = ("エンジンと評価関数", "engine and evaluation file") if eval_in_archive else ("エンジン", "engine")
        if not _prompt_consent(*what):
            return None
    else:
        # build flow
        print(tr("  （この環境向けのビルド済みファイルはありません）", "  (no prebuilt binary for this platform)"))
        git_url = (build.get("git") or "").strip()
        tag = (build.get("tag") or "").strip()
        if git_url:
            print(tr(f"  ソース   : {git_url} {tag or ''}", f"  source: {git_url} {tag or ''}"))
        if not _prompt_consent("エンジン（ソースからビルド）", "engine (built from source)"):
            return None

    engine_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=engine_dir) as temp:
        staged = Path(temp) / "package"
        staged.mkdir()
        best = _prepare_engine(root, engine, variant, staged)
        if best is None:
            return None
        installed = engine_dir / f"{key}-{uuid4().hex[:8]}"
        staged.rename(installed)
        return installed / best.relative_to(staged)


def _prepare_engine(root: Path, engine: dict, variant: dict, engines_dir: Path) -> Path | None:
    url = (variant.get("url") or "").strip()
    build = variant.get("build") or {}
    eval_meta = engine.get("eval") or {}
    extracted_root = engines_dir / "_engine_extract"

    if url:
        # "filename": for links whose path is not the file name (e.g. Google Drive)
        filename = (variant.get("filename") or "").strip() or Path(url.split("?")[0]).name or "engine.bin"
        dst = engines_dir / filename
        try:
            _download(url, dst)
            _sha256_verify_if_present(dst, str(variant.get("sha256") or ""))
            _log_installer_event(root, kind="download", payload={"asset": "engine", "engine_id": engine.get("id"), "url": url, "path": str(dst)})
        except Exception as exc:
            print(tr(f"[installer] エンジンのダウンロードに失敗しました: {exc}", f"[installer] engine download failed: {exc}"))
            _log_installer_event(root, kind="download_error", payload={"asset": "engine", "engine_id": engine.get("id"), "url": url, "error": str(exc)})
            return None

        if dst.name.endswith(".tar.gz"):
            # The upstream release archive has a single root and a pinned digest.
            from installer.update import extract_archive
            extract_archive(dst, extracted_root)
        elif dst.suffix.lower() in {".zip", ".7z"}:
            try:
                _extract_archive(dst, extracted_root)
            except Exception as exc:
                print(tr(f"[installer] 展開に失敗しました: {exc}", f"[installer] extract failed: {exc}"))
                return None
        else:
            # treat as direct binary
            extracted_root.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, extracted_root / dst.name)

    if build:
        # Build from source (linux): the source is in the download ("source_dir") or cloned with git
        source_in_archive = (build.get("source_dir") or "").strip()
        if source_in_archive:
            source = extracted_root / source_in_archive
            if not source.is_dir():
                print(tr(f"[installer] エラー: ダウンロードしたファイルにソースがありません: {source_in_archive}",
                         f"[installer] ERROR: the download has no source folder: {source_in_archive}"))
                return None
        else:
            git_url = (build.get("git") or "").strip()
            tag = (build.get("tag") or "").strip()
            if not git_url:
                return None
            src_dir = engines_dir / "_src"
            if src_dir.exists():
                shutil.rmtree(src_dir, ignore_errors=True)
            print(tr("[installer] エンジンのソースを取得しています ...", "[installer] Cloning engine source..."))
            rc = run_streamed(["git", "clone", "--depth", "1", "--branch", tag or "master", git_url, str(src_dir)])
            if rc != 0:
                print(tr("[installer] エラー: git clone に失敗しました", "[installer] ERROR: git clone failed"))
                return None
            source = src_dir / "source"
        # Follow upstream build guidance; choose CPU based on flags.
        target = build.get("target_cpu")
        if not target:
            flags = _cpu_flags()
            if "avx2" in flags:
                target = "AVX2"
            elif flags & {"sse4_2", "sse42"}:
                target = "SSE42"
            else:
                print(tr("[installer] CPUの対応命令を確認できません。手動で対応エンジンを設定してください。",
                         "[installer] CPU instruction support is unknown; configure a compatible engine manually."))
                return None
        edition = (build.get("edition") or "").strip() or "YANEURAOU_ENGINE_NNUE"
        make_cmd = ["make", "-C", str(source), "clean", "tournament", f"TARGET_CPU={target}", f"YANEURAOU_EDITION={edition}"]
        if build.get("output"):
            make_cmd += [f"-j{min(os.cpu_count() or 1, 4)}", f"TARGET={build['output']}"]
        for key, variable in (("engine_name", "ENGINE_NAME"), ("extra_cppflags", "EXTRA_CPPFLAGS")):
            if value := build.get(key):
                make_cmd.append(f"{variable}={value}")
        if _os_key() == "linux" and shutil.which("g++") and build.get("target_cpu"):
            make_cmd.append("COMPILER=g++")
        elif not shutil.which("clang++") and shutil.which("g++"):
            make_cmd.append("COMPILER=g++")  # the Makefile's default is clang++
        make_cmd.append("PYTHON=" + (shlex.quote(sys.executable) + " --engine-python" if is_frozen() else shlex.quote(sys.executable)))  # newer sources generate arch headers with "python", absent on Ubuntu
        print(tr("[installer] エンジンをビルドしています（時間がかかります）...", "[installer] Building engine (this may take a while)..."))
        rc = run_streamed(make_cmd)
        if rc != 0:
            print(tr("[installer] エラー: make に失敗しました", "[installer] ERROR: make failed"))
            return None
        extracted_root.mkdir(parents=True, exist_ok=True)
        # Try to locate built binary
        if output := build.get("output"):
            built = (source / output).resolve()
            if not built.is_file():
                raise RuntimeError(f"Build output not found: {built}")
            # Keep the executable next to the author's engine_name.txt.
        else:
            built = next((p for p in source.rglob("YaneuraOu*") if p.is_file() and os.access(p, os.X_OK)), None)
            if built:
                shutil.copy2(built, extracted_root / built.name)
                if source_in_archive:
                    built.unlink()  # one engine binary under _engine_extract, next to which the eval is found

    if eval_meta.get("in_archive"):
        nn = next((p for p in extracted_root.rglob("nn.bin") if p.is_file()), None)
        if nn:
            eval_dir = engines_dir / "eval"
            eval_dir.mkdir()
            for path in nn.parent.iterdir():
                if path.is_file():
                    shutil.move(str(path), str(eval_dir / path.name))
        else:
            print(tr("[installer] 評価関数（nn.bin）がありません。", "[installer] Evaluation file (nn.bin) is missing."))
            return None
    elif eval_meta and not _download_eval_if_needed(root, engine, engines_dir):
        return None

    best = _installed_engine(engines_dir, engine, variant)
    if best is None:
        print(tr("[installer] 対応するエンジンまたは評価ファイルが見つかりません。",
                 "[installer] No compatible engine or its evaluation files are missing."))
        return None
    if eval_meta.get("required_files") or (_os_key() == "darwin" and eval_meta):
        _verify_engine(best, engines_dir / "eval")
    # The extracted files are sufficient. Avoid keeping another 150 MB archive.
    if url:
        dst.unlink(missing_ok=True)
    return best


def _installed_engine(folder: Path, engine: dict, variant: dict) -> Path | None:
    eval_meta = engine.get("eval") or {}
    required = eval_meta.get("required_files", ["nn.bin"] if eval_meta else [])
    for name in required:
        path = folder / "eval" / name
        if not path.is_file() or path.stat().st_size == 0:
            return None
    return _choose_best_engine_exe(folder / "_engine_extract" if (folder / "_engine_extract").is_dir()
                                   else folder, type_hint=variant.get("engine_type_hint", ""))


def _verify_engine(exe: Path, evaluation: Path) -> None:
    commands = "usi\nsetoption name Threads value 1\nsetoption name USI_Hash value 16\n"
    commands += f"setoption name EvalDir value {evaluation}\nisready\nquit\n"
    with external_libraries():
        result = subprocess.run([str(exe)], input=commands, text=True, encoding="utf-8", errors="replace",
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=exe.parent,
                                timeout=90, env=external_env())
    if result.returncode or not {"usiok", "readyok"} <= set(result.stdout.splitlines()):
        raise RuntimeError("USI engine did not start with the downloaded evaluation data:\n" + result.stdout[-2000:])


def ensure_engine_config(root: Path) -> dict[str, str]:
    """Return env vars to pass to uvicorn process.

    - If env already has engine configured, do nothing.
    - Else, try persisted config (server/data/engine_config.json).
    - Else, interactive setup (manifest download or manual path).
    """
    if (os.environ.get("SHOGI_ANALYZER_ENGINE_CMD") or "").strip() or (os.environ.get("SHOGI_ANALYZER_ENGINE_PATH") or "").strip():
        return {}

    cfg = _load_engine_config(root)
    cmd = (cfg.get("engine_cmd") or "").strip()
    path = (cfg.get("engine_path") or "").strip()
    if cmd:
        return {"SHOGI_ANALYZER_ENGINE_CMD": cmd}
    eval_dir = (cfg.get("engine_eval_dir") or "").strip()
    if path and Path(path).exists():
        env = {"SHOGI_ANALYZER_ENGINE_PATH": path}
        if eval_dir and Path(eval_dir).exists():
            env["SHOGI_ANALYZER_ENGINE_EVAL_DIR"] = eval_dir
        else:
            guessed = guess_eval_dir_from_exe(Path(path))
            if guessed and guessed.exists():
                env["SHOGI_ANALYZER_ENGINE_EVAL_DIR"] = str(guessed)
                # Repair persisted config so subsequent runs work without guessing.
                try:
                    cfg["engine_eval_dir"] = str(guessed)
                    _save_engine_config(root, cfg)
                except Exception:
                    pass
        return env

    if not sys.stdin.isatty():
        # 要件上、初回でエンジン/評価関数の同意とDLが必要。
        # 対話入力ができない場合は黙って解析無効にせず止める。
        raise RuntimeError(tr(
            "USIエンジン未設定です。対話入力ができない環境で起動されました。\n"
            "ターミナル/コンソールから run.bat / run.sh を実行して、エンジンDLの同意を行ってください。",
            "No USI engine is configured and this console cannot take input.\n"
            "Run run.bat / run.sh from a terminal and agree to the engine download.",
        ))

    print(tr("\n[installer] 解析エンジン（USI）が設定されていません。", "\n[installer] USI engine is not configured."))
    selected = select_engine(root)
    if not selected:
        return {}
    cfg = {"engine_path": str(selected["SHOGI_ANALYZER_ENGINE_PATH"])}
    if eval_dir := selected.get("SHOGI_ANALYZER_ENGINE_EVAL_DIR"):
        cfg["engine_eval_dir"] = eval_dir
    _save_engine_config(root, cfg)
    return selected


def select_engine(root: Path, *, changing: bool = False) -> dict[str, str]:
    """Prompt for an engine without changing the active configuration."""
    engines = [e for e in load_manifest(root).get("engines", []) if _has_os_variant(e)]
    hint = tr("。そのまま Enter でキャンセル", "; Enter alone cancels") if changing else tr("。そのまま Enter で 1", "; Enter alone picks 1")
    # back to this menu whenever a download is declined / fails or a typed path is not found
    while True:
        if engines:
            print(tr(f"[installer] 解析エンジンを選んでください（番号を入力して Enter{hint}）:",
                     f"[installer] Choose an analysis engine (type a number and press Enter{hint}):"))
            for i, e in enumerate(engines, 1):
                print(f"  {i}) {e.get('name') or e.get('id')}")
        print(tr("  m) パスを入力して手持ちのエンジンを使う", "  m) manual path"))
        print(tr("  s) キャンセル（現在の設定を使う）", "  s) Cancel (keep the current settings)")
              if changing else tr("  s) スキップ（解析なしで起動）", "  s) skip"))
        try:
            choice = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            choice = "s"
        if not choice:
            # クイックインストールの既定: 候補1を選ぶ（実際のDLは次の同意で確定）
            choice = "s" if changing else "1" if engines else "m"
        if choice == "s":
            if not changing:
                print(tr("[installer] エンジンは未設定のままです。解析は使えません", "[installer] Engine remains unconfigured. analysis disabled"))
            return {}

        if choice == "m":
            try:
                manual = input(tr(
                    "USIエンジン実行ファイルのパスを入力してください（例: C:\\path\\engine.exe）\n> ",
                    "Path to the USI engine executable (e.g. C:\\path\\engine.exe)\n> ",
                )).strip().strip('"')
            except (EOFError, KeyboardInterrupt):
                manual = ""
            if not (manual and Path(manual).expanduser().is_file()):
                if manual:
                    print(tr(f"[installer] ファイルが見つかりません: {manual}", f"[installer] File not found: {manual}"))
                print(tr("[installer] もう一度選んでください。\n", "[installer] Please choose again.\n"))
                continue
            exe = Path(manual).expanduser().resolve()
            if changing:
                try:
                    directory = input(tr(
                        "評価関数フォルダーのパス（Enterで自動検出）\n> ",
                        "Evaluation folder (Enter to detect automatically)\n> ",
                    )).strip().strip('"')
                except (EOFError, KeyboardInterrupt):
                    return {}
                if directory:
                    evaluation = Path(directory).expanduser().resolve()
                    if not evaluation.is_dir():
                        print(tr("評価関数フォルダーが見つかりません。", "Evaluation folder not found."))
                        continue
                    return {"SHOGI_ANALYZER_ENGINE_PATH": str(exe), "SHOGI_ANALYZER_ENGINE_EVAL_DIR": str(evaluation)}
        else:
            idx = int(choice) if choice.isdigit() else 0
            if not 1 <= idx <= len(engines):
                print(tr(f"[installer] 「{choice}」は選べません。もう一度選んでください。\n", f'[installer] "{choice}" is not a choice. Please choose again.\n'))
                continue
            try:
                exe = _download_engine_variant(root, engines[idx - 1])
            except Exception as exc:
                print(tr(f"[installer] エンジンの準備に失敗しました: {exc}", f"[installer] engine setup failed: {exc}"))
                exe = None
            if not (exe and exe.exists()):
                print(tr("[installer] エンジンは用意されませんでした。もう一度選んでください。\n",
                         "[installer] No engine was set up. Please choose again.\n"))
                continue

        # Prefer eval dir under the engine folder if present.
        eval_dir = guess_eval_dir_from_exe(exe)
        env = {"SHOGI_ANALYZER_ENGINE_PATH": str(exe)}
        if eval_dir and eval_dir.exists():
            env["SHOGI_ANALYZER_ENGINE_EVAL_DIR"] = str(eval_dir)
        return env


def run_quick_tunnel(cloudflared: Path, port: int) -> tuple[subprocess.Popen | None, str | None]:
    """Start Cloudflare Quick Tunnel and try to extract the issued URL."""

    def _start(args: list[str]) -> subprocess.Popen:
        # Avoid ~/.cloudflared/config.yml interference by isolating HOME.
        tmp_home = Path(tempfile.mkdtemp(prefix="shogi_cf_"))
        env = external_env()
        env["HOME"] = str(tmp_home)
        env["USERPROFILE"] = str(tmp_home)
        # quiet colors
        env["NO_COLOR"] = "1"
        with external_libraries():
            return subprocess.Popen(
                [str(cloudflared), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(tmp_home),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

    # Prefer 127.0.0.1 for Windows resolver edge cases.
    base_args = ["tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
    log_dir = _server_data_dir(repo_root())
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "cloudflared_quick_tunnel.log"

    attempts = [base_args, ["tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{port}"]]
    for args in attempts:
        proc = _start(args)
        keep = False
        try:
            url = _read_tunnel_url(proc, timeout_s=60.0, tee_path=log_path)
            if url:
                keep = True
                return proc, url
        finally:
            # Also covers Ctrl+C before run_quick_tunnel returns to its caller.
            if not keep and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    return None, None


def _read_tunnel_url(proc: subprocess.Popen, timeout_s: float, tee_path: Path | None = None) -> str | None:
    started = time.time()
    if not proc.stdout:
        return None

    # NOTE (Windows): proc.stdout.readline() can block forever if cloudflared is quiet,
    # prints without line breaks, or if output is on stderr in some builds/environments.
    # We therefore read in a daemon thread and poll with a timeout.
    import queue
    import threading

    q: "queue.Queue[str | Exception]" = queue.Queue()
    buf = ""

    tee_fh = None
    if tee_path is not None:
        try:
            tee_fh = open(tee_path, "w", encoding="utf-8", errors="ignore")
        except Exception:
            tee_fh = None

    def _reader() -> None:
        try:
            # iter(readline, '') blocks inside the thread, not the main thread.
            for line in iter(proc.stdout.readline, ""):
                q.put(line)
        except Exception as e:
            q.put(e)

    threading.Thread(target=_reader, daemon=True).start()

    pat = re.compile(r"https?://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
    while time.time() - started < timeout_s:
        # If the process already exited, stop early.
        if proc.poll() is not None and q.empty():
            break
        try:
            item = q.get(timeout=0.1)
        except queue.Empty:
            continue

        if isinstance(item, Exception):
            break

        line = item
        if tee_fh:
            try:
                tee_fh.write(line)
                tee_fh.flush()
            except Exception:
                pass

        s = line.strip()
        if not s:
            continue
        buf += "\n" + s

        m = pat.search(s)
        if m:
            if tee_fh:
                try:
                    tee_fh.close()
                except Exception:
                    pass
            return m.group(0)

        # Sometimes it prints without a clean line split; search the growing buffer as well.
        m2 = pat.search(buf)
        if m2:
            if tee_fh:
                try:
                    tee_fh.close()
                except Exception:
                    pass
            return m2.group(0)

    if tee_fh:
        try:
            tee_fh.close()
        except Exception:
            pass
    return None
