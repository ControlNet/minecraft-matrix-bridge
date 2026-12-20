"""Offline regression tests using synthetic artifact bytes, not Minecraft JARs."""
import hashlib
import json
import io
import queue
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import system_test_all
from system_test_all import verify_artifact, MODULE_EVENT_ALIASES
from release_metadata import validate_server_coverage



class PickFreePortTest(unittest.TestCase):
    def test_port_is_outside_the_ephemeral_range_and_bindable(self):
        # Outbound connections take ephemeral ports, which can claim a probed one before
        # Minecraft binds it.
        for _ in range(20):
            port = system_test_all.pick_free_port()
            self.assertGreaterEqual(port, system_test_all.SERVER_PORT_RANGE[0])
            self.assertLess(port, system_test_all.SERVER_PORT_RANGE[1])
            self.assertLess(port, 32768)
            with system_test_all.socket.socket() as probe:
                probe.bind(("127.0.0.1", port))

    def test_ports_picked_before_either_listens_differ(self):
        # The real Matrix test picks Synapse's and Minecraft's ports before starting either.
        with patch.object(system_test_all, "_PICKED_PORTS", set()), \
                patch.object(system_test_all.random.SystemRandom, "randrange", side_effect=[25000, 25000, 25001]):
            self.assertEqual(25000, system_test_all.pick_free_port())
            self.assertEqual(25001, system_test_all.pick_free_port())

