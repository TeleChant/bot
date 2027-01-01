"""Start, inspect, restart and stop the configured ComfyUI process."""

import json
import logging
import os
import platform
import signal
import socket
import subprocess
import threading
import time
from configparser import Error as ConfigParserError
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path

import psutil

from app.comfy import state
from app.comfy.api import ComfyError, request_json, tagger_loaded
from app.comfy.comfy_launch import (
    DEFAULT_PORT,
    LaunchError,
    child_environment,
    forget_background,
    launch_environment,
    launch_fingerprint,
    listen_addresses,
    load_profile,
    local_work_count,
    python_output_environment,
    queue_busy,
    same_workspace,
    select_launch,
    write_json,
)
from app.comfy.desktop import DesktopError
from app.comfy.folders import use_comfy_folders, verify_desktop
from app.setup import gpus
from app.setup.portable_git import comfy_cli_environment
from app.status import status

_cli_lock = threading.Lock()
_cli_processes = set()
_cli_stopping = False


class SavedJobExpired(Exception):
    pass


def abort_comfy_cli():
    """End CLI calls started by this Bot and prevent new ones during forced exit."""
    global _cli_stopping
    with _cli_lock:
        _cli_stopping = True
        processes = tuple(_cli_processes)
    for process in processes:
        try:
            if os.name == "nt":
                process.kill()
            else:
                # The launch command may have started ComfyUI before reporting its PID.
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as error:
            logging.warning("Could not stop comfy CLI (%s)", type(error).__name__)
    return os.name == "nt" and any(
        "--background" in process.args for process in processes
    )


def comfy(*args, timeout=120, progress=None, environment=None, gpu_environment=None):
    """執行 comfy CLI，回傳最後一行的結果；progress 會即時收到每一行 JSON 事件。"""
    desktop = state.desktop_mode()
    if desktop:
        if args[:1] != ("run",):
            raise ComfyError("comfy_desktop_start")
        check_comfy_workspace()
    if not state.COMFY_CLI:
        raise ComfyError("cli_failed")
    last = ""
    env = (
        launch_environment(os.environ, environment)
        if environment is not None
        else child_environment(os.environ)
    )
    env["PATH"] = os.pathsep.join(
        (str(Path(state.COMFY_CLI).parent), env.get("PATH", os.defpath))
    )
    cwd = state.DIRECTORY if desktop else state.COMFY_DIR
    if not desktop:
        env = comfy_cli_environment(child_environment(env, workspace=cwd), state.DATA)
        if gpu_environment and not gpus.device_variables(env, platform.system()):
            env.update(gpu_environment)
    group = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with _cli_lock:
        if _cli_stopping:
            raise ComfyError("cli_failed")
        if (check_age := getattr(progress, "check_age", None)) is not None:
            check_age()
        process = subprocess.Popen(
            [state.COMFY_CLI, "--skip-prompt", "--here", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
            **group,
        )
        _cli_processes.add(process)
    timer = threading.Timer(timeout, process.kill)
    timer.daemon = True
    try:
        with process:
            timer.start()
            try:
                if progress:
                    progress.process = process
                    progress.check()
                for line in process.stdout:
                    last = line
                    if progress:
                        progress.on_event(json.loads(line))
                process.wait()
                expired = timer.finished.is_set()
            except BaseException:
                with suppress(OSError):
                    process.kill()
                raise
    finally:
        timer.cancel()
        with _cli_lock:
            _cli_processes.discard(process)
    if expired:
        logging.error("comfy CLI timed out: %s", args[:2])
        raise ComfyError("cli_timeout")
    if not last:
        logging.error("comfy CLI returned no output (exit code %s)", process.returncode)
        raise ComfyError("cli_failed")
    return json.loads(last)


def comfy_queue():
    """回傳是否有工作在跑或排隊；ComfyUI 沒開時回傳 None。"""
    instance = None
    try:
        if state.desktop_mode():
            instance = verify_desktop()
        queue = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/queue", timeout=5
        )
        busy = queue_busy(queue)
        if instance is not None:
            instance.verify()
    except (
        ComfyError,
        DesktopError,
        HTTPException,
        OSError,
        KeyError,
        TypeError,
        ValueError,
    ):
        state.COMFY_RUNNING = False
        return None
    if not state.COMFY_RUNNING:
        state.COMFY_RUNNING = True
        if instance is None:
            use_comfy_folders()
        else:
            use_comfy_folders(instance)
    return busy


