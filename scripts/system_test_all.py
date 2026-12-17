#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional
import socket
from urllib.parse import urlparse, unquote
from urllib.request import Request, urlopen


MODERN_MODULE_EVENT_ALIASES = {
    # Forge 26's ServerTickEvent is a sealed interface over Pre/Post, not an Event
    # subtype; tapping the family exercises the sealed-family path.
    "forge-26.1": "TickEvent.ServerTickEvent",
    "forge-26.2": "TickEvent.ServerTickEvent",
    "forge-26.3": "TickEvent.ServerTickEvent",
    "forge-26.4": "TickEvent.ServerTickEvent",
    "neoforge-26.1": "ServerTickEvent.Post",
    "neoforge-26.2": "ServerTickEvent.Post",
    "neoforge-26.3": "ServerTickEvent.Post",
    "neoforge-26.4": "ServerTickEvent.Post",
}

MODULE_EVENT_ALIASES = {
    **MODERN_MODULE_EVENT_ALIASES,
    **{f"forge-{family}": "net.minecraftforge.event.TickEvent$ServerTickEvent"
       for family in ("1.18", "1.19", "1.20", "1.21")},
    "neoforge-1.21": "net.neoforged.neoforge.event.tick.ServerTickEvent$Post",
}

ROOT = Path(__file__).resolve().parents[1]
HEADLESS_CLIENT_DIR = ROOT / "scripts" / "headless-client"
CLIENT_USERNAME = "Probe"
# A non-English locale also checks that the connected notice is localized per player.
CLIENT_LOCALE = "zh_cn"
CLIENT_EXPECT = "Matrix 房间已连接"
CLIENT_CHAT = "hello from the headless client"
EXPECTED_PLAYER_BODIES = (
    f"[MC] * {CLIENT_USERNAME} joined the game",
    f"[MC] <{CLIENT_USERNAME}> {CLIENT_CHAT}",
    f"[MC] * {CLIENT_USERNAME} left the game",
)
CLIENT_UNSUPPORTED_EXIT = 3

MATRIX_PROBE_SYNC = 2
MATRIX_PROBE_SENDER = "@alice:example.com"
# Include a formatting code so the sanitizing path runs. Minecraft strips
# formatting codes from its own console log, so this probe cannot prove the
# bridge removed them; core unit tests cover that.
MATRIX_PROBE_BODY = "hello \u00a7cfrom mock"
MATRIX_PROBE_EXPECTED = f"[Matrix] <{MATRIX_PROBE_SENDER}> hello from mock"

EVENT_INDEX_SUMMARY = re.compile(
    r"Event index built in \d+ ms: scanned (\d+) jars, (\d+) classes, found (\d+) events"
)


class EventIndexProbe:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.summary: str | None = None

    def record(self, line: str) -> None:
        self.summary = line
        self.done.set()


def validate_event_index_summary(module: str, line: str | None) -> None:
    match = EVENT_INDEX_SUMMARY.search(line or "")
    if match is None:
        raise RuntimeError(f"{module}: malformed event index completion message: {line!r}")
    jars, classes, events = (int(value) for value in match.groups())
    if jars < 1 or classes < 1 or events < 1:
        raise RuntimeError(
            f"{module}: event index is empty: jars={jars}, classes={classes}, events={events}"
        )


@dataclass
class MatrixCounters:
    whoami_calls: int = 0
    resolve_calls: int = 0
    sync_calls: int = 0
    send_calls: int = 0
    last_send_body: str = ""
    send_bodies: list = field(default_factory=list)