class ArtifactTests(unittest.TestCase):
    def test_installer_retries_a_transient_failure(self):
        command = ["java", "-jar", "synthetic-installer.jar"]
        failure = system_test_all.subprocess.CalledProcessError(1, command)
        success = system_test_all.subprocess.CompletedProcess(command, 0)
        log = self.directory / "installer.log"

        with patch.object(
            system_test_all.subprocess, "run", side_effect=[failure, success]
        ) as run, patch.object(system_test_all.time, "sleep") as sleep:
            system_test_all.run_installer_with_retries(
                command, self.directory, log
            )

        self.assertEqual(2, run.call_count)
        sleep.assert_called_once_with(1)
        self.assertIn("Installer attempt 1/3", log.read_text())
        self.assertIn("Installer attempt 2/3", log.read_text())

    def test_installer_preserves_the_final_failure(self):
        command = ["java", "-jar", "synthetic-installer.jar"]
        failure = system_test_all.subprocess.CalledProcessError(1, command)
        with patch.object(
            system_test_all.subprocess,
            "run",
            side_effect=[failure, failure, failure],
        ), patch.object(system_test_all.time, "sleep"):
            with self.assertRaises(system_test_all.subprocess.CalledProcessError):
                system_test_all.run_installer_with_retries(
                    command, self.directory, self.directory / "installer.log"
                )

    def test_installed_server_prefers_platform_argument_file(self):
        for platform, filename in (("posix", "unix_args.txt"), ("nt", "win_args.txt")):
            coordinate = "net/minecraftforge/forge/1.20.3-49.0.2"
            args = self.directory / "libraries" / coordinate / filename
            args.parent.mkdir(parents=True, exist_ok=True)
            args.write_text("synthetic argument file; not executable")
            (self.directory / "forge-1.20.3-49.0.2-shim.jar").write_bytes(b"synthetic shim")
            with patch.object(system_test_all.os, "name", platform):
                command = system_test_all.installed_server_command("java", self.directory, coordinate)
            self.assertEqual(["java", "-Djna.tmpdir=./jna", f"@{args}", "--nogui"], command)

    def test_forge_shim_is_used_when_arguments_are_absent(self):
        shim = self.directory / "forge-1.20.3-49.0.2-shim.jar"
        shim.write_bytes(b"synthetic shim; not a runnable JAR")
        command = system_test_all.installed_server_command(
            "java", self.directory, "net/minecraftforge/forge/1.20.3-49.0.2")
        self.assertEqual(["java", "-Djna.tmpdir=./jna", "-jar", str(shim), "--nogui"], command)

    def test_unrelated_shim_does_not_mask_missing_launcher(self):
        (self.directory / "forge-1.20.3-49.0.2-shim.jar").write_bytes(b"synthetic shim")
        for coordinate in ("net/minecraftforge/forge/1.20.4-49.0.3",
                           "net/neoforged/neoforge/21.1.250"):
            with self.assertRaises(FileNotFoundError):
                system_test_all.installed_server_command("java", self.directory, coordinate)

    def test_early_event_index_message_is_not_lost_by_bridge_readiness(self):
        probe = system_test_all.EventIndexProbe()
        output = queue.Queue()
        summary = "Event index built in 6 ms: scanned 2 jars, 100 classes, found 20 events\n"
        system_test_all._reader_thread(io.StringIO(summary), output, probe)
        output.get_nowait()  # Bridge readiness may consume the log before the event probe.
        system_test_all.wait_for_event_index_ready("forge-1.18", None, output, timeout_s=1, probe=probe)

    def test_matrix_probe_arrives_after_the_discarded_initial_sync(self):
        import json as _json
        from urllib.request import Request, urlopen
        mock = system_test_all.MockMatrix("t", "@bot:x", "!r:x", "#r:x")
        base = mock.start()
        try:
            bodies = []
            for _ in range(3):
                request = Request(f"{base}/_matrix/client/v3/sync", headers={"Authorization": "Bearer t"})
                with urlopen(request, timeout=5) as response:
                    events = _json.load(response)["rooms"]["join"]["!r:x"]["timeline"]["events"]
                bodies.append([event["event_id"] for event in events])
        finally:
            mock.stop()
        # Sync #1 is the initial catch-up that the bridge discards by design.
        self.assertEqual(bodies[system_test_all.MATRIX_PROBE_SYNC - 1], [f"$e{system_test_all.MATRIX_PROBE_SYNC}"])
        self.assertEqual(bodies[2], [])

    def test_broadcast_probe_is_seen_even_if_readiness_consumed_the_line(self):
        probe = system_test_all.LogProbe(system_test_all.MATRIX_PROBE_EXPECTED)
        output = queue.Queue()
        system_test_all._reader_thread(io.StringIO("[Server thread/INFO]: " + system_test_all.MATRIX_PROBE_EXPECTED + "\n"),
                                       output, None, probe)
        output.get_nowait()
        system_test_all.wait_for_log_probe("forge-1.19", probe, None, output, timeout_s=1)

    def test_empty_event_index_is_rejected(self):
        probe = system_test_all.EventIndexProbe()
        probe.record("Event index built in 5 ms: scanned 0 jars, 0 classes, found 0 events\n")

        with self.assertRaisesRegex(RuntimeError, "event index is empty"):
            system_test_all.wait_for_event_index_ready(
                "neoforge-1.21", None, queue.Queue(), timeout_s=1, probe=probe
            )

    def test_release_cannot_advertise_untested_patch(self):
        result = {"modern": {"include": [{"module": "forge-26.1", "game_versions": '["26.1","26.1.1"]'}]}}
        with self.assertRaisesRegex(ValueError, "missing=.*26.1.1"):
            validate_server_coverage(result, [{"module": "forge-26.1", "minecraft": "26.1"}])

    def test_release_coverage_requires_matching_loader_module(self):
        result = {"modern": {"include": [{"module": "forge-26.1", "game_versions": '["26.1"]'}]}}
        with self.assertRaises(ValueError):
            validate_server_coverage(result, [{"module": "neoforge-26.1", "minecraft": "26.1"}])
        validate_server_coverage(result, [{"module": "forge-26.1", "minecraft": "26.1"}])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.filename = "test-artifact.jar"
        self.jar = self.directory / self.filename
        self.jar.write_bytes(b"synthetic test artifact; not a runnable JAR")
        self.line = hashlib.sha256(self.jar.read_bytes()).hexdigest() + "  " + self.filename + "\n"
        self.manifest = self.directory / "SHA256SUMS.txt"
        self.manifest.write_text(self.line)

    def test_valid_artifact_is_used_without_rebuilding(self):
        self.assertEqual(self.jar, verify_artifact(self.directory, self.filename))

    def test_modified_artifact_is_rejected(self):
        self.jar.write_bytes(b"tampered synthetic artifact")
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            verify_artifact(self.directory, self.filename)

    def test_missing_manifest_is_rejected(self):
        self.manifest.unlink()
        with self.assertRaises(FileNotFoundError):
            verify_artifact(self.directory, self.filename)

    def test_missing_checksum_is_rejected(self):
        self.manifest.write_text("")
        with self.assertRaises(ValueError):
            verify_artifact(self.directory, self.filename)

    def test_duplicate_checksum_is_rejected(self):
        self.manifest.write_text(self.line * 2)
        with self.assertRaises(ValueError):
            verify_artifact(self.directory, self.filename)

    def test_missing_jar_is_rejected(self):
        self.jar.unlink()
        with self.assertRaises(FileNotFoundError):
            verify_artifact(self.directory, self.filename)

    def test_matrix_covers_all_modules_and_patch_families(self):
        root = Path(__file__).resolve().parent
        targets = json.loads((root / "server-test-targets.json").read_text())
        releases = json.loads((root / "release-targets.json").read_text())
        exclusions = json.loads((root / "server-test-exclusions.json").read_text())
        modules = {t["module"] for t in releases}
        self.assertEqual(modules, {t["module"] for t in targets})
        self.assertEqual(modules, set(MODULE_EVENT_ALIASES))
        keys = [(t["module"], t["minecraft"]) for t in targets]
        self.assertEqual(len(keys), len(set(keys)))
        counts = {"1.18": 2, "1.19": 4, "1.20": 6, "1.21": 11, "26.1": 2, "26.2": 0, "26.3": 0, "26.4": 1}
        result = {"all": {"include": []}}
        for release in releases:
            family = release["family"]
            expected = [family] + [f"{family}.{i}" for i in range(1, counts[family] + 1)]
            result["all"]["include"].append({"module": release["module"], "game_versions": json.dumps(expected)})
        validate_server_coverage(result, targets, exclusions)
        self.assertEqual(51, len(targets))
        self.assertEqual({("forge-1.20", "1.20.5"), ("forge-1.21", "1.21.2")},
                         {(t["module"], t["minecraft"]) for t in exclusions})
        for target in targets:
            modern = "-26." in target["module"]
            expected_java = 25 if modern else 21 if target["minecraft"].startswith("1.21") or target["minecraft"] == "1.20.6" else 17
            self.assertEqual(expected_java, target["java"])
            self.assertEqual("dist-26" if modern else "dist", target["artifact"])
            self.assertRegex(target["loader"], r"^\d+(?:\.\d+)+(?:-[A-Za-z0-9]+(?:\.\d+)*)?$")
            if target["module"].startswith("forge-"):
                self.assertTrue(target["loader"].startswith(target["minecraft"] + "-"))
            else:
                prefix = target["minecraft"]
                if prefix.startswith("1."):
                    prefix = prefix[2:]
                    if "." not in prefix:
                        prefix += ".0"
                elif prefix.count(".") == 1:
                    prefix += ".0"
                self.assertTrue(target["loader"].startswith(prefix + "."))

    def test_exclusion_preserves_release_tags(self):
        target = {"module": "forge-1.20", "game_versions": '["1.20.5","1.20.6"]'}
        result = {"legacy": {"include": [target]}}
        tests = [{"module": "forge-1.20", "minecraft": "1.20.6"}]
        exclusions = [{"module": "forge-1.20", "minecraft": "1.20.5", "reason": "No published Forge loader"}]
        with self.assertRaises(ValueError):
            validate_server_coverage(result, tests)
        validate_server_coverage(result, tests, exclusions)
        self.assertEqual('["1.20.5","1.20.6"]', target["game_versions"])

    def test_exclusions_cannot_hide_an_existing_test(self):
        result = {"legacy": {"include": [{"module": "forge-1.20", "game_versions": '["1.20.6"]'}]}}
        tests = [{"module": "forge-1.20", "minecraft": "1.20.6"}]
        with self.assertRaises(ValueError):
            validate_server_coverage(result, tests, [{**tests[0], "reason": "Overlap"}])

    def test_legacy_packaged_cli_forwards_release_artifact(self):
        with patch("sys.argv", ["system_test_all.py", "--packaged", "--artifact-dir", "dist",
                                "--modules", "forge-1.18", "--loader-coordinate", "1.18.2-40.3.12"]), \
                patch.object(system_test_all, "run_one") as run, patch("builtins.print"):
            self.assertEqual(0, system_test_all.main())
        run.assert_called_once_with("forge-1.18", 600, packaged=True,
                                    loader_coordinate="1.18.2-40.3.12", artifact_dir=Path("dist"))

    def test_workflows_share_full_matrix_and_build_each_group_once(self):
        root = Path(__file__).resolve().parents[1]
        for filename in ("ci-dev.yml", "release.yml"):
            workflow = (root / ".github/workflows" / filename).read_text()
            self.assertIn("uses: ./.github/workflows/server-tests.yml", workflow)
            self.assertIn("./scripts/build_dist.sh --legacy-only", workflow)
            self.assertNotIn("server-tests-26.yml", workflow)
        matrix = (root / ".github/workflows/server-tests.yml").read_text()
        self.assertIn("name: ${{ matrix.artifact }}", matrix)
        self.assertIn("fail-fast: false", matrix)
        self.assertNotIn("continue-on-error", matrix)
        self.assertNotIn("max-parallel", matrix)
        self.assertNotIn("./gradlew", matrix)



