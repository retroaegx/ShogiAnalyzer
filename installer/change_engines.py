"""Interactive engine selection for an existing ShogiAnalyzer installation."""
import os
import sys

from app_paths import installation_root
from installer.installer_lib import (
    _write_settings,
    ensure_env_file,
    env_file_path,
    portable_path,
    repo_root,
    select_engine,
    tr,
)
from installer.update import app_running
from installer.update_lock import InstallationBusy, installation_lock


_ENGINE_SETTINGS = (
    "SHOGI_ANALYZER_ENGINE_CMD",
    "SHOGI_ANALYZER_ENGINE_PATH",
    "SHOGI_ANALYZER_ENGINE_EVAL_DIR",
)


def change_engines() -> int:
    overrides = [key for key in _ENGINE_SETTINGS if os.environ.get(key, "").strip()]
    if overrides:
        print(tr(
            "OSの環境変数でエンジンが指定されています。解除してから実行してください。",
            "The OS environment overrides engine settings. Unset these variables before running:",
        ), ", ".join(overrides), file=sys.stderr)
        return 2

    try:
        with installation_lock(installation_root()):
            path = env_file_path()
            if app_running(path.parent):
                print(tr("ShogiAnalyzerを終了してから実行してください。",
                         "Exit ShogiAnalyzer before changing engines."), file=sys.stderr)
                return 2
            root = repo_root()
            selected = select_engine(root, changing=True)
            if not selected:
                return 0
            ensure_env_file(root)
            values = {key: portable_path(selected.get(key, ""), path.parent) for key in _ENGINE_SETTINGS}
            _write_settings(path, values)
            print(tr("[installer] エンジンの設定を保存しました。ShogiAnalyzerを起動してください。",
                     "[installer] Engine settings saved. Start ShogiAnalyzer to use them."))
            return 0
    except KeyboardInterrupt:
        return 130
    except (InstallationBusy, OSError, RuntimeError, ValueError) as exc:
        print(f"[installer] {exc}", file=sys.stderr)
        return 2
