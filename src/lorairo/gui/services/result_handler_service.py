"""結果処理サービス

Worker/Service実行結果の処理とUI通知を担当。
MainWindowの結果ハンドラメソッドから抽出（Phase 2.4 Stage 2）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from loguru import logger
from PySide6.QtWidgets import QStatusBar, QWidget

from ..message_box import show_critical, show_information, show_warning

if TYPE_CHECKING:
    from ...services.dataset_import_service import DatasetImportResult
    from ..widgets.registration_summary_widget import RegistrationSummaryWidget

IMPORT_DONE_MESSAGE = "取り込みが完了しました（検索タブで一覧を確認・ステージングできます）"
IMPORT_ERROR_TITLE = "取り込みエラー"


def registration_status_message(result: object) -> str:
    """登録終了時のステータスバー文言を返す。中断時は完了と案内しない (#1621)。

    Args:
        result: 登録ワーカーの結果 (``DatabaseRegistrationResult`` 以外は完了扱い)。

    Returns:
        ステータスバーへ表示する文言。
    """
    from ..workers.registration_worker import DatabaseRegistrationResult

    if isinstance(result, DatabaseRegistrationResult) and result.cancelled:
        processed = (
            result.registered_count + result.variant_count + result.skipped_count + result.error_count
        )
        return (
            f"画像の登録を中断しました（{processed}/{result.total_count} 件処理済み。"
            "同じフォルダを再登録すると残りを登録できます）"
        )
    return IMPORT_DONE_MESSAGE


class ResultHandlerService:
    """結果処理サービス

    Worker/Serviceの実行結果を処理し、UIに通知する責務を担当。
    MainWindowから分離し、結果処理ロジックを集約。


    """

    def __init__(self, parent: QWidget | None = None):
        """初期化

        Args:
            parent: 親ウィジェット（QMessageBox用、Noneも可）
        """
        self.parent = parent

    def handle_batch_registration_finished(
        self,
        result: Any,
        status_bar: Any | None = None,
        summary_widget: Any | None = None,
    ) -> None:
        """バッチ登録完了処理

        Args:
            result: バッチ登録結果（DatabaseRegistrationResult）
            status_bar: ステータスバー（showMessage()メソッドを持つ）
            summary_widget: 登録完了サマリパネル（show_result() を持つ）。
                指定時はパネルへ委譲し、statusBar の 5 秒フラッシュは出さない
                (Wireframes v11 Frame 1: パネルが statusBar 表示を置換)。
        """
        logger.info(f"バッチ登録完了: result={type(result)}")

        # 進捗は常設の進捗部品側で worker 終端時に消える (ADR 0108)。
        # ここで clearMessage すると同時に出ている結果通知まで消すため呼ばない。

        try:
            # Extract results from DatabaseRegistrationResult
            if hasattr(result, "registered_count"):
                registered = result.registered_count
                # #633: variant (別版登録) を統計に追加。旧 result との後方互換で getattr。
                variant = getattr(result, "variant_count", 0)
                skipped = result.skipped_count
                errors = result.error_count

                # 登録完了サマリパネルがあればそちらへ委譲（statusBar フラッシュは出さない）
                if summary_widget is not None:
                    summary_widget.show_result(result)
                else:
                    processing_time = result.total_processing_time
                    # 非ブロッキング通知でUIクラッシュを防止
                    status_msg = (
                        f"バッチ登録完了: 登録={registered}件, 別版={variant}件, "
                        f"スキップ={skipped}件, エラー={errors}件, 処理時間={processing_time:.1f}秒"
                    )
                    if status_bar:
                        status_bar.showMessage(status_msg, 8000)  # 8秒表示
                logger.info(
                    f"バッチ登録統計: 登録={registered}, 別版={variant}, "
                    f"スキップ={skipped}, エラー={errors}"
                )

            else:
                # Fallback for unexpected result format
                logger.warning(f"Unexpected batch registration result format: {result}")
                # 非ブロッキング通知でUIクラッシュを防止
                if status_bar:
                    status_bar.showMessage("バッチ登録完了（詳細情報取得不可）", 5000)

        except Exception as e:
            # Proper error logging instead of silent failure
            logger.opt(exception=True).error(f"バッチ登録完了処理中にエラー: {e}")
            # 非ブロッキング通知でUIクラッシュを防止
            if status_bar:
                status_bar.showMessage(f"バッチ登録完了（結果表示エラー: {str(e)[:50]}）", 5000)

    def handle_dataset_import_finished(
        self,
        result: DatasetImportResult,
        dataset_name: str,
        status_bar: QStatusBar | None = None,
        summary_widget: RegistrationSummaryWidget | None = None,
    ) -> None:
        """学習データセットの取り込み完了処理 (#1680)。

        画像とテキストの取り込みと同じく、結果はサマリー欄に出し、ステータスバーには完了を知らせる
        (ポップアップは出さない)。

        Args:
            result: 取り込み結果。
            dataset_name: 表示するデータセット名。
            status_bar: ステータスバー。
            summary_widget: 登録完了サマリパネル。
        """
        logger.info(
            f"学習データセットの取り込み完了: dataset={dataset_name}, version_id={result.version_id}, "
            f"画像={result.image_count}, skip={result.skipped_images}"
        )
        if summary_widget is not None:
            summary_widget.show_dataset_import_result(result, dataset_name)
        if status_bar is not None:
            status_bar.showMessage(IMPORT_DONE_MESSAGE, 8000)

    def handle_import_error(self, title: str, error_message: str) -> None:
        """取り込みの失敗を 2 経路で同じ形のダイアログにして知らせる (#1680)。

        Args:
            title: ダイアログの題。
            error_message: 失敗の詳細。
        """
        logger.error(f"取り込みに失敗: {error_message}")
        show_critical(self.parent, title, "取り込みに失敗しました。", detail=error_message)

    def handle_batch_annotation_finished(self, result: Any, status_bar: Any | None = None) -> None:
        """バッチアノテーション完了処理

        Args:
            result: バッチアノテーション結果（BatchAnnotationResult）
            status_bar: ステータスバー（showMessage()メソッドを持つ）
        """
        try:
            # BatchAnnotationResult属性にアクセス
            total = getattr(result, "total_images", 0)
            successful = getattr(result, "successful_annotations", 0)
            failed = getattr(result, "failed_annotations", 0)
            success_rate = getattr(result, "success_rate", 0.0)
            summary = getattr(result, "summary", "バッチ処理完了")

            logger.info(f"バッチアノテーション完了: {summary}")

            # ステータスバー表示（成功率を含む）
            status_msg = f"完了: {successful}件成功, {failed}件失敗 (成功率: {success_rate:.1f}%)"
            if status_bar:
                status_bar.showMessage(status_msg, 10000)

            # 成功時の通知（完了メッセージ）
            if self.parent:
                if failed == 0:
                    # 全て成功
                    show_information(
                        self.parent,
                        "アノテーション完了",
                        f"アノテーション処理が正常に完了しました。\n\n"
                        f"処理画像数: {total}件\n"
                        f"成功: {successful}件",
                    )
                else:
                    # 一部失敗
                    show_warning(
                        self.parent,
                        "アノテーション完了（一部エラー）",
                        f"アノテーション処理が完了しましたが、一部にエラーがありました。\n\n"
                        f"処理画像数: {total}件\n"
                        f"成功: {successful}件\n"
                        f"失敗: {failed}件\n"
                        f"成功率: {success_rate:.1f}%\n\n"
                        "詳細はログを確認してください。",
                    )

        except Exception as e:
            logger.opt(exception=True).error(f"バッチ完了ハンドラエラー: {e}")
            if self.parent:
                show_critical(self.parent, "処理エラー", f"結果処理中にエラーが発生しました:\n{e}")

    def handle_annotation_error(self, error_msg: str, status_bar: Any | None = None) -> None:
        """アノテーションエラー処理

        Args:
            error_msg: エラーメッセージ
            status_bar: ステータスバー（showMessage()メソッドを持つ）
        """
        try:
            logger.error(f"アノテーションエラー: {error_msg}")
            if status_bar:
                status_bar.showMessage(f"エラー: {error_msg}", 8000)

            # ユーザーへの詳細エラー通知
            if self.parent:
                show_warning(
                    self.parent,
                    "アノテーション処理エラー",
                    f"アノテーション処理中にエラーが発生しました:\n\n{error_msg}\n\n"
                    "APIキーの設定やネットワーク接続を確認してください。",
                )

        except Exception as e:
            logger.opt(exception=True).error(f"エラーハンドラで予期しない例外: {e}")

    def handle_model_sync_completed(self, sync_result: Any, status_bar: Any | None = None) -> None:
        """モデル同期完了処理

        Args:
            sync_result: モデル同期結果
            status_bar: ステータスバー（showMessage()メソッドを持つ）
        """
        try:
            logger.info(f"モデル同期完了: {sync_result}")

            # 同期成功通知
            if hasattr(sync_result, "success") and sync_result.success:
                summary = getattr(sync_result, "summary", "モデル同期完了")
                if status_bar:
                    status_bar.showMessage(f"モデル同期完了: {summary}", 5000)
            else:
                # 同期失敗
                errors = getattr(sync_result, "errors", [])
                error_msg = ", ".join(errors) if errors else "不明なエラー"
                if status_bar:
                    status_bar.showMessage(f"モデル同期エラー: {error_msg}", 8000)
                logger.error(f"モデル同期エラー: {error_msg}")

        except Exception as e:
            logger.opt(exception=True).error(f"モデル同期完了ハンドラエラー: {e}")