class ServerEnvironmentTests(unittest.TestCase):
    def test_gradle_uses_its_own_default_user_home(self):
        # A repo-local default forced a cold cache where ForgeGradle 7 must download JDK 8.
        env = system_test_all.server_environment({"PATH": "/usr/bin"}, "token")
        self.assertNotIn("GRADLE_USER_HOME", env)
        self.assertEqual("token", env["MATRIX_ACCESS_TOKEN"])
        self.assertEqual("/usr/bin", env["PATH"])

    def test_explicit_gradle_user_home_is_kept(self):
        env = system_test_all.server_environment({"GRADLE_USER_HOME": "/isolated"}, "token")
        self.assertEqual("/isolated", env["GRADLE_USER_HOME"])

    def test_caller_environment_is_not_mutated(self):
        original = {"PATH": "/usr/bin"}
        system_test_all.server_environment(original, "token")
        self.assertEqual({"PATH": "/usr/bin"}, original)


class HeadlessClientTests(unittest.TestCase):
    """Synthetic mock-Matrix bodies and client results; no Minecraft server is started."""

    def body(self, text):
        return json.dumps({"msgtype": "m.text", "body": text, "m.mentions": {}})

    def test_player_messages_are_all_required(self):
        bodies = [self.body(text) for text in system_test_all.EXPECTED_PLAYER_BODIES]
        self.assertEqual([], system_test_all.missing_player_messages(bodies))
        self.assertEqual([system_test_all.EXPECTED_PLAYER_BODIES[2]],
                         system_test_all.missing_player_messages(bodies[:2]))

    def test_player_messages_may_arrive_batched_into_one_body(self):
        joined, chat, left = system_test_all.EXPECTED_PLAYER_BODIES
        bodies = [self.body(f"{joined}\n[MC] [TEST] now"), self.body(f"{chat}\n{left}")]
        self.assertEqual([], system_test_all.missing_player_messages(bodies))
        # A line must match whole; a longer line containing it does not count.
        self.assertEqual([chat], system_test_all.missing_player_messages(
            [self.body(joined), self.body(chat + " extra"), self.body(left)]))

    def test_expected_messages_cover_join_chat_and_leave(self):
        joined, chat, left = system_test_all.EXPECTED_PLAYER_BODIES
        self.assertIn("joined the game", joined)
        self.assertIn(system_test_all.CLIENT_CHAT, chat)
        self.assertIn("left the game", left)

    def test_client_expects_the_localized_connected_notice(self):
        lang = json.loads((system_test_all.ROOT / "core/src/main/resources/assets/minecraftmatrixbridge/lang"
                           / f"{system_test_all.CLIENT_LOCALE}.json").read_text(encoding="utf-8"))
        template = lang["minecraftmatrixbridge.connected"]
        self.assertTrue(template.startswith(system_test_all.CLIENT_EXPECT))
        self.assertNotIn("Matrix room connected", system_test_all.CLIENT_EXPECT, "must not match the English text")

    def test_systemtest_config_enables_join_and_leave_notices(self):
        with tempfile.TemporaryDirectory() as run_dir:
            system_test_all.write_systemtest_config(Path(run_dir), "http://127.0.0.1:1", "#room:example.com")
            config = (Path(run_dir) / "config/minecraftmatrixbridge.toml").read_text(encoding="utf-8")
        self.assertIn("enableJoinLeaveToMatrix=true", config.splitlines())

    def test_server_test_workflow_installs_the_locked_client(self):
        workflow = (system_test_all.ROOT / ".github/workflows/server-tests.yml").read_text(encoding="utf-8")
        self.assertIn("uses: actions/setup-node@", workflow)
        self.assertIn("cache-dependency-path: scripts/headless-client/package-lock.json", workflow)
        # `npm ci` installs exactly the lockfile (with integrity hashes), never newer versions.
        self.assertIn("npm ci --prefix scripts/headless-client", workflow)
        self.assertLess(workflow.index("npm ci --prefix scripts/headless-client"),
                        workflow.index("python3 scripts/system_test_all.py --packaged"))

    def test_missing_client_dependencies_fail_loudly(self):
        with tempfile.TemporaryDirectory() as empty:
            with patch.object(system_test_all, "HEADLESS_CLIENT_DIR", Path(empty)):
                with self.assertRaisesRegex(RuntimeError, "npm ci"):
                    system_test_all.headless_client_command(25565)

    def test_unsupported_protocol_is_reported_not_hidden(self):
        result = system_test_all.interpret_client_exit("forge-26.2", 3, ['{"event":"unsupported","protocol":999}'])
        self.assertFalse(result)
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            system_test_all.interpret_client_exit("forge-1.20", 1, ['{"event":"timeout"}'])
        self.assertTrue(system_test_all.interpret_client_exit("forge-1.20", 0, ['{"event":"done"}']))

if __name__ == "__main__":
    unittest.main()