class MockMatrix:
    def __init__(
        self, token: str, self_user_id: str, room_id: str, room_alias: str
    ) -> None:
        self._token = token
        self._self_user_id = self_user_id
        self._room_id = room_id
        self._room_alias = room_alias
        self._counters = MatrixCounters()
        self._sync_next_batch = 0

        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def counters(self) -> MatrixCounters:
        return self._counters

    def start(self) -> str:
        token = self._token
        self_user_id = self._self_user_id
        room_id = self._room_id
        room_alias = self._room_alias
        counters = self._counters
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def _auth_ok(self) -> bool:
                auth = self.headers.get("Authorization", "")
                return auth == f"Bearer {token}"

            def _send_json(self, status: int, obj: object) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except BrokenPipeError:
                    return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/_matrix/client/v3/account/whoami":
                    counters.whoami_calls += 1
                    if not self._auth_ok():
                        self.send_response(401)
                        self.end_headers()
                        return
                    self._send_json(200, {"user_id": self_user_id})
                    return

                if parsed.path.startswith("/_matrix/client/v3/directory/room/"):
                    counters.resolve_calls += 1
                    # Per spec, room alias directory lookup does not require auth.
                    raw_alias = parsed.path[len("/_matrix/client/v3/directory/room/") :]
                    alias = unquote(raw_alias)
                    if alias != room_alias:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self._send_json(
                        200, {"room_id": room_id, "servers": ["example.com"]}
                    )
                    return

                if parsed.path == "/_matrix/client/v3/sync":
                    counters.sync_calls += 1
                    if not self._auth_ok():
                        self.send_response(401)
                        self.end_headers()
                        return
                    # Prevent tight loops: simulate a tiny long-poll delay.
                    time.sleep(0.05)

                    outer._sync_next_batch += 1
                    next_batch = f"s{outer._sync_next_batch}"

                    events = []
                    # Sync #1 is the initial catch-up, which the bridge discards by
                    # design. Deliver the probe message on the first incremental sync
                    # so the Matrix -> Minecraft broadcast path actually executes.
                    if outer._sync_next_batch in (1, MATRIX_PROBE_SYNC):
                        events = [
                            {
                                "type": "m.room.message",
                                "event_id": f"$e{outer._sync_next_batch}",
                                "sender": MATRIX_PROBE_SENDER,
                                "content": {
                                    "msgtype": "m.text",
                                    "body": MATRIX_PROBE_BODY,
                                },
                            }
                        ]

                    resp = {
                        "next_batch": next_batch,
                        "rooms": {"join": {room_id: {"timeline": {"events": events}}}},
                    }
                    self._send_json(200, resp)
                    return

                if parsed.path == "/_matrix/client/v3/joined_rooms":
                    if not self._auth_ok():
                        self.send_response(401)
                        self.end_headers()
                        return
                    self._send_json(200, {"joined_rooms": [room_id]})
                    return

                self.send_response(404)
                self.end_headers()

            def do_PUT(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if "/send/m.room.message/" in parsed.path and parsed.path.startswith(
                    "/_matrix/client/v3/rooms/"
                ):
                    counters.send_calls += 1
                    if not self._auth_ok():
                        self.send_response(401)
                        self.end_headers()
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = self.rfile.read(length).decode("utf-8", errors="replace")
                    counters.last_send_body = body
                    counters.send_bodies.append(body)
                    self._send_json(200, {"event_id": "$mock"})
                    return

                if parsed.path.startswith("/_matrix/client/v3/join/"):
                    if not self._auth_ok():
                        self.send_response(401)
                        self.end_headers()
                        return
                    self._send_json(200, {"room_id": room_id})
                    return

                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="MockMatrix", daemon=True
        )
        self._thread.start()
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def write_systemtest_config(
    run_dir: Path, homeserver: str, room_id_or_alias: str
) -> None:
    config_dir = run_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg = config_dir / "minecraftmatrixbridge.toml"
    cfg.write_text(
        "\n".join(
            [
                "[matrix]",
                f'homeserver="{homeserver}"',
                f'roomId="{room_id_or_alias}"',
                'accessToken=""',
                "",
                "[bridge]",
                "enableMcToMatrix=true",
                "enableMatrixToMc=true",
                "announceConnected=true",
                # The headless client checks join/leave notices.
                "enableJoinLeaveToMatrix=true",
                "enableServerLifecycleToMatrix=false",
                'mcToMatrixPrefix="[MC] "',
                'matrixToMcPrefix="[Matrix] "',
                "syncTimeoutMs=1000",
                "timelineLimit=5",
                "maxQueueSize=100",
                "dedupSize=64",
                "",
            ]
        ),
        encoding="utf-8",
    )


