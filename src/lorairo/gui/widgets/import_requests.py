"""取り込みダイアログの戻り値 (#1680)。

ダイアログは選んだ作業ごとに別の型を返す。``DatasetController`` は型で経路を分ける。
"""

from dataclasses import dataclass, field
from pathlib import Path

from ...services.dataset_import_service import FolderOverride


@dataclass(frozen=True)
class PairImportRequest:
    """「画像とテキスト」の取り込み要求。

    Attributes:
        directory: 取り込むフォルダ。
        all_image_tags: 直下・サブフォルダを問わず全画像に付けるタグ。
        folder_tags: サブフォルダ (directory からの相対パス) → 追加で付けるタグ。
            タグを入れたサブフォルダだけを含む。
    """

    directory: Path
    all_image_tags: tuple[str, ...] = ()
    folder_tags: dict[Path, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class KohyaImportRequest:
    """「学習に使ったデータセット」の取り込み要求。

    Attributes:
        directory: `<数字>_<名前>` フォルダを含むフォルダ。
        dataset_name: データセット名。
        version_name: 版名。空なら service が候補を作る。
        config_files: 版に学習設定として保存する設定 JSON。
        folder_overrides: フォルダごとの確定値 (取捨・繰り返し回数・フォルダのトリガーワード)。
            フォルダ表が directory のものでない場合は None (走査結果のまま取り込む)。
        parent_version_id: 親の版 ID。指定しなければ None。
    """

    directory: Path
    dataset_name: str
    version_name: str = ""
    config_files: tuple[Path, ...] = ()
    folder_overrides: tuple[FolderOverride, ...] | None = None
    parent_version_id: int | None = None


ImportRequest = PairImportRequest | KohyaImportRequest
