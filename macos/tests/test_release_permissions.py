import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import textwrap
import unittest


class ReleasePermissionsTests(unittest.TestCase):
    def test_secret_is_private_and_installed_payload_is_readable(self):
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows/release.yml').read_text()
        step = workflow.split('      - name: Build with maintainer-provided configuration\n', 1)[1].split('      - run:', 1)[0]
        script = textwrap.dedent(step.split('        run: |\n', 1)[1])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder = root / 'macos/scripts/build.sh'
            builder.parent.mkdir(parents=True)
            # Only the packaging boundary is replaced; execute the real workflow's shell block.
            builder.write_text("""python3 - <<'PY'
import json, os, stat
from pathlib import Path
Path('input-mode.json').write_text(json.dumps(stat.S_IMODE(Path(os.environ['TGA_API_CONFIG']).stat().st_mode)))
app = Path('payload/Assistant.app')
app.mkdir(parents=True)
(app / 'public-resource.txt').write_text('synthetic public resource')
PY
""")
            result = subprocess.run(['bash', '-eu', '-c', script], cwd=root, capture_output=True,
                                    env=dict(os.environ, RUNNER_TEMP=str(root), API_CONFIGURATION_JSON='{}'))
            self.assertEqual(result.returncode, 0, '发行步骤执行失败')
            self.assertEqual(json.loads((root / 'input-mode.json').read_text()), 0o600)
            self.assertFalse((root / 'TelegramAPI.json').exists(), '退出时须移除临时Secret文件')
            self.assertEqual(stat.S_IMODE((root / 'payload/Assistant.app').stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((root / 'payload/Assistant.app/public-resource.txt').stat().st_mode), 0o644)
