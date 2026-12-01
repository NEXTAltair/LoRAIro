"""サムネイル系 worker の画像 I/O が GIL を握ったままブロックしないことのテスト (#1714)。

FIFO (名前付きパイプ) を画像パスとして渡すと、書き手が現れるまでファイルの open が止まる。
worker スレッドの読み込みが GIL を握ったまま止まると、メインスレッドは Python を 1 行も
実行できない。その状態は pytest の timeout (thread 方式) も GIL を取れずに発動しないため、
読み込み経路は子プロセスで実行し、親から ``subprocess.run(timeout=...)`` で打ち切る。
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO が使えない OS")

_CHILD_TIMEOUT_SEC = 30

# 子プロセスで実行するスクリプト。{setup} (import と準備) はメインスレッドで済ませ、
# {call} (FIFO を読む呼び出し) だけを worker スレッドで実行する。
_CHILD_TEMPLATE = """
import errno
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock

from PySide6.QtCore import QSize
from PySide6.QtGui import QImage

png_dir = tempfile.mkdtemp()
png_path = os.path.join(png_dir, "src.png")
src = QImage(64, 32, QImage.Format.Format_RGB32)
src.fill(0xFF0000)
assert src.save(png_path)
png_bytes = Path(png_path).read_bytes()

fifo = Path(tempfile.mkdtemp()) / "image.png"
os.mkfifo(fifo)

result = {{}}
{setup}


def target():
{call}


thread = threading.Thread(target=target, daemon=True)
thread.start()

# worker が FIFO の open で止まっている間に、メインスレッドが Python を実行できるか
time.sleep(0.3)
counter = 0
deadline = time.perf_counter() + 0.3
while time.perf_counter() < deadline:
    counter += 1
print(f"MAIN_ALIVE {{counter}}", flush=True)

# 読み手が現れるたびに PNG を書き込み、worker を最後まで進める
deadline = time.monotonic() + 10
while thread.is_alive() and time.monotonic() < deadline:
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        if e.errno != errno.ENXIO:
            raise
        time.sleep(0.01)
        continue
    try:
        os.write(fd, png_bytes)
    finally:
        os.close(fd)
    time.sleep(0.05)
thread.join(1)
print(f"WORKER_DONE {{not thread.is_alive()}}", flush=True)
os._exit(0)
"""

_EXPLICIT_LOAD_IMAGE = (
    "from lorairo.gui.workers.explicit_thumbnail_worker import ExplicitThumbnailWorker",
    'result["image"] = ExplicitThumbnailWorker.load_image((fifo, 128, 128))',
)

_THUMBNAIL_SETUP = (
    "from lorairo.gui.workers.thumbnail_worker import ThumbnailWorker\n"
    "worker = ThumbnailWorker(Mock(), QSize(128, 128), Mock())"
)
_THUMBNAIL_DECODE = (_THUMBNAIL_SETUP, 'result["image"] = worker._decode_thumbnail(fifo)')
_THUMBNAIL_SIZE_CHECK = (_THUMBNAIL_SETUP, 'result["smaller"] = worker._is_image_smaller_than_target(fifo)')

# FIFO は Path.is_file() が False なので、入口の存在確認だけ通す
_COMPARISON_PREVIEW = (
    "from lorairo.gui.workers.image_comparison_worker import decode_preview_image\n"
    "Path.is_file = lambda self: True",
    'result["image"] = decode_preview_image(fifo, 128)',
)


def _run_child(setup: str, call: str) -> subprocess.CompletedProcess[str]:
    script = _CHILD_TEMPLATE.format(setup=setup, call=textwrap.indent(call, "    "))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    return subprocess.run(  # 子プロセスは固定スクリプトを現在のインタプリタで実行するだけ
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SEC,
        env=env,
        cwd=Path(__file__).parent,
        check=False,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_EXPLICIT_LOAD_IMAGE, id="explicit_thumbnail_load_image"),
        pytest.param(_THUMBNAIL_DECODE, id="thumbnail_worker_decode"),
        pytest.param(_THUMBNAIL_SIZE_CHECK, id="thumbnail_worker_size_check"),
        pytest.param(_COMPARISON_PREVIEW, id="image_comparison_preview"),
    ],
)
def test_blocked_image_read_does_not_hold_gil(call: tuple[str, str]) -> None:
    """FIFO で読み込みを止めても、メインスレッドが Python を実行し続けられる。"""
    try:
        completed = _run_child(*call)
    except subprocess.TimeoutExpired as e:
        pytest.fail(
            "worker スレッドの画像読み込みが GIL を握ったまま止まり、"
            f"メインスレッドが {_CHILD_TIMEOUT_SEC} 秒間進まなかった: stdout={e.stdout!r}"
        )
    assert completed.returncode == 0, completed.stderr
    assert "MAIN_ALIVE" in completed.stdout, completed.stderr
    assert "WORKER_DONE True" in completed.stdout, completed.stdout + completed.stderr
