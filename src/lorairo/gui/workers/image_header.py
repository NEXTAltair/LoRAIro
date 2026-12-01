"""worker スレッドから画像の元サイズを読むためのヘルパー (#1714)。"""

from pathlib import Path

from PIL import Image
from PySide6.QtCore import QSize

from ...utils.log import logger


def read_image_size(path: Path | str) -> QSize:
    """画像ヘッダから元の解像度を読む。

    ``QImageReader.size()`` は PySide6 のバインディングが GIL を解放しないまま
    C++ 側でファイルを開いてヘッダを読む (typesystem で ``allow-thread="yes"`` が付くのは
    ``read()`` だけ)。worker スレッドで呼ぶと、ファイルの読み込みが遅い間は GUI スレッドの
    Python まで止まる。Pillow はファイルを Python の ``open`` / ``read`` で読み、I/O 待ちの間は
    GIL を解放するので、サイズの取得は Pillow で行い、縮小デコード自体は ``QImageReader`` の
    ``setScaledSize`` + ``read()`` に任せる。

    返すサイズは EXIF の向きを反映する前の値で、``QImageReader.size()`` と同じ。

    Args:
        path: 画像ファイルのパス。

    Returns:
        画像の元サイズ。Pillow が読めない形式や壊れたファイルでは無効な ``QSize()``。
    """
    try:
        with Image.open(path) as image:
            width, height = image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        # 縮小デコードを諦めるだけで、呼び出し側は全体を読んでから縮小する
        logger.trace(f"画像ヘッダからサイズを読めない: {path}: {e}")
        return QSize()
    return QSize(width, height)
