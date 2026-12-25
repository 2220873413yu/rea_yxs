"""Local Windows OCR for the ordinary monster territory prompt. Frames never go to disk."""
import base64
import json
from pathlib import Path
import re
import subprocess

from bootstrap import ADB, adb
from instance_config import DEVICE


def capture_frame():
    """Capture the selected emulator at native resolution without using the Windows desktop."""
    return subprocess.check_output([ADB, '-s', DEVICE, 'exec-out', 'screencap', '-p'],
                                   timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)


def read_prompt(frame):
    """Return only verified button geometry and stock. Missing OCR support fails closed."""
    script = Path(__file__).with_suffix('.ps1').read_text(encoding='utf-8')
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                            input=base64.b64encode(frame) + b'\n', capture_output=True, timeout=6,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError('疾行令弹窗或数量无法核实，请检查游戏画面和 Windows 中文 OCR')
    return json.loads(result.stdout) if result.stdout.strip() else None


def new_prompt(before):
    """Require a newly appeared, stable one-item prompt after a matched departure rejection."""
    if read_prompt(before) is not None:
        raise RuntimeError('出征前已存在疾行令提示，无法确认归属')
    current = read_prompt(capture_frame())
    if current is None:
        return None
    if read_prompt(capture_frame()) != current:
        raise RuntimeError('疾行令提示已变化，未点击')
    return current


def tap_prompt(prompt):
    """Tap once in the foreground game only. A zero count targets the verified close icon."""
    window = adb('shell', 'dumpsys', 'window', timeout=3).stdout
    if not re.search(r'mCurrentFocus=.*\bcom\.qqgame\.mic/', window):
        raise RuntimeError('游戏未处于前台，未点击疾行令提示')
    adb('shell', 'input', 'tap', str(prompt['x']), str(prompt['y']), timeout=3)
