"""Exercise the packaged engine changer with engines fetched from their distributors."""
import argparse
import json
import os
import queue
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer.installer_lib import _pick_engine_variant, load_manifest


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("--engine", default="nagisa_v4")
    args = parser.parse_args()
    exe = args.executable.resolve()
    root = Path(__file__).resolve().parents[1]
    engines = load_manifest(root)["engines"]
    selected = next(engine for engine in engines if engine["id"] == args.engine)
    required_files = selected["eval"].get("required_files", ["nn.bin"])
    choices = [engine for engine in engines if _pick_engine_variant(engine)]
    assert selected in choices, f"This runner cannot install {args.engine}"
    choice = choices.index(selected) + 1
    if os.name == "nt":
        command = ["cmd.exe", "/d", "/c", "ChangeEngines.bat", "--no-pause"]
    else:
        command = ["./ChangeEngines.command" if sys.platform == "darwin" else "./ChangeEngines.sh"]
    with tempfile.TemporaryDirectory(prefix=f"shogi-{args.engine}-") as temp, socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHOGI_ANALYZER_", "PYTHON"))}
        env.update(SHOGI_ANALYZER_HOME=temp, SHOGI_ANALYZER_LANG="en")
        path = Path(temp) / ".env"
        prefix = f"# keep this comment\nSHOGI_ANALYZER_PORT={port.getsockname()[1]}\nSHOGI_ANALYZER_PASSWORD=TRUE\n"
        # Keep the chosen ephemeral port reserved until immediately before running.
        path.write_text(prefix + "SHOGI_ANALYZER_ENGINE_CMD=old-engine\n", encoding="utf-8")
        port.close()
        old = path.read_bytes()
        db = Path(temp) / "server/data"
        db.mkdir(parents=True)
        (db / "auth.json").write_bytes(b"untouched")
        cancel = subprocess.run(command, input=f"{choice}\ns\ns\n", cwd=exe.parent, env=env,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=90)
        assert cancel.returncode == 0, cancel.stdout + cancel.stderr
        assert path.read_bytes() == old and not (Path(temp) / "engines").exists(), cancel.stdout
        consent = "y\n" if selected["eval"].get("in_archive") else "y\ny\n"
        install = subprocess.run(command, input=f"{choice}\n{consent}s\n", cwd=exe.parent, env=env,
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=720)
        print(install.stdout)
        assert install.returncode == 0, install.stderr
        settings = path.read_text(encoding="utf-8")
        assert settings.startswith(prefix) and (db / "auth.json").read_bytes() == b"untouched"
        values = dict(line.split("=", 1) for line in settings.splitlines() if "=" in line)
        assert values["SHOGI_ANALYZER_ENGINE_CMD"] == "", settings
        engine = Path(temp) / values["SHOGI_ANALYZER_ENGINE_PATH"]
        evaluation = Path(temp) / values["SHOGI_ANALYZER_ENGINE_EVAL_DIR"]
        assert all((evaluation / name).is_file() for name in required_files)
        script = (
            f"usi\nsetoption name Threads value 1\nsetoption name USI_Hash value 32\n"
            f"setoption name EvalDir value {evaluation}\nisready\nposition startpos\ngo depth 2\n"
        )
        # Keep stdin open through the search. On receipt of bestmove, quit via USI.
        peer = subprocess.Popen([str(engine)], cwd=engine.parent, env=env, text=True,
                                encoding="utf-8", errors="replace", stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = queue.Queue()

        def read():
            for line in peer.stdout:
                output.put(line.rstrip())
            output.put(None)
        threading.Thread(target=read, daemon=True).start()
        seen = []
        try:
            peer.stdin.write(script)
            peer.stdin.flush()
            while True:
                line = output.get(timeout=75)
                assert line is not None, "\n".join(seen)
                seen.append(line)
                if line.startswith("bestmove "):
                    assert line.split()[1] not in ("resign", "none"), "\n".join(seen)
                    break
            assert "usiok" in seen and "readyok" in seen, "\n".join(seen)
            if "progress.bin" in required_files:
                assert any("progress.bin" in line for line in seen), seen
            peer.stdin.write("quit\n")
            peer.stdin.flush()
            assert peer.wait(timeout=10) == 0
        finally:
            if peer.poll() is None:
                peer.kill()
                peer.wait()
        installed = path.read_bytes()
        reused = subprocess.run(command, input=f"{choice}\ns\n", cwd=exe.parent, env=env,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=90)
        assert reused.returncode == 0 and "Using the installed engine" in reused.stdout, reused.stdout + reused.stderr
        assert path.read_bytes() == installed
        print(json.dumps({"platform": sys.platform, "engine_id": args.engine, "archive": _pick_engine_variant(selected)["url"],
                          "engine": str(engine.name), "bestmove": seen[-1], "cache_reused": True}))


if __name__ == "__main__":
    main()
