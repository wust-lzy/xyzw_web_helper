"""发布脚本演练：仅使用临时目录和 Docker 桩，不连接生产或启动服务。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parent.parent
SHA = "a" * 40
WEB = "ghcr.io/wust-lzy/xyzw_web_helper@sha256:" + "c" * 64

DOCKER_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["DOCKER_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\n")
scenario = os.environ.get("SCENARIO", "success")
if args[0] == "ps":
    if scenario == "missing-container":
        pass
    elif scenario == "duplicate-container":
        print("abc123\ndef456")
    else:
        print("abc123")
elif args[0] == "inspect":
    template = args[2]
    if "com.docker.compose.project" in template:
        print("other-project" if scenario == "wrong-project" else "xyzw")
    elif "com.docker.compose.service" in template:
        print("other-service" if scenario == "wrong-service" else "xyzw")
    else:
        print("sha256:" + "d" * 64)
elif args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.30.0")
elif args[:3] == ["compose", "up", "--help"]:
    print("--wait-timeout")
elif args[0] == "compose":
    for command in ["config", "pull", "stop", "up", "ps"]:
        if command in args:
            if command == "up":
                assert os.environ["RELEASE_WEB_IMAGE"].startswith("ghcr.io/") or "cr.aliyuncs.com" in os.environ["RELEASE_WEB_IMAGE"]
                assert "--no-build" in args and "--wait" in args and "--pull" in args
                assert args[-1] == "xyzw"
            if command == "stop":
                assert args[-1] == "xyzw"
            if scenario == command + "-fails":
                sys.exit(1)
            break
'''


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.deploy = self.root / "production"
        self.release = self.deploy / ".deploy/releases" / (SHA + "-123-1")
        (self.release / "docker").mkdir(parents=True)
        for file in ["docker-compose.release.yml", "docker/nginx.conf", "docker/deploy.sh"]:
            shutil.copyfile(SOURCE / file, self.release / file)
        self.calls_path = self.root / "calls.jsonl"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, content in [("docker", DOCKER_STUB), ("flock", '#!/bin/sh\n[ "$SCENARIO" != "locked" ]\n')]:
            target = bin_dir / name
            target.write_text(content)
            target.chmod(0o755)
        self.env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                    "DOCKER_CALLS": str(self.calls_path)}

    def run_deploy(self, scenario="success", web=WEB):
        result = subprocess.run(["bash", str(self.release / "docker/deploy.sh"), str(self.deploy), SHA, web, "xyzw"],
                                env={**self.env, "SCENARIO": scenario}, capture_output=True, text=True)
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines()] if self.calls_path.exists() else []
        return result, calls

    def test_success_stops_and_recreates_web_with_health_wait(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        command_calls = [call for call in calls if "--project-directory" in call]
        commands = [next(name for name in ["config", "pull", "stop", "up", "ps"] if name in call) for call in command_calls]
        self.assertEqual(commands, ["config", "pull", "stop", "up"])
        self.assertEqual((self.deploy / ".deploy/current.release").read_text().strip(), str(self.release))
        history = next((self.deploy / ".deploy/history").glob("*.env")).read_text()
        self.assertIn("RELEASE_WEB_IMAGE=sha256:" + "d" * 64, history)
        self.assertFalse(any("down" in call for call in calls))

    def test_release_nginx_config_is_mounted(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("-f" in call and any(arg.endswith("docker-compose.release.yml") for arg in call) for call in calls))

    def test_env_file_is_optional_and_supported(self):
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("--env-file" in call for call in calls))
        (self.deploy / ".env").write_text("WEB_PORT=3080\n")
        self.calls_path.unlink(missing_ok=True)
        result, calls = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("--env-file" in call for call in calls))

    def test_preflight_failures_never_stop_existing_containers(self):
        for scenario in ["missing-container", "duplicate-container", "wrong-project", "wrong-service", "locked", "config-fails", "pull-fails"]:
            with self.subTest(scenario=scenario):
                self.calls_path.unlink(missing_ok=True)
                result, calls = self.run_deploy(scenario)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any("stop" in call or ("up" in call and "--help" not in call) for call in calls))
                self.assertFalse((self.deploy / ".deploy/current.release").exists())

    def test_up_failure_keeps_release_pointer(self):
        result, calls = self.run_deploy("up-fails")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.deploy / ".deploy/current.release").exists())
        self.assertTrue(any("ps" in call for call in calls))

    def test_rejects_non_digest_image_reference(self):
        result, calls = self.run_deploy(web="ghcr.io/wust-lzy/xyzw_web_helper:latest")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_rejects_release_outside_deploy_dir(self):
        result = subprocess.run(["bash", str(self.release / "docker/deploy.sh"), str(self.root), SHA, WEB, "xyzw"],
                                env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