def ensure_eula(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")


# Below the Linux ephemeral range (32768-60999): an outbound connection opened between probing
# a port and Minecraft binding it cannot be given the same port.
SERVER_PORT_RANGE = (20000, 32768)
# Ports already handed out: one run may pick several before any of them is listening.
_PICKED_PORTS: set[int] = set()


def pick_free_port() -> int:
    rng = random.SystemRandom()
    for _ in range(200):
        port = rng.randrange(*SERVER_PORT_RANGE)
        if port in _PICKED_PORTS:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            _PICKED_PORTS.add(port)
            return port
    raise RuntimeError(f"no free port in {SERVER_PORT_RANGE}")


def write_server_properties(run_dir: Path, server_port: int) -> None:
    # Keep minimal; avoid binding conflicts in CI by forcing a free port.
    (run_dir / "server.properties").write_text(
        "\n".join(
            [
                "online-mode=false",
                "server-ip=127.0.0.1",
                f"server-port={server_port}",
                "max-players=4",
                "",
            ]
        ),
        encoding="utf-8",
    )


def find_state_file(run_dir: Path) -> Optional[Path]:
    candidates = [
        run_dir / "world" / "data" / "minecraftmatrixbridge" / "state.json",
        run_dir / "data" / "minecraftmatrixbridge" / "state.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def wait_for_bridge_ready(
    module: str,
    run_dir: Path,
    mock: MockMatrix,
    proc: subprocess.Popen[str],
    out_queue: "queue.Queue[str]",
    timeout_s: int,
) -> Path:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            while True:
                line = out_queue.get_nowait()
                if not line.startswith("Downloading: "):
                    sys.stdout.write(f"[{module}] {line}")
        except queue.Empty:
            pass

        state = find_state_file(run_dir)
        counters = mock.counters
        if (
            counters.whoami_calls >= 1
            and counters.resolve_calls >= 1
            and counters.sync_calls >= 1
            and state is not None
        ):
            return state

        if proc.poll() is not None:
            break
        time.sleep(0.2)

    counters = mock.counters
    state = find_state_file(run_dir)
    raise RuntimeError(
        f"{module}: bridge did not become ready before timeout; "
        f"whoami={counters.whoami_calls} resolve={counters.resolve_calls} "
        f"sync={counters.sync_calls} state={state}"
    )


class LogProbe:
    """Records whether a server output line contains the expected text."""

    def __init__(self, needle: str) -> None:
        self.needle = needle
        self.done = threading.Event()

    def record(self, line: str) -> None:
        if self.needle in line:
            self.done.set()


def wait_for_log_probe(
    module: str,
    probe: LogProbe,
    proc: subprocess.Popen[str],
    out_queue: "queue.Queue[str]",
    timeout_s: int,
) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if probe.done.is_set():
            return
        try:
            line = out_queue.get(timeout=0.5)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        if not line.startswith("Downloading: "):
            sys.stdout.write(f"[{module}] {line}")
    raise RuntimeError(f"{module}: Matrix message was not broadcast to Minecraft: expected {probe.needle!r}")


def event_tap_alias_for_module(module: str) -> str:
    try:
        return MODULE_EVENT_ALIASES[module]
    except KeyError:
        raise ValueError(f"No event tap probe configured for module: {module}") from None


def server_environment(environ, token: str) -> dict:
    """Environment for the server process.

    GRADLE_USER_HOME is left to the caller (Gradle defaults to ~/.gradle). Forcing a
    repo-local home meant a cold cache, where ForgeGradle 7 must download a JDK 8 and
    fails offline. Set GRADLE_USER_HOME=.gradle-user-home explicitly for an isolated run.
    """
    env = dict(environ)
    env["MATRIX_ACCESS_TOKEN"] = token
    return env


def headless_client_command(server_port: int) -> list[str]:
    script = HEADLESS_CLIENT_DIR / "client.js"
    if not (HEADLESS_CLIENT_DIR / "node_modules" / "minecraft-protocol").is_dir():
        raise RuntimeError(
            f"headless client dependencies are missing; run: npm ci --prefix {HEADLESS_CLIENT_DIR}")
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is required for the headless client player checks")
    return [node, str(script), "--port", str(server_port), "--username", CLIENT_USERNAME,
            "--locale", CLIENT_LOCALE, "--expect", CLIENT_EXPECT, "--chat", CLIENT_CHAT,
            "--timeout-ms", "90000"]


def interpret_client_exit(module: str, returncode: int, lines: list[str]) -> bool:
    """True when the player checks ran; False only for a protocol the client cannot speak."""
    if returncode == 0:
        return True
    if returncode == CLIENT_UNSUPPORTED_EXIT:
        # Visible in the log and summary; not a pass for the player checks.
        print(f"[{module}] SKIP player checks: minecraft-protocol cannot speak this server's protocol "
              f"({lines[-1] if lines else 'no output'})", flush=True)
        return False
    raise RuntimeError(f"{module}: headless client failed (exit {returncode}): {lines[-1] if lines else 'no output'}")


def run_headless_client(module: str, server_port: int) -> bool:
    result = subprocess.run(headless_client_command(server_port), capture_output=True, text=True, timeout=150)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    for line in lines:
        print(f"[{module}] client: {line}", flush=True)
    for line in result.stderr.splitlines()[-20:]:
        print(f"[{module}] client stderr: {line}", flush=True)
    return interpret_client_exit(module, result.returncode, lines)


def missing_player_messages(bodies: list[str]) -> list[str]:
    # The bridge batches lines queued together into one message, one line each.
    texts = [line for body in bodies for line in message_body(body).split("\n")]
    return [expected for expected in EXPECTED_PLAYER_BODIES if expected not in texts]


def wait_for_player_messages(module: str, mock: "MockMatrix", proc: subprocess.Popen[str],
                             out_queue: "queue.Queue[str]", timeout_s: int) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            while True:
                line = out_queue.get_nowait()
                if not line.startswith("Downloading: "):
                    sys.stdout.write(f"[{module}] {line}")
        except queue.Empty:
            pass
        if not missing_player_messages(mock.counters.send_bodies):
            return
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    raise RuntimeError(f"{module}: Matrix never received {missing_player_messages(mock.counters.send_bodies)}")


def message_body(raw: str) -> str:
    try:
        return str(json.loads(raw).get("body", ""))
    except (ValueError, AttributeError):
        return raw


def tap_message_body(raw: str) -> str:
    return message_body(raw)[:300]


def wait_for_send_count(
    module: str,
    mock: MockMatrix,
    proc: subprocess.Popen[str],
    out_queue: "queue.Queue[str]",
    expected_count: int,
    timeout_s: int,
) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            while True:
                line = out_queue.get_nowait()
                if not line.startswith("Downloading: "):
                    sys.stdout.write(f"[{module}] {line}")
        except queue.Empty:
            pass

        if mock.counters.send_calls >= expected_count:
            return

        if proc.poll() is not None:
            break
        time.sleep(0.2)

    raise RuntimeError(
        f"{module}: expected at least {expected_count} Matrix send(s), got {mock.counters.send_calls}"
    )


def wait_for_event_index_ready(
    module: str,
    proc: subprocess.Popen[str],
    out_queue: "queue.Queue[str]",
    timeout_s: int,
    probe: EventIndexProbe | None = None,
) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if probe is not None and probe.done.is_set():
            validate_event_index_summary(module, probe.summary)
            return
        try:
            line = out_queue.get(timeout=0.5)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue

        if not line.startswith("Downloading: "):
            sys.stdout.write(f"[{module}] {line}")
        if "Event index built in" in line:
            validate_event_index_summary(module, line)
            return

    raise RuntimeError(f"{module}: event index did not finish building before timeout")


def _reader_thread(stream, out_queue: "queue.Queue[str]", event_index_probe: EventIndexProbe | None = None,
                   log_probe: LogProbe | None = None) -> None:
    for line in iter(stream.readline, ""):
        if event_index_probe is not None and "Event index built in" in line:
            event_index_probe.record(line)
        if log_probe is not None:
            log_probe.record(line)
        out_queue.put(line)
    stream.close()


def verify_artifact(directory: Path, filename: str) -> Path:
    """Fail closed before starting a server with an unverified release artifact."""
    matches = []
    for line in (directory / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        digest, name = line.split(maxsplit=1)
        if name.removeprefix("*") == filename:
            matches.append(digest)
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-f]{64}", matches[0]):
        raise ValueError(f"Missing or ambiguous checksum for {filename}")
    jar = directory / filename
    actual = hashlib.sha256(jar.read_bytes()).hexdigest()
    if actual != matches[0]:
        raise ValueError(f"SHA256 mismatch for {filename}")
    print(f"Verified artifact: {filename} SHA256={actual}", flush=True)
    return jar


def run_installer_with_retries(
    command: list[str], run_dir: Path, log_path: Path, attempts: int = 3
) -> None:
    """Retry transient loader dependency downloads without hiding final failure."""
    if attempts < 1:
        raise ValueError("Installer attempts must be positive")
    for attempt in range(1, attempts + 1):
        mode = "w" if attempt == 1 else "a"
        try:
            with log_path.open(mode, encoding="utf-8") as log:
                log.write(f"\n=== Installer attempt {attempt}/{attempts} ===\n")
                log.flush()
                subprocess.run(
                    command,
                    cwd=run_dir,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=True,
                    timeout=600,
                )
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == attempts:
                raise
            time.sleep(2 ** (attempt - 1))


def packaged_server_command(root: Path, module: str, run_dir: Path,
                            loader_coordinate: str | None = None,
                            artifact_dir: Path | None = None) -> list[str]:
    """Install the matching loader and load the built JAR as an ordinary mod."""
    build = (root / module / "build.gradle").read_text(encoding="utf-8")

    def version(name: str) -> str:
        match = re.search(rf"^\s*{name}\s*=\s*'([^']+)'", build, re.MULTILINE)
        if match is None:
            raise ValueError(f"Missing {name} in {module}/build.gradle")
        return match.group(1)

    properties = dict(
        line.split("=", 1)
        for line in (root / "gradle.properties").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    jar = root / module / "build" / "libs" / (
        f"{properties['mod_id']}-{module}.x-{properties['mod_version']}.jar"
    )
    if artifact_dir is not None:
        jar = verify_artifact(artifact_dir, jar.name)
    if not jar.is_file():
        raise FileNotFoundError(f"Build {module} before testing its packaged JAR: {jar}")

    if module.startswith("neoforge-"):
        loader_version = loader_coordinate or version('neo_version')
        coordinate = f"net/neoforged/neoforge/{loader_version}"
        filename = f"neoforge-{loader_version}-installer.jar"
        base = "https://maven.neoforged.net/releases"
    else:
        loader_version = loader_coordinate or f"{version('minecraft_version')}-{version('forge_version')}"
        coordinate = f"net/minecraftforge/forge/{loader_version}"
        filename = f"forge-{loader_version}-installer.jar"
        base = "https://maven.minecraftforge.net"

    installer = run_dir / filename
    request = Request(
        f"{base}/{coordinate}/{filename}",
        headers={"User-Agent": "MinecraftMatrixBridge-SystemTest"},
    )
    with urlopen(request, timeout=120) as response, installer.open("wb") as output:
        shutil.copyfileobj(response, output)
    java_home = os.environ.get("JAVA_HOME")
    java = str(Path(java_home) / "bin" / "java") if java_home else "java"
    run_installer_with_retries(
        [java, "-jar", str(installer), "--installServer", str(run_dir)],
        run_dir,
        run_dir / "installer.log",
    )
    mods = run_dir / "mods"
    mods.mkdir(exist_ok=True)
    shutil.copy2(jar, mods / jar.name)
    return installed_server_command(java, run_dir, coordinate)


def installed_server_command(java: str, run_dir: Path, coordinate: str) -> list[str]:
    """Use the installed argument file, or Forge's executable server shim."""
    args_file = run_dir / "libraries" / coordinate / (
        "win_args.txt" if os.name == "nt" else "unix_args.txt"
    )
    command = [java, "-Djna.tmpdir=./jna"]
    if args_file.is_file():
        return [*command, f"@{args_file}", "--nogui"]
    # Forge 1.20.3 installs a runnable shim instead of platform argument files.
    # Match the exact installed coordinate; never choose an arbitrary server JAR.
    if coordinate.startswith("net/minecraftforge/forge/"):
        loader_version = coordinate.rsplit("/", 1)[1]
        shim = run_dir / f"forge-{loader_version}-shim.jar"
        if shim.is_file():
            return [*command, "-jar", str(shim), "--nogui"]
    raise FileNotFoundError(f"Installer did not generate {args_file} or a matching Forge shim JAR")


LOADER_COORDINATE_RE = re.compile(r"\d+(?:\.\d+)+(?:-[A-Za-z0-9]+(?:\.\d+)*)?")


def coordinate_run_dir(base: Path, loader_coordinate: str) -> Path:
    """Per-loader-version run directory under base. Its contents are deleted before each
    run, so only a plain version string (no separators, no "..") is accepted."""
    if not LOADER_COORDINATE_RE.fullmatch(loader_coordinate or ""):
        raise ValueError(f"Invalid loader coordinate: {loader_coordinate!r}")
    return base / loader_coordinate


def run_one(module: str, timeout_s: int, packaged: bool = False,
            loader_coordinate: str | None = None, artifact_dir: Path | None = None) -> None:
    root = Path(__file__).resolve().parents[1]
    # ForgeGradle 6.x (legacy lines) and the 26.x line require different Gradle
    # launchers, so pick the wrapper that matches the module under test.
    modern_26 = module in MODERN_MODULE_EVENT_ALIASES
    if module not in MODULE_EVENT_ALIASES:
        raise ValueError(f"Unknown server test module: {module}")
    if os.name == "nt":
        gradlew_name = "gradlew-26.bat" if modern_26 else "gradlew.bat"
    else:
        gradlew_name = "gradlew-26" if modern_26 else "gradlew"
    gradlew = root / gradlew_name

    run_dir = root / module / "run-systemtest"
    if loader_coordinate:
        # Keep cross-patch test logs separate from the default server test.
        run_dir = coordinate_run_dir(run_dir, loader_coordinate)

    # Make each run clean and deterministic.
    if run_dir.exists():
        shutil.rmtree(run_dir)
    ensure_eula(run_dir)
    server_port = pick_free_port()
    write_server_properties(run_dir, server_port)
    (run_dir / "jna").mkdir(parents=True, exist_ok=True)
    packaged_cmd = packaged_server_command(root, module, run_dir, loader_coordinate, artifact_dir) if packaged else None

    token = "token"
    room_id = "!roomid:example.com"
    room_alias = "#room:example.com"
    self_user_id = "@bot:example.com"

    mock = MockMatrix(
        token=token, self_user_id=self_user_id, room_id=room_id, room_alias=room_alias
    )
    homeserver = mock.start()
    proc: Optional[subprocess.Popen[str]] = None
    try:
        write_systemtest_config(run_dir, homeserver, room_alias)

        env = server_environment(os.environ, token)

        cmd = [str(gradlew), f":{module}:runServer", "--console=plain"]
        if modern_26:
            cmd.insert(1, "-Pomx_modern_26=true")
        if packaged_cmd:
            cmd = packaged_cmd
        proc = subprocess.Popen(
            cmd,
            cwd=str(run_dir if packaged else root),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        assert proc.stdout is not None
        assert proc.stdin is not None

        q: "queue.Queue[str]" = queue.Queue()
        event_index_probe = EventIndexProbe()
        broadcast_probe = LogProbe(MATRIX_PROBE_EXPECTED)
        t = threading.Thread(target=_reader_thread, args=(proc.stdout, q, event_index_probe, broadcast_probe),
                             daemon=True)
        t.start()

        started = False
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                line = q.get(timeout=0.5)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line.startswith("Downloading: "):
                continue
            sys.stdout.write(f"[{module}] {line}")
            if "Done (" in line or 'For help, type "help"' in line:
                started = True
                break

        if not started:
            proc.terminate()
            raise RuntimeError(
                f"{module}: server did not reach 'Done' before timeout; exit={proc.poll()}"
            )

        state = wait_for_bridge_ready(module, run_dir, mock, proc, q, timeout_s=30)
        wait_for_log_probe(module, broadcast_probe, proc, q, timeout_s=30)

        if module in MODULE_EVENT_ALIASES:
            wait_for_event_index_ready(module, proc, q, timeout_s=60, probe=event_index_probe)
            # Brigadier requires quotes around nested class names containing '$'.
            event_alias = json.dumps(event_tap_alias_for_module(module))
            proc.stdin.write(f"matrix event on {event_alias}\n")
            proc.stdin.flush()
            wait_for_send_count(module, mock, proc, q, expected_count=1, timeout_s=15)
            # Diagnostic: show how the tapped event was serialized on this loader.
            print(f"[{module}] event tap message: {tap_message_body(mock.counters.send_bodies[0])}", flush=True)
            proc.stdin.write(f"matrix event off {event_alias}\n")
            proc.stdin.flush()

        # Trigger MC -> Matrix via the built-in command.
        proc.stdin.write("matrix test\n")
        proc.stdin.flush()
        wait_for_send_count(
            module,
            mock,
            proc,
            q,
            expected_count=2,
            timeout_s=15,
        )

        # A real (headless) player: login/logout events, the localized connected
        # notice, and in-game chat through ServerChatEvent to Matrix.
        if run_headless_client(module, server_port):
            wait_for_player_messages(module, mock, proc, q, timeout_s=15)
            print(f"[{module}] player checks OK: join, localized notice, chat, leave", flush=True)

        proc.stdin.write("stop\n")
        proc.stdin.flush()

        try:
            proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError(f"{module}: server did not stop after command timeout")

        if proc.returncode != 0:
            raise RuntimeError(
                f"{module}: run task failed with exit code {proc.returncode}"
            )

        counters = mock.counters
        if counters.whoami_calls < 1:
            raise RuntimeError(
                f"{module}: expected whoami call(s), got {counters.whoami_calls}"
            )
        if counters.resolve_calls < 1:
            raise RuntimeError(
                f"{module}: expected resolveRoomAlias call(s), got {counters.resolve_calls}"
            )
        if counters.sync_calls < 1:
            raise RuntimeError(
                f"{module}: expected sync call(s), got {counters.sync_calls}"
            )
        if counters.send_calls < 1:
            raise RuntimeError(
                f"{module}: expected send call(s) from /matrix test, got {counters.send_calls}"
            )

        print(
            f"[{module}] OK: whoami={counters.whoami_calls} resolve={counters.resolve_calls} sync={counters.sync_calls} send={counters.send_calls} state={state}"
        )
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)
        mock.stop()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path,
                        help="Use built release JARs from this directory; require SHA256SUMS.txt")
    parser.add_argument(
        "--packaged",
        action="store_true",
        help="Install real loaders and test built JARs (use the target Minecraft version's Java)",
    )
    parser.add_argument(
        "--modules",
        nargs="*",
        default=None,
        help="Gradle subprojects to system-test",
    )
    parser.add_argument(
        "--loader-coordinate",
        help="Test one packaged module against another loader (Forge: MC-Forge, NeoForge: version)",
    )
    parser.add_argument(
        "--timeout-s",
        type=int,
        default=600,
        help="Per-module startup timeout in seconds",
    )
    args = parser.parse_args()
    if args.artifact_dir is not None and not args.packaged:
        parser.error("--artifact-dir requires --packaged")
    if args.modules is None:
        args.modules = list(MODULE_EVENT_ALIASES)
    if any(m not in MODULE_EVENT_ALIASES for m in args.modules):
        parser.error("Unknown server test module")
    if args.loader_coordinate:
        if not args.packaged or len(args.modules) != 1:
            parser.error("--loader-coordinate requires --packaged and exactly one module")
        if not LOADER_COORDINATE_RE.fullmatch(args.loader_coordinate):
            parser.error("Invalid loader coordinate")

    for module in args.modules:
        print(f"=== System test: {module} ===")
        run_one(module, args.timeout_s, packaged=args.packaged, loader_coordinate=args.loader_coordinate,
                artifact_dir=args.artifact_dir)
        print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