def ensure_comfy():
    if state.desktop_mode():
        try:
            instance = verify_desktop()
        except ComfyError:
            state.COMFY_RUNNING = False
            raise
        use_comfy_folders(instance)
        state.COMFY_RUNNING = True
        return
    if comfy_queue() is not None:
        check_ready_comfy()
        use_comfy_folders()
        return
    if (running := active_process_record()) is not None:
        if str(running.get("port", DEFAULT_PORT)) != state.COMFY_PORT:
            raise ComfyError("comfy_already_started")
        wait_for_comfy()
        use_comfy_folders()
        return
    try:
        plan = select_launch(
            state.COMFY_DIR,
            load_profile(state.COMFY_PROFILE),
            state.COMFY_ARGS,
            state.COMFY_PORT,
            data=state.DATA,
        )
    except LaunchError as error:
        raise ComfyError(str(error)) from None
    state.GPU_NOTICE = getattr(plan, "gpu_notice", None)
    with status.doing("start"):
        logging.info("Starting ComfyUI")
        settings, pid = comfy_settings(), None
        if plan.environment is not None:
            envelope = comfy(
                "--json",
                "launch",
                "--background",
                "--",
                *plan.args,
                timeout=300,
                environment=plan.environment,
                **(
                    {"gpu_environment": plan.gpu_environment}
                    if plan.gpu_environment
                    else {}
                ),
            )
            if not envelope["ok"]:
                error = envelope["error"].get("code")
                if error not in ("server_already_running", "port_in_use"):
                    logging.error("ComfyUI failed to start (%s)", error)
                    raise ComfyError("boot_failed")
            else:
                pid = (envelope.get("data") or {}).get("pid")
            process = None
        else:
            cwd, command = plan.direct_command()
            try:
                with (state.DATA / "comfyui-launch.log").open("ab") as log:
                    process = subprocess.Popen(
                        command,
                        cwd=cwd,
                        env=python_output_environment(
                            launch_environment(os.environ, workspace=state.COMFY_DIR)
                            | plan.gpu_environment
                        ),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        creationflags=subprocess.DETACHED_PROCESS
                        | subprocess.CREATE_NEW_PROCESS_GROUP,
                    )
            except OSError:
                raise ComfyError("boot_failed") from None
            state.COMFY_DIRECT_PROCESS = process
            pid = process.pid
        if pid is not None:
            remember_process(pid, settings)
        wait_for_comfy(process)


def wait_for_comfy(process=None):
    deadline = time.monotonic() + (300 if process is not None else 20)
    while True:
        if comfy_queue() is not None:
            check_ready_comfy()
            return
        if process is not None and process.poll() is not None:
            raise ComfyError("boot_failed")
        if time.monotonic() >= deadline:
            if process is not None:
                stop_direct_comfy()
            raise ComfyError("launch_timeout")
        time.sleep(1)


def check_ready_comfy():
    check_comfy_workspace()
    if state.COMFY_PROCESS is not None:
        path, saved, unwritten = state.COMFY_PROCESS
        if (
            unwritten
            and path == state.COMFY_STARTED
            and saved["port"] == state.COMFY_PORT
        ):
            own_comfy()


def check_comfy_workspace():
    if state.desktop_mode():
        instance = verify_desktop()
        if instance.folders != (state.INPUT, state.OUTPUT):
            raise ComfyError("comfy_desktop_start")
        return
    script = state.COMFY_LISTENER.main(state.COMFY_PORT)
    if same_workspace(state.COMFY_DIR, script) is False:
        logging.warning(
            "ComfyUI on port %s uses %s. Expected %s.",
            state.COMFY_PORT,
            script,
            state.COMFY_DIR / "main.py",
        )
        raise ComfyError("comfy_other_workspace")


def stop_direct_comfy(process=None):
    if state.desktop_mode():
        return False
    process = state.COMFY_DIRECT_PROCESS if process is None else process
    if process is None or process.poll() is not None:
        return False
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        logging.error("ComfyUI did not stop in time")
        raise ComfyError("stop_failed") from None
    return True


def stop_comfy(busy=False, *, require_idle=False):
    """Stop the ComfyUI started by the Bot when the user presses shutdown."""
    if state.desktop_mode():
        verify_desktop()
        raise ComfyError("host_comfy_desktop_writes")
    if (saved := own_comfy()) is None:
        raise ComfyError("stop_external")
    if not busy:
        busy = local_work_count(state.COMFY_PORT) if require_idle else comfy_queue()
    if busy:
        raise ComfyError("stop_busy")
    if busy is None:
        if require_idle:
            raise ComfyError("stop_failed")
        return
    if not stop_owned_comfy(saved):
        raise ComfyError("stop_external")
    logging.info("Stopped ComfyUI")


