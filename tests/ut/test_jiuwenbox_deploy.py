# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""jiuwenbox_deploy.sh 日志落盘与 logrotate 单元测试。

脚本末尾直接调用 ``main "$@"``，测试时去掉这一行再 source 函数定义。
``_JIUWENBOX_LOGROTATE_CONF`` 指到临时目录，避免写真实的 /etc/logrotate.d。
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SH = ROOT / "deploy/jiuwenbox/jiuwenbox_deploy.sh"


def _posix(path) -> str:
    """Windows 盘符路径转 POSIX 形式；WSL/Linux 路径原样返回。"""
    p = str(path)
    if os.name == "nt" and re.match(r"^[A-Za-z]:[\\/]", p):
        return "/{}{}".format(p[0].lower(), p[2:].replace("\\", "/"))
    return p


def _script_without_main() -> str:
    return DEPLOY_SH.read_text(encoding="utf-8").rsplit('main "$@"', 1)[0]


def _fn_body(source: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\) \{{(.*?)^\}}", source, re.M | re.S)
    if match is None:
        raise AssertionError(f"function {name} not found")
    return match.group(1)


@unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux bash")
class JiuwenboxDeployLogrotateTest(unittest.TestCase):
    def _run(self, snippet: str, **env):
        script = _script_without_main() + "\n" + snippet + "\n"
        merged = os.environ.copy()
        merged.pop("JIUWENBOX_LOG_DIR", None)
        merged.update(env)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=merged,
        )

    def test_default_log_dir_is_component_subdirectory(self):
        result = self._run('echo "[${LOG_DIR}]"; echo "[${LOG_FILE}]"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip().splitlines(),
            ["[/var/log/agentos/jiuwenbox]", "[/var/log/agentos/jiuwenbox/jiuwenbox.log]"],
        )

    def test_env_log_dir_overrides_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = _posix(Path(tmp) / "custom-logs")
            result = self._run(
                'echo "[${LOG_DIR}]"; echo "[${LOG_FILE}]"',
                JIUWENBOX_LOG_DIR=log_dir,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.strip().splitlines(),
                [f"[{log_dir}]", f"[{log_dir}/jiuwenbox.log]"],
            )

    def test_write_logrotate_emits_copytruncate_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            logrotate_dir = root / "logrotate.d"
            logrotate_dir.mkdir()
            conf = logrotate_dir / "agentos-jiuwenbox"
            posix_log_dir = _posix(log_dir)
            result = self._run(
                f'LOG_DIR="{posix_log_dir}"\n'
                f'LOG_FILE="{posix_log_dir}/jiuwenbox.log"\n'
                f'_JIUWENBOX_LOGROTATE_CONF="{_posix(conf)}"\n'
                "_jiuwenbox_write_logrotate\n",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            text = conf.read_text(encoding="utf-8")
            self.assertIn(f"{posix_log_dir}/*.log {{", text)
            self.assertIn("daily", text)
            self.assertIn("maxsize 100M", text)
            self.assertIn("rotate 14", text)
            self.assertIn("copytruncate", text)
            self.assertIn("delaycompress", text)
            self.assertEqual(oct(conf.stat().st_mode & 0o777), oct(0o644))

    def test_write_logrotate_skips_missing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-logrotate.d" / "agentos-jiuwenbox"
            result = self._run(
                f'_JIUWENBOX_LOGROTATE_CONF="{_posix(missing)}"\n'
                "_jiuwenbox_write_logrotate\n",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("not found; skip logrotate", result.stderr)
            self.assertFalse(missing.exists())

    def test_uninstall_keeps_logs_but_drops_logrotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            log_dir.mkdir()
            log_file = log_dir / "jiuwenbox.log"
            log_file.write_text("keep-me\n", encoding="utf-8")
            logrotate_dir = root / "logrotate.d"
            logrotate_dir.mkdir()
            conf = logrotate_dir / "agentos-jiuwenbox"
            conf.write_text("placeholder\n", encoding="utf-8")
            result = self._run(
                f'LOG_DIR="{_posix(log_dir)}"\n'
                f'LOG_FILE="{_posix(log_file)}"\n'
                f'_JIUWENBOX_LOGROTATE_CONF="{_posix(conf)}"\n'
                '_jiuwenbox_has_systemd() { return 1; }\n'
                "stop_server_processes() { return 0; }\n"
                "uninstall_on_this_host\n",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(conf.exists(), "uninstall 应删除 logrotate 配置")
            self.assertTrue(log_file.exists(), "uninstall 应保留历史日志")
            self.assertEqual(log_file.read_text(encoding="utf-8"), "keep-me\n")

    def test_append_path_writes_logrotate_journald_fallback_does_not(self):
        source = DEPLOY_SH.read_text(encoding="utf-8")
        start_body = _fn_body(source, "_jiuwenbox_start_systemd")
        match = re.search(
            r'if \[\[ "\$\{systemd_ver\}".*?then(.*?)else(.*?)fi',
            start_body,
            re.S,
        )
        self.assertIsNotNone(match, "未找到 systemd append / journald 分支")
        append_branch, journal_branch = match.group(1), match.group(2)
        self.assertIn("_jiuwenbox_write_logrotate", append_branch)
        self.assertNotIn("_jiuwenbox_write_logrotate", journal_branch)
        self.assertIn("StandardOutput=journal", journal_branch)

        nohup_body = _fn_body(source, "start_on_this_host")
        self.assertIn("_jiuwenbox_write_logrotate", nohup_body)

        uninstall_body = _fn_body(source, "uninstall_on_this_host")
        self.assertIn('rm -f "${_JIUWENBOX_LOGROTATE_CONF}"', uninstall_body)
        self.assertNotIn('rm -rf "${LOG_DIR}"', uninstall_body)
        self.assertNotIn('rm -f "${LOG_FILE}"', uninstall_body)
