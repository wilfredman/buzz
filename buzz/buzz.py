import faulthandler
import logging
import multiprocessing
import os
import platform
import sys
from typing import TextIO

# Set up CUDA library paths before any torch imports
# This must happen before platformdirs or any other imports that might indirectly load torch
import buzz.cuda_setup  # noqa: F401

from platformdirs import user_log_dir, user_cache_dir, user_data_dir

# Will download all Huggingface data to the app cache directory.
# When BUZZ_MODEL_ROOT is set, derive HF_HOME from it so that HuggingFace
# adapter downloads (e.g. MMS language adapters) also go to the custom path.
_model_root = os.environ.get("BUZZ_MODEL_ROOT")
if _model_root:
    os.environ.setdefault("HF_HOME", os.path.dirname(_model_root))
else:
    os.environ.setdefault("HF_HOME", user_cache_dir("Buzz"))

from buzz.assets import APP_BASE_DIR

# Check for segfaults if not running in frozen mode
# Note: On Windows, faulthandler can print "Windows fatal exception" messages
# for non-fatal RPC errors (0x800706be) during multiprocessing operations.
# These are usually harmless but noisy, so we disable faulthandler on Windows.
if getattr(sys, "frozen", False) is False and platform.system() != "Windows":
    faulthandler.enable()

# Sets stdout/stderr to no-op TextIO when None (run as Windows GUI with --noconsole).
# stdout fix: torch.hub uses sys.stdout.write() for download progress and crashes if None.
# stderr fix: Resolves https://github.com/chidiwilliams/buzz/issues/221
if sys.stdout is None:
    sys.stdout = TextIO()
if sys.stderr is None:
    sys.stderr = TextIO()

# Adds the current directory to the PATH, so the ffmpeg binary get picked up:
# https://stackoverflow.com/a/44352931/9830227
os.environ["PATH"] += os.pathsep + APP_BASE_DIR

# Add the app directory to the DLL list: https://stackoverflow.com/a/64303856
if platform.system() == "Windows":
    os.add_dll_directory(APP_BASE_DIR)

    dll_backup_dir = os.path.join(APP_BASE_DIR, "dll_backup")
    if os.path.isdir(dll_backup_dir):
        os.add_dll_directory(dll_backup_dir)

    onnx_dll_dir = os.path.join(APP_BASE_DIR, "onnxruntime", "capi")
    if os.path.isdir(onnx_dll_dir):
        os.add_dll_directory(onnx_dll_dir)


def main():
    if platform.system() == "Linux":
        multiprocessing.set_start_method("spawn")

    # Fixes opening new window when app has been frozen on Windows:
    # https://stackoverflow.com/a/33979091
    multiprocessing.freeze_support()

    log_dir = user_log_dir(appname="Buzz")
    os.makedirs(log_dir, exist_ok=True)

    log_format = (
        "[%(asctime)s] %(module)s.%(funcName)s:%(lineno)d %(levelname)s -> %(message)s"
    )
    logging.basicConfig(
        filename=os.path.join(log_dir, "logs.txt"),
        level=logging.DEBUG,
        format=log_format,
    )

    # Silence noisy third-party library loggers
    logging.getLogger("matplotlib").setLevel(logging.WARNING)
    logging.getLogger("graphviz").setLevel(logging.WARNING)
    logging.getLogger("nemo_logger").setLevel(logging.ERROR)
    logging.getLogger("nemo_logging").setLevel(logging.ERROR)
    logging.getLogger("numba").setLevel(logging.WARNING)
    logging.getLogger("ssa").setLevel(logging.WARNING)
    logging.getLogger("byteflow").setLevel(logging.WARNING)
    logging.getLogger("torio._extension.utils").setLevel(logging.WARNING)
    logging.getLogger("export_config_manager").setLevel(logging.WARNING)
    logging.getLogger("training_telemetry_provider").setLevel(logging.ERROR)
    logging.getLogger("default_recorder").setLevel(logging.WARNING)
    logging.getLogger("config").setLevel(logging.WARNING)

    if getattr(sys, "frozen", False) is False:
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setLevel(logging.DEBUG)
        stdout_handler.setFormatter(logging.Formatter(log_format))
        logging.getLogger().addHandler(stdout_handler)

    logging.debug("app_dir: %s", APP_BASE_DIR)
    logging.debug("log_dir: %s", log_dir)
    logging.debug("cache_dir: %s", user_cache_dir("Buzz"))
    logging.debug("data_dir: %s", user_data_dir("Buzz"))

    if len(sys.argv) > 1 and sys.argv[1] == "credentials":
        from buzz.store.credential_backup import run_credential_backup

        sys.exit(run_credential_backup(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "services":
        from buzz.service_supervisor import run_services

        sys.exit(run_services(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "setup-services":
        from buzz.service_setup import run_service_setup

        sys.exit(run_service_setup(sys.argv[2:]))

    from buzz.cli import parse_command_line

    if len(sys.argv) > 1 and sys.argv[1] == "web":
        from buzz.webapp import run_web_app

        sys.exit(run_web_app(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "gmail-listen":
        from buzz.gmail_pubsub import run_gmail_listener

        sys.exit(run_gmail_listener(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "gmail-priority-backfill":
        from buzz.gmail_priority import run_priority_backfill

        sys.exit(run_priority_backfill(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "gmail-caller-id-backfill":
        from buzz.gmail_priority import run_caller_id_backfill

        sys.exit(run_caller_id_backfill(sys.argv[2:]))

    if "--headless" in sys.argv or (
        len(sys.argv) > 1 and sys.argv[1] == "gmail"
    ):
        from buzz.headless import HeadlessApplication

        app = HeadlessApplication(sys.argv)
        parse_command_line(app)
        sys.exit(app.run())

    from buzz.widgets.application import Application

    app = Application(sys.argv)
    parse_command_line(app)
    app.show_main_window()
    # Release the window and its Qt children while the event loop can process deferred deletes.
    app.aboutToQuit.connect(app.window.deleteLater)
    sys.exit(app.exec())