def stop_owned_comfy(saved, *, timeout=10, log_failure=logging.error):
    """Stop the listening process and its launchers, then wait for their exit."""
    if state.desktop_mode():
        return False
    pid = saved["pid"]
    targets = answering_processes(pid)
    try:
        if not targets or targets[-1].create_time() != saved["started"]:
            return False
    except psutil.Error:
        return False
    try:
        signalled = False
        # psutil rechecks each process's identity when sending the signal.
        for target in targets:
            try:
                target.terminate()
                signalled = True
            except psutil.NoSuchProcess:
                pass
        if not signalled:
            return False
        _, alive = psutil.wait_procs(targets, timeout=timeout)
        if alive or (
            process_started(pid) == saved["started"] and answering_processes(pid)
        ):
            log_failure("ComfyUI did not stop in time")
            raise ComfyError("stop_failed")
    except (psutil.Error, OSError) as error:
        log_failure("ComfyUI failed to stop (%s)", type(error).__name__)
        raise ComfyError("stop_failed") from None
    try:
        forget_background(pid)
    except (OSError, ValueError, ConfigParserError) as error:
        logging.warning(
            "Could not clear the comfy-cli background record (%s)", type(error).__name__
        )
    if str(saved.get("port", DEFAULT_PORT)) == state.COMFY_PORT:
        state.COMFY_RUNNING = False
    return True


def process_started(pid):
    """Return when a process started, because the system can use its ID again."""
    try:
        return psutil.Process(pid).create_time()
    except (TypeError, ValueError):
        return None
    except psutil.Error:
        return None


def comfy_settings():
    return launch_fingerprint(
        state.COMFY_DIR, state.COMFY_PROFILE, state.COMFY_ARGS, state.COMFY_PORT
    )


def active_process_record():
    """Load a launch record that still refers to a live process."""
    if state.desktop_mode():
        return None
    try:
        if (
            state.COMFY_PROCESS is not None
            and state.COMFY_PROCESS[0] == state.COMFY_STARTED
        ):
            saved = state.COMFY_PROCESS[1]
        else:
            saved = json.loads(state.COMFY_STARTED.read_text(encoding="utf-8"))
        pid, started = saved["pid"], saved["started"]
        if type(pid) is not int or pid <= 0 or started is None:
            return None
        current = process_started(pid)
        if current == started or (current is None and psutil.pid_exists(pid)):
            return saved
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def remember_process(pid, settings):
    """Record the process before waiting for the ComfyUI API."""
    if (started := process_started(pid)) is None:
        return
    saved = {
        "pid": pid,
        "started": started,
        "settings": settings,
        "port": state.COMFY_PORT,
    }
    previous = active_process_record()
    if previous is not None and any(
        previous.get(key) != saved[key] for key in ("pid", "started", "port")
    ):
        return
    state.COMFY_PROCESS = state.COMFY_STARTED, saved, True
    save_process_record(saved)


def save_process_record(saved):
    unwritten = state.COMFY_STARTED, saved, True
    if state.COMFY_PROCESS != unwritten:
        return
    try:
        write_json(state.COMFY_STARTED, saved)
    except OSError as error:
        logging.warning("Could not save the ComfyUI process (%s)", type(error).__name__)
    else:
        if state.COMFY_PROCESS == unwritten:
            state.COMFY_PROCESS = state.COMFY_STARTED, saved, False


def answering_processes(pid, address=state.COMFY_HOST):
    """Find the listener accepting this connection and its launchers up to pid."""
    port = int(state.COMFY_PORT)
    try:
        with socket.create_connection((address, port), timeout=5) as link:
            client = link.getsockname()[:2]
            parent = psutil.Process(pid)
            for _ in range(20):
                for process in (parent, *parent.children(recursive=True)):
                    try:
                        connections = process.net_connections(kind="tcp")
                    except psutil.Error:
                        continue
                    if not any(
                        end.status == psutil.CONN_LISTEN and end.laddr.port == port
                        for end in connections
                    ):
                        continue
                    if any(
                        end.raddr
                        and end.raddr.port == client[1]
                        and end.raddr.ip.endswith(client[0])
                        and end.laddr.port == port
                        for end in connections
                    ):
                        chain = []
                        for target in (process, *process.parents()):
                            chain.append(target)
                            if target == parent:
                                return chain
                        return []
                time.sleep(0.1)
    except (OSError, psutil.Error):
        pass
    return []


