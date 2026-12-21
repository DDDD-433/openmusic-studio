"""Offline validation for tracked service scripts (no GPU, no network)."""

from __future__ import annotations

import ast
import json
import math
import os
import subprocess
import sys
import unittest
from pathlib import Path

SERVICES = Path(__file__).resolve().parent.parent
COMMON = SERVICES / "common"
REPO_ROOT = SERVICES.parent.parent


class ServiceOfflineTests(unittest.TestCase):
    def test_manifests_load(self):
        for name in ("moss-sfx", "kokoro-tts"):
            manifest = SERVICES / name / "manifest.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertIn("revision", data)
            self.assertIn("repo_id", data)
            self.assertGreater(len(data.get("files", [])), 0)

    def test_moss_manifest_covers_config_hashes(self):
        moss = json.loads((SERVICES / "moss-sfx" / "manifest.json").read_text(encoding="utf-8"))
        paths = {e["path"] for e in moss["files"]}
        for required in (
            "model_index.json",
            "transformer/config.json",
            "vae/config.json",
            "vae/vae_128d_48k.pth",
        ):
            self.assertIn(required, paths)
        self.assertEqual(moss.get("code_revision"), "934d6826b084c46a0d033402174d5f8ac4ed2519")

    def test_kokoro_manifest_covers_config_and_g2p(self):
        data = json.loads((SERVICES / "kokoro-tts" / "manifest.json").read_text(encoding="utf-8"))
        paths = {e["path"] for e in data["files"]}
        self.assertIn("config.json", paths)
        g2p = data.get("g2p_model") or {}
        self.assertIn("wheel_url", g2p)
        self.assertIn("installed_manifest_sha256", g2p)

    def test_python_syntax(self):
        for path in SERVICES.rglob("*.py"):
            if path.parts[-2] == "tests":
                continue
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path))

    def test_moss_default_port_matches_manifest(self):
        manifest = json.loads((SERVICES / "moss-sfx" / "manifest.json").read_text(encoding="utf-8"))
        server = (SERVICES / "moss-sfx" / "moss_sfx_server.py").read_text(encoding="utf-8")
        self.assertIn('"8765"', server)
        self.assertEqual(manifest["default_port"], 8765)

    def test_kokoro_default_port_matches_manifest(self):
        manifest_path = SERVICES / "kokoro-tts" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        server = (SERVICES / "kokoro-tts" / "kokoro_tts_server.py").read_text(encoding="utf-8")
        self.assertIn('"8300"', server)
        self.assertEqual(manifest["default_port"], 8300)

    def test_download_scripts_require_ack(self):
        for rel in ("moss-sfx/download_weights.py", "kokoro-tts/download_weights.py"):
            text = (SERVICES / rel).read_text(encoding="utf-8")
            self.assertIn("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD", text)

    def test_verify_manifest_safe_path_rejects_dotdot(self):
        sys.path.insert(0, str(COMMON))
        from verify_manifest import _safe_rel

        root = Path("C:/tmp/runtime").resolve()
        self.assertIsNone(_safe_rel(root, "../secrets"))
        self.assertIsNone(_safe_rel(root, "D:x"))
        self.assertIsNotNone(_safe_rel(root, "tokenizer/tokenizer.json"))

    def test_verify_manifest_snapshot_precedence(self):
        sys.path.insert(0, str(COMMON))
        from verify_manifest import verify_tree

        with self.subTest("missing snapshot flagged"):
            bogus = Path("/nonexistent-root-xyz")
            manifest = {"revision": "abc", "repo_id": "x/y", "files": []}
            ok, errors = verify_tree(bogus, manifest)
            self.assertFalse(ok)
            self.assertTrue(any("missing HF snapshot" in e for e in errors))

    def test_loopback_host_guard(self):
        sys.path.insert(0, str(COMMON))
        from service_env import assert_loopback_host

        self.assertEqual(assert_loopback_host("127.0.0.1"), "127.0.0.1")
        with self.assertRaises(ValueError):
            assert_loopback_host("0.0.0.0", env_name="TEST_HOST")

    def test_moss_duration_ceil_policy(self):
        server = (SERVICES / "moss-sfx" / "moss_sfx_server.py").read_text(encoding="utf-8")
        core = (SERVICES / "moss-sfx" / "moss_sfx_core.py").read_text(encoding="utf-8")
        self.assertIn("math.ceil", core)
        self.assertIn("1.0 <= seconds <= 30.0", server)
        for seconds, want in ((0.5, 1), (1.4, 2), (2.0, 2), (10.1, 11)):
            self.assertEqual(max(1, math.ceil(float(seconds))), want)

    def test_moss_server_single_threaded_cuda_path(self):
        text = (SERVICES / "moss-sfx" / "moss_sfx_server.py").read_text(encoding="utf-8")
        self.assertNotIn("ThreadingHTTPServer", text)
        self.assertNotIn("_load_worker", text)
        self.assertIn("HTTPServer", text)
        self.assertRegex(text, r"def main\(\):[\s\S]*load\(\)")

    def test_install_scripts_new_item_ps51_compatible(self):
        for name in ("kokoro-tts", "moss-sfx"):
            text = (SERVICES / name / "install.ps1").read_text(encoding="utf-8")
            self.assertNotRegex(text, r"New-Item[^\n\r]*-LiteralPath")

    def test_kokoro_install_network_consent_before_uv(self):
        text = (SERVICES / "kokoro-tts" / "install.ps1").read_text(encoding="utf-8")
        consent = text.find("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD")
        uv_venv = text.find("uv venv")
        uv_pip_deps = text.find("uv pip install --python")
        self.assertGreater(consent, 0)
        self.assertGreater(uv_venv, consent)
        self.assertGreater(uv_pip_deps, consent)

    def test_moss_install_network_consent_before_clone_and_uv(self):
        text = (SERVICES / "moss-sfx" / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("Test-MossNetworkInstallRequired", text)
        self.assertIn("$netConsentFromSwitch", text)
        consent = text.find("First MOSS install requires")
        clone = text.find("git clone")
        uv_venv = text.find("uv venv")
        uv_pip = text.find("uv pip")
        self.assertGreater(consent, 0)
        self.assertGreater(clone, consent)
        self.assertGreater(uv_venv, consent)
        self.assertGreater(uv_pip, consent)
        self.assertRegex(
            text,
            r"\} finally \{[\s\S]*Restore-EnvVar -Name 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD'",
        )

    def test_kokoro_install_verify_g2p_uses_env_paths(self):
        text = (SERVICES / "kokoro-tts" / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("OM_VERIFY_COMMON", text)
        self.assertIn("os.environ['OM_VERIFY_MANIFEST']", text)
        self.assertNotRegex(text, r"Path\(r'\$")

    def test_pin_hf_snapshot_ref_writes_refs_main(self):
        import tempfile

        sys.path.insert(0, str(COMMON))
        from service_env import pin_hf_runtime, pin_hf_snapshot_ref

        rev = "f3ff3571791e39611d31c381e3a41a3af07b4987"
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hf-home"
            pin_hf_runtime(hf, offline=True)
            pin_hf_snapshot_ref("hexgrad/Kokoro-82M", rev)
            ref = hf / "hub" / "models--hexgrad--Kokoro-82M" / "refs" / "main"
            self.assertTrue(ref.is_file())
            self.assertEqual(ref.read_bytes(), rev.encode("ascii"))
            self.assertEqual(len(ref.read_bytes()), 40)
            self.assertNotIn(b"\n", ref.read_bytes())
            self.assertNotIn(b"\r", ref.read_bytes())

    def test_hf_offline_main_ref_resolves_snapshot(self):
        """Isolated subprocess: pin_hf_runtime must run before huggingface_hub import."""
        probe = subprocess.run(
            [sys.executable, "-B", "-c", "import huggingface_hub"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if probe.returncode != 0:
            self.skipTest("huggingface_hub not installed")

        rev = "f3ff3571791e39611d31c381e3a41a3af07b4987"
        script = f"""
import sys
import tempfile
from pathlib import Path

COMMON = Path({str(COMMON)!r})
sys.path.insert(0, str(COMMON))
from service_env import pin_hf_runtime, pin_hf_snapshot_ref

rev = {rev!r}
with tempfile.TemporaryDirectory() as td:
    hf = Path(td) / "hf-home"
    pin_hf_runtime(hf, offline=True)
    pin_hf_snapshot_ref("hexgrad/Kokoro-82M", rev)
    snap = (
        hf
        / "hub"
        / "models--hexgrad--Kokoro-82M"
        / "snapshots"
        / rev
        / "voices"
        / "af_heart.pt"
    )
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_bytes(b"\\x00" * 8)
    from huggingface_hub import hf_hub_download

    resolved = hf_hub_download("hexgrad/Kokoro-82M", "voices/af_heart.pt", revision="main")
    if Path(resolved).resolve() != snap.resolve():
        raise SystemExit(1)
print("HF_OFFLINE_OK")
"""
        child_env = os.environ.copy()
        for var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACEHUB_API_TOKEN", "HF_HOME"):
            child_env.pop(var, None)
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env=child_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("HF_OFFLINE_OK", proc.stdout)

    def test_kokoro_server_pins_hf_revision(self):
        text = (SERVICES / "kokoro-tts" / "kokoro_tts_server.py").read_text(encoding="utf-8")
        self.assertIn("pin_hf_snapshot_ref", text)
        self.assertIn("revision=REVISION", text)
        self.assertRegex(text, r"pipe\.voices\[voice\]\s*=\s*pipe\.load_voice\(")

    def test_api_default_moss_port_matches_service(self):
        moss_py = REPO_ROOT / "apps" / "api" / "src" / "openmusic" / "backends" / "sfx_moss.py"
        self.assertIn("8765", moss_py.read_text(encoding="utf-8"))

    def test_ps51_new_item_path_parameter(self):
        ps = r"""
$ErrorActionPreference = 'Stop'
$d = Join-Path $env:TEMP ('om-newitem-' + [guid]::NewGuid().ToString())
$null = New-Item -ItemType Directory -Force -Path $d
if (-not (Test-Path -LiteralPath $d)) { exit 3 }
Remove-Item -LiteralPath $d -Force
Write-Output 'NEW_ITEM_OK'
"""
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NEW_ITEM_OK", proc.stdout)

    def test_service_paths_creates_missing_services_root(self):
        import tempfile

        empty = Path(tempfile.mkdtemp()) / "brand-new-oms-services-root"
        script = COMMON / "ServicePaths.ps1"
        ps = f"""
$ErrorActionPreference='Stop'
$env:OPENMUSIC_SERVICES_ROOT='{empty}'
. '{script}'
$base = Get-OpenMusicServicesBase
if (-not (Test-Path -LiteralPath $base)) {{ exit 9 }}
Write-Output $base
"""
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(empty.is_dir())

    def test_download_weights_refuse_without_consent(self):
        for name in ("moss-sfx", "kokoro-tts"):
            env = os.environ.copy()
            env["OPENMUSIC_ALLOW_NETWORK_DOWNLOAD"] = "0"
            proc = subprocess.run(
                [sys.executable, "-B", str(SERVICES / name / "download_weights.py")],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout)


if __name__ == "__main__":
    unittest.main()