def answers_from(pid, address=state.COMFY_HOST):
    """Return whether this process or one of its children answers at the address."""
    return bool(answering_processes(pid, address))


def own_comfy(*, remember=True):
    """Return the record of the ComfyUI in use if the Bot itself started it."""
    saved = active_process_record()
    if (
        saved is not None
        and str(saved.get("port", state.COMFY_PORT)) == state.COMFY_PORT
    ):
        pid, started = saved["pid"], saved["started"]
        if answers_from(pid) and process_started(pid) == started:
            if remember:
                save_process_record(saved)
            return saved
    return None


def can_listen_again(pid):
    """Return whether nothing keeps a new ComfyUI from the addresses of this one."""
    port, named = int(state.COMFY_PORT), listen_addresses(state.COMFY_ARGS)
    for name in ("localhost", *named):
        try:
            found = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
        except OSError:
            return False
        for *_, place in found:
            try:
                socket.create_connection(place[:2], timeout=5).close()
            except OSError:
                if name in named:  # This computer may no longer have it.
                    return False
            else:
                if not answers_from(pid, place[0]):  # Another program has it.
                    return False
    return True


def restart_blocker(saved=None):
    """Return why the Bot leaves the running ComfyUI alone, or None."""
    if state.desktop_mode():
        return "external"
    if saved is None and (saved := own_comfy()) is None:
        return "external"
    # Settings that worked for the last start also work for the next one.
    settings = saved.get("settings")
    if settings is None or settings != comfy_settings():
        return "changed"
    return None if can_listen_again(saved["pid"]) else "address"


def engine_state():
    """Return idle, busy, off or unknown. A slow answer does not mean off."""
    if state.desktop_mode():
        busy = comfy_queue()
        return "unknown" if busy is None else "busy" if busy else "idle"
    try:
        queue = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/queue", timeout=5
        )
        return "busy" if queue_busy(queue) else "idle"
    except OSError as error:
        reason = getattr(error, "reason", error)
        return "off" if isinstance(reason, ConnectionRefusedError) else "unknown"
    except (HTTPException, KeyError, TypeError, ValueError):
        return "unknown"


def restart_comfy(allowed, commit):
    """Restart the Bot's own idle ComfyUI, so that it loads the image tagger.

    Runs between the jobs of the Bot. Returns busy or unknown (try again later),
    what restart_blocker says, denied, or ready. Everyone can give up until
    commit, which returns whether somebody with the rights still waits.
    """
    if state.desktop_mode():
        verify_desktop()
        return "external"
    if (engine_status := engine_state()) != "idle":
        return "ready" if engine_status == "off" else engine_status
    if loaded := tagger_loaded():
        return "ready"
    if loaded is None:
        return "unknown"
    if blocker := restart_blocker():
        return blocker
    try:  # The installation may have broken a package.
        select_launch(
            state.COMFY_DIR,
            load_profile(state.COMFY_PROFILE),
            state.COMFY_ARGS,
            state.COMFY_PORT,
            data=state.DATA,
        )
    except LaunchError as error:
        raise ComfyError(str(error)) from None
    if not (right := allowed()):
        return "unknown" if right is None else "denied"
    if (saved := own_comfy()) is None:
        return "external"
    if blocker := restart_blocker(saved):
        return blocker
    # Nothing slow may come between this and the stop.
    if (engine_status := engine_state()) != "idle":
        return "ready" if engine_status == "off" else engine_status
    if not commit():
        return "unknown"
    with status.doing("start"):
        logging.info("Restarting ComfyUI")
        if not stop_owned_comfy(saved):
            return "external"
        deadline = time.monotonic() + 30
        while engine_state() != "off":  # Another one cannot use its port before that.
            if time.monotonic() >= deadline:
                logging.error("ComfyUI still answers after it was stopped")
                raise ComfyError("stop_failed")
            time.sleep(0.5)
        ensure_comfy()
        for _ in range(5):
            if (loaded := tagger_loaded()) is not None:
                break
            time.sleep(1)
        if not loaded:
            raise ComfyError("setup_restart_unloaded")
        logging.info("Restarted ComfyUI")
        return "ready"


def start_comfy(progress):
    """Start ComfyUI if needed. Only then are its folders certain."""
    progress.check()
    if state.desktop_mode():
        ensure_comfy()
    elif comfy_queue() is None:
        with status.doing("start"):
            progress.show(progress.tr("booting"))
            ensure_comfy()
    else:
        ensure_comfy()
    progress.check()
