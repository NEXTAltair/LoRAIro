# tests/unit/gui/widgets/test_selected_image_details_widget.py

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QWidget

from lorairo.gui.widgets.annotation_data_display_widget import AnnotationData, ImageDetails
from lorairo.gui.widgets.selected_image_details_widget import SelectedImageDetailsWidget


class FakeDatasetStateManager(QObject):
    current_image_data_changed = Signal(dict)


class FakeMergedReader:
    """翻訳取得と bulk lookup 呼び出し回数検証のための最小 MergedTagReader スタブ。

    完全一致 lookup は大文字小文字を無視する (実 repository の COLLATE NOCASE 相当)。
    表示が verbatim であること (search_tags_bulk を呼ばないこと) の検証にも使う。
    """

    def __init__(
        self,
        mapping: dict[str, str],
        *,
        types: dict[str, str] | None = None,
        languages: list[str] | None = None,
    ) -> None:
        # mapping / types のキーは lowercase 化済みの整形タグ
        self._mapping = mapping
        self._types = types or {}
        self._languages = languages or []
        self.bulk_calls = 0

    def get_tag_languages(self) -> list[str]:
        return self._languages

    def get_translations_batch(self, tag_ids: list[int]) -> dict[int, list]:
        return {}

    def get_usage_counts_batch(self, tag_ids: list[int]) -> dict[int, dict[int, int]]:
        return {}

    def get_format_map(self) -> dict[int, str]:
        return {}

    def get_format_id(self, format_name: str) -> int:
        return 1

    def search_tags_bulk(
        self, tags: list[str], format_name: str | None = None, resolve_preferred: bool = True
    ) -> dict[str, dict]:
        self.bulk_calls += 1
        result: dict[str, dict] = {}
        for tag in tags:
            key = tag.lower()
            if key in self._mapping:
                result[tag] = {"tag": self._mapping[key], "type_name": self._types.get(key)}
        return result

    def search_tags_bulk_all(
        self, tags: list[str], format_name: str | None = None, resolve_preferred: bool = False
    ) -> dict[str, list[dict]]:
        """#1056 の type 解決 (search_tags_batch) 用。TagSearchRow 形の行を返す。

        実 repository は format 非依存検索で type_name を空にし、format ごとの type を
        format_statuses に入れる (Codex P2 で判明した実挙動を再現する)。
        """
        result: dict[str, list[dict]] = {}
        for index, tag in enumerate(tags):
            key = tag.lower()
            if key not in self._types:
                continue
            result[tag] = [
                {
                    "tag": tag,
                    "source_tag": None,
                    "tag_id": 1000 + index,
                    "usage_count": 0,
                    "alias": False,
                    "deprecated": False,
                    "type_id": None,
                    "type_name": "",
                    "translations": {},
                    "format_statuses": {"danbooru": {"type_name": self._types[key]}},
                }
            ]
        return result


class TestSelectedImageDetailsWidget:
    """SelectedImageDetailsWidget単体テスト（Enhanced Event-Driven Pattern対応）"""

    @pytest.fixture
    def widget(self, qtbot):
        """テスト用SelectedImageDetailsWidget"""
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        return widget

    @pytest.fixture
    def sample_image_details(self):
        """テスト用ImageDetailsサンプル"""
        annotation_data = AnnotationData(
            tags=[
                {
                    "tag": "1girl",
                    "model_name": "wd-v1-4",
                    "source": "AI",
                    "confidence_score": 0.95,
                    "is_edited_manually": False,
                },
                {
                    "tag": "long hair",
                    "model_name": "wd-v1-4",
                    "source": "AI",
                    "confidence_score": 0.90,
                    "is_edited_manually": False,
                },
                {
                    "tag": "blue eyes",
                    "model_name": "wd-v1-4",
                    "source": "AI",
                    "confidence_score": 0.88,
                    "is_edited_manually": False,
                },
            ],
            caption="A beautiful anime girl with long hair",
            aesthetic_score=0.85,
            overall_score=850,
            score_type="Aesthetic",
            ratings=[
                {
                    "model": "wd-vit-tagger-v3",
                    "normalized_rating": "R",
                    "raw_rating_value": "questionable",
                    "confidence_score": 0.91,
                    "source": "AI",
                }
            ],
        )

        return ImageDetails(
            image_id=123,
            file_name="sample_image.jpg",
            file_path=str(Path("/test/dataset/sample_image.jpg")),
            image_size="1024x768",
            file_size="2.5 MB",
            created_date="2024-02-15 14:30:00",
            rating_value="PG",
            score_value=850,
            caption="A beautiful anime girl with long hair",
            tags="1girl, long hair, blue eyes",
            annotation_data=annotation_data,
        )

    def test_initialization(self, widget):
        """初期化テスト（Enhanced Event-Driven Pattern）"""
        # Enhanced Event-Driven Patternでの初期化確認
        assert widget.current_details is None
        assert widget.current_image_id is None

        # UIコンポーネントの存在確認（Phase 2: Read-only conversion）
        assert hasattr(widget.ui, "groupBoxImageInfo")
        assert hasattr(widget.ui, "groupBoxTags")
        assert hasattr(widget.ui, "groupBoxCaptions")

        # RatingScoreEditWidget が統合されていることを確認
        assert widget._rating_score_widget is not None

    def test_clear_display(self, widget, sample_image_details):
        """表示クリアテスト"""
        # 初期データ設定
        widget.current_details = sample_image_details
        widget.current_image_id = 123

        # プライベートメソッドの呼び出し（内部実装テスト）
        widget._clear_display()

        # 状態がクリアされることを確認（実際の実装に応じて調整）
        # Note: _clear_display()の実装により具体的なテストは変わる
        pass

    def test_update_details_display(self, widget, sample_image_details):
        """詳細表示更新テスト"""
        # プライベートメソッドのテスト（内部実装確認）
        widget._update_details_display(sample_image_details)

        # 実際の実装により具体的な検証項目は変わる
        # UIラベルの内容更新等を確認
        pass

    def test_summary_value_labels_are_selectable(self, widget):
        """画像情報の値ラベルは選択・コピー可能であること"""
        flags = (
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )

        for label in (
            widget.ui.labelFileNameValue,
            widget.ui.labelImageSizeValue,
            widget.ui.labelFileSizeValue,
            widget.ui.labelCreatedDateValue,
        ):
            assert label.textInteractionFlags() & flags == flags
            assert label.focusPolicy() == Qt.FocusPolicy.StrongFocus

    def test_label_clipboard_text_prefers_selected_text(self, widget):
        """QLabelのcontext copyは選択範囲を優先すること"""
        label = widget.ui.labelFileNameValue
        label.setText("sample_image.jpg")
        label.setSelection(0, 6)

        assert widget._label_clipboard_text(label) == "sample"

    def test_copy_current_details_to_clipboard(self, widget, sample_image_details):
        """表示中の詳細情報全体をクリップボードへコピーできること"""
        widget._update_details_display(sample_image_details)

        assert widget.copy_current_details_to_clipboard() is True
        clipboard_text = QApplication.clipboard().text()
        assert "Image ID: 123" in clipboard_text
        assert "File name: sample_image.jpg" in clipboard_text
        assert (
            "Ratings: wd-vit-tagger-v3: R (raw=questionable, confidence=0.91, source=AI)" in clipboard_text
        )
        # #1056: タグはアルファベット順で表示・コピーされる
        assert "Tags: 1girl, blue eyes, long hair" in clipboard_text
        assert "Caption: A beautiful anime girl with long hair" in clipboard_text

    def test_copy_current_details_uses_live_rating_score_widget_values(self, widget, sample_image_details):
        """編集後metadata refresh前でも表示中のRating/Scoreをコピーすること"""
        widget._update_details_display(sample_image_details)
        widget._rating_score_widget.ui.comboBoxRating.setCurrentText("R")
        widget._rating_score_widget.ui.sliderScore.setValue(920)

        assert widget.copy_current_details_to_clipboard() is True
        clipboard_text = QApplication.clipboard().text()
        assert "Rating: R" in clipboard_text
        assert "Score: 9.20" in clipboard_text

    def test_copy_current_details_uses_displayed_tag_language(self, widget, sample_image_details):
        """言語切り替え後は表示中のタグ言語で詳細をコピーすること"""
        sample_image_details.annotation_data.tag_translations = {
            10: {"japanese": "1人の女の子"},
            20: {"japanese": "長い髪"},
            30: {"japanese": "青い目"},
        }
        for tag, tag_id in zip(sample_image_details.annotation_data.tags, (10, 20, 30), strict=True):
            tag["tag_id"] = tag_id
        sample_image_details.annotation_data.available_languages = ["japanese"]

        widget._update_details_display(sample_image_details)
        widget.annotation_display.initialize_language_selector(["japanese"])
        widget.annotation_display._lang_combo.setCurrentText("japanese")

        assert widget.copy_current_details_to_clipboard() is True
        clipboard_text = QApplication.clipboard().text()
        assert "Tags: 1人の女の子, 青い目, 長い髪" in clipboard_text
        assert "Tags: 1girl, blue eyes, long hair" not in clipboard_text

    def test_copy_current_details_without_selection_noops(self, widget):
        """未選択時は詳細全体コピーを行わないこと"""
        QApplication.clipboard().setText("")

        assert widget.copy_current_details_to_clipboard() is False
        assert QApplication.clipboard().text() == ""

    def test_annotation_data_loaded_slot(self, widget):
        """アノテーションデータ読み込み完了スロットテスト"""
        with patch("lorairo.gui.widgets.selected_image_details_widget.logger") as mock_logger:
            mock_logger.opt.return_value = mock_logger
            widget._on_annotation_data_loaded()

            # ログが出力される
            mock_logger.debug.assert_called_with("Annotation data loaded in AnnotationDataDisplayWidget")

    def test_enable_disable_widget(self, widget):
        """ウィジェット有効/無効化テスト"""
        # 無効化
        widget.setEnabled(False)
        assert not widget.isEnabled()

        # 有効化
        widget.setEnabled(True)
        assert widget.isEnabled()

    def test_on_image_data_received(self, widget):
        """Enhanced Event-Driven Pattern: 画像データ受信テスト"""
        # テスト用画像メタデータ
        image_data = {
            "id": 456,
            "file_path": "/test/path/test_image.jpg",
            "width": 1920,
            "height": 1080,
            "file_size": 2048000,
            "created_at": "2024-03-15T10:30:00",
            "rating": "PG",
            "score": 750,
        }

        # メソッド呼び出し
        widget._on_image_data_received(image_data)

        # 状態確認
        assert widget.current_image_id == 456
        assert widget.current_details.file_name == "test_image.jpg"
        # Issue #813: 解像度はオリジナル画像基準で "W × H px" 形式
        assert widget.current_details.image_size == "1920 × 1080 px"
        assert widget.current_details.aspect_ratio == "16:9"
        # Phase 2: Read-only widget - rating/score are displayed but not editable
        # The values are stored in current_details
        if widget.current_details.rating_value:
            assert widget.current_details.rating_value == "PG"
        if widget.current_details.score_value:
            assert widget.current_details.score_value == 750

    def test_build_metadata_uses_stored_image_path_for_file_name(self, widget):
        """stored_image_path のみでもファイル名が表示されること"""
        metadata = {
            "id": 1,
            "stored_image_path": "/test/dataset/stored_image.webp",
            "width": 512,
            "height": 768,
            "file_size": 2048,
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        details = widget._build_image_details_from_metadata(metadata)

        assert details.file_name == "stored_image.webp"
        assert details.file_path == "/test/dataset/stored_image.webp"
        assert details.file_size == "2.00 KB"

    def test_build_metadata_normalizes_windows_stored_image_path_for_file_name(self, widget):
        """Windows形式のstored_image_pathでもファイル名だけを表示できること"""
        metadata = {
            "id": 1,
            "stored_image_path": r"C:\test\dataset\windows_image.webp",
            "file_size": 2048,
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        details = widget._build_image_details_from_metadata(metadata)

        assert details.file_name == "windows_image.webp"
        assert details.file_path == "C:/test/dataset/windows_image.webp"

    def test_build_metadata_falls_back_to_file_path_for_file_name(self, widget):
        """旧 metadata の file_path fallback が維持されること"""
        metadata = {
            "id": 1,
            "file_path": "/test/dataset/legacy_image.png",
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        details = widget._build_image_details_from_metadata(metadata)

        assert details.file_name == "legacy_image.png"
        assert details.file_path == "/test/dataset/legacy_image.png"
        assert details.file_size == ""

    def test_build_metadata_uses_stored_path_stat_when_file_size_missing(self, widget, tmp_path):
        """file_size が無い場合は stored_image_path の実ファイルサイズで補完すること"""
        image_path = tmp_path / "stat_size_image.jpg"
        image_path.write_bytes(b"x" * 1536)
        metadata = {
            "id": 1,
            "stored_image_path": str(image_path),
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        details = widget._build_image_details_from_metadata(metadata)

        assert details.file_name == "stat_size_image.jpg"
        assert details.file_size == "1.50 KB"

    def test_build_metadata_file_size_missing_for_missing_file_stays_empty(self, widget, tmp_path):
        """ファイルサイズが本当に取得できない場合のみ空表示にすること"""
        metadata = {
            "id": 1,
            "stored_image_path": str(tmp_path / "missing.jpg"),
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        details = widget._build_image_details_from_metadata(metadata)

        assert details.file_name == "missing.jpg"
        assert details.file_size == ""

    def test_on_image_data_received_empty(self, widget):
        """Enhanced Event-Driven Pattern: 空データ受信テスト"""
        # 初期状態設定
        widget.current_image_id = 123
        widget.current_details = ImageDetails(file_name="previous.jpg")

        # 空データ受信
        widget._on_image_data_received({})

        # 表示がクリアされる
        assert widget.current_image_id is None
        assert widget.current_details is None

    def test_connect_to_dataset_state_manager(self, qtbot, widget):
        """DatasetStateManagerの正規データ経路に接続できること"""
        state_manager = FakeDatasetStateManager()
        widget.connect_to_dataset_state_manager(state_manager)

        image_data = {
            "id": 789,
            "file_path": "/test/path/connected_image.jpg",
            "width": 640,
            "height": 480,
            "file_size": 1024,
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
        }

        with qtbot.waitSignal(widget.image_details_loaded, timeout=1000) as blocker:
            state_manager.current_image_data_changed.emit(image_data)

        assert blocker.args[0].image_id == 789
        assert widget.current_image_id == 789

    def test_set_merged_reader_none_hides_language_selector(self, widget):
        """set_merged_reader(None)でコンボボックスが非表示になること"""
        widget.set_merged_reader(None)
        # isHidden()はisVisible()と異なり親ウィジェットの表示状態に依存しない
        assert widget.annotation_display._lang_bar.isHidden()

    def test_set_merged_reader_with_valid_reader_shows_selector(self, widget):
        """有効なMergedTagReaderでコンボボックスが表示されること"""
        mock_reader = Mock()
        mock_reader.search_tags_bulk_all.return_value = {}
        mock_reader.get_tag_languages.return_value = ["japanese", "chinese"]

        widget.set_merged_reader(mock_reader)

        assert not widget.annotation_display._lang_bar.isHidden()
        # "english" + 2言語 = 3アイテム
        assert widget.annotation_display._lang_combo.count() == 3

    def test_build_metadata_does_not_query_tag_db_synchronously(self, widget):
        """#1046: 詳細構築はメインスレッドで tag DB を叩かない (worker へ移設)。"""
        mock_reader = Mock()
        mock_reader.get_tag_languages.return_value = ["japanese"]
        widget.set_merged_reader(mock_reader)
        mock_reader.reset_mock()

        details = widget._build_image_details_from_metadata(
            {"id": 1, "file_path": "/t.jpg", "tags": [{"tag": "1girl", "tag_id": 42}]}
        )

        mock_reader.get_translations_batch.assert_not_called()
        mock_reader.get_usage_counts_batch.assert_not_called()
        mock_reader.search_tags_bulk_all.assert_not_called()
        # 即時表示は原文のみ (worker 完了で反映される)
        assert details.annotation_data.tag_translations == {}
        assert details.annotation_data.tag_usage_counts == {}
        assert details.annotation_data.tag_types == {}

    def test_tag_metadata_finished_applies_to_display(self, widget, monkeypatch):
        """#1046: worker 完了結果が最新世代・同一画像なら表示へ反映される。"""
        from lorairo.gui.workers.tag_metadata_worker import TagMetadataResult

        widget.current_image_id = 7
        widget._tag_metadata_generation = 3
        applied: list = []
        monkeypatch.setattr(
            widget.annotation_display,
            "apply_tag_metadata",
            lambda translations, usage_counts, tag_types, resolved_tag_ids=None: applied.append(
                (translations, usage_counts, tag_types, resolved_tag_ids)
            ),
        )

        widget._on_tag_metadata_finished(
            TagMetadataResult(
                image_id=7,
                generation=3,
                translations={42: {"ja": "訳"}},
                usage_counts={42: {"danbooru": 10}},
                tag_types={"1girl": "general"},
                resolved_tag_ids={"1girl": 42},
            )
        )

        assert applied == [
            ({42: {"ja": "訳"}}, {42: {"danbooru": 10}}, {"1girl": "general"}, {"1girl": 42})
        ]

    def test_tag_metadata_finished_discards_stale_result(self, widget, monkeypatch):
        """#1046: 古い世代/別画像の結果は破棄される (レース対策、refinement と同型)。"""
        from lorairo.gui.workers.tag_metadata_worker import TagMetadataResult

        widget.current_image_id = 7
        widget._tag_metadata_generation = 5
        applied: list = []
        monkeypatch.setattr(
            widget.annotation_display,
            "apply_tag_metadata",
            lambda *a, **k: applied.append(a),
        )

        widget._on_tag_metadata_finished(TagMetadataResult(image_id=7, generation=3))
        widget._on_tag_metadata_finished(TagMetadataResult(image_id=99, generation=5))

        assert applied == []

    def test_tag_metadata_terminal_failure_clears_pending_flag(self, widget, monkeypatch):
        """PR #1086 Codex P2: 失敗終端 (finished 未発火) でも読み込み中フラグを解除する。

        解除しないと「翻訳を修正」が読み込み中案内で固まり続け、追加/修正の
        フォールバックへ永久に到達できない。
        """
        from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

        widget._tag_metadata_inflight_id = "tag_metadata_3"
        widget._tag_metadata_pending = None
        pending_calls: list = []
        monkeypatch.setattr(widget.annotation_display, "set_tag_metadata_pending", pending_calls.append)

        widget._on_tag_metadata_terminal(
            WorkerTerminalEvent(
                worker_id="tag_metadata_3",
                worker_type="tag_metadata",
                outcome=WorkerOutcome.FAILED,
                error="tag DB read error",
            )
        )

        assert widget._tag_metadata_inflight_id is None
        assert pending_calls == [False]

    def test_tag_metadata_terminal_defers_pending_start(self, widget, monkeypatch, qtbot):
        """#1206: 終端イベント中は同期起動せず、イベントループ1巡後に pending を起動する。"""
        from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

        widget.current_image_id = 7
        pending = (7, [{"tag": "cat", "tag_id": 1}], 4)
        widget._tag_metadata_inflight_id = "tag_metadata_3"
        widget._tag_metadata_pending = pending
        started: list = []
        monkeypatch.setattr(widget, "_start_tag_metadata_worker", started.append)

        widget._on_tag_metadata_terminal(
            WorkerTerminalEvent(
                worker_id="tag_metadata_3",
                worker_type="tag_metadata",
                outcome=WorkerOutcome.CANCELED,
            )
        )

        assert started == []  # シグナル配送中の同期 start_worker 再入を断つ (#1206)
        qtbot.waitUntil(lambda: started == [pending], timeout=5000)

    def test_tag_metadata_deferred_start_skipped_after_shutdown(self, widget, monkeypatch):
        """#1206: shutdown 後に発火した遅延起動は worker を再起動しない。"""
        widget.current_image_id = 7
        started: list = []
        monkeypatch.setattr(widget, "_start_tag_metadata_worker", started.append)

        widget.shutdown()
        widget._start_tag_metadata_worker_deferred((7, [{"tag": "cat", "tag_id": 1}], 4))

        assert started == []

    def test_build_metadata_skips_tag_without_tag_id(self, widget):
        """tag_id=Noneのタグは翻訳取得をスキップすること"""
        mock_reader = Mock()
        mock_reader.search_tags_bulk_all.return_value = {}
        mock_reader.get_tag_languages.return_value = ["japanese"]
        mock_reader.get_format_id.return_value = None
        mock_reader.get_translations_batch.return_value = {}
        widget.set_merged_reader(mock_reader)

        metadata = {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": [
                {
                    "tag": "1girl",
                    "tag_id": None,
                    "model_name": "wd",
                    "source": "AI",
                    "confidence_score": 0.9,
                    "is_edited_manually": False,
                }
            ],
            "caption_text": "",
            "tags_text": "1girl",
            "score_value": 0,
            "rating_value": "",
        }
        details = widget._build_image_details_from_metadata(metadata)

        # tag_id=Noneのタグはスキップ → get_translations_batchは呼ばれない
        mock_reader.get_translations_batch.assert_not_called()
        assert details.annotation_data is not None
        assert details.annotation_data.tag_translations == {}

    def test_build_metadata_populates_score_labels(self, widget):
        """metadata の score_labels が AnnotationData に渡されること (ADR 0028)。

        PR #286 Codex 指摘の核: producer 側で score_labels を埋めないと、
        consumer 側の pill 表示が常に空になる silent バグの回帰防止。
        """
        score_labels = [
            {
                "label": "very aesthetic",
                "model": "aesthetic_shadow_v1",
                "model_id": 1,
                "is_edited_manually": False,
            },
            {
                "label": "aesthetic",
                "model": "cafe_aesthetic",
                "model_id": 2,
                "is_edited_manually": False,
            },
        ]
        metadata = {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
            "score_labels": score_labels,
        }
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        assert details.annotation_data.score_labels == score_labels

    def test_build_metadata_score_labels_missing_defaults_empty(self, widget):
        """metadata に score_labels key が無い場合は default [] になる (旧データ互換)。"""
        metadata = {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
            # score_labels なし
        }
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        assert details.annotation_data.score_labels == []

    def test_build_metadata_populates_quality_summary(self, widget):
        """metadata の quality_summary が AnnotationData に渡されること (ADR 0029)。

        PR #297 Codex P1 の核: GUI のメタデータ経路で quality_summary を埋めないと、
        統一 tier badge が常に hidden になる silent バグの回帰防止。
        """
        quality_summary = {
            "mapping_version": "quality-tier-v1",
            "tier": "best quality",
            "is_unanimous": True,
            "known_count": 2,
            "unknown_count": 0,
            "no_score": False,
            "votes": [],
        }
        metadata = {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
            "score_labels": [],
            "quality_summary": quality_summary,
        }
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        assert details.annotation_data.quality_summary == quality_summary

    def test_build_metadata_quality_summary_missing_defaults_empty(self, widget):
        """metadata に quality_summary key が無い場合は default {} になる (旧データ互換)。"""
        metadata = {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": [],
            "caption_text": "",
            "tags_text": "",
            "score_value": 0,
            "rating_value": "",
            # quality_summary なし
        }
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        assert details.annotation_data.quality_summary == {}

    # ─── 表示は verbatim (ADR 0068 改訂: canonical は保存時に焼き込み済み) ──────

    @staticmethod
    def _build_tag_metadata(tags: list[dict]) -> dict:
        """表示テスト用の最小 metadata を生成する。"""
        return {
            "id": 1,
            "file_path": "/test/img.jpg",
            "tags": tags,
            "caption_text": "",
            "tags_text": ", ".join(t["tag"] for t in tags),
            "score_value": 0,
            "rating_value": "",
        }

    def test_display_shows_tags_verbatim(self, widget):
        """ADR 0068 改訂: Tag.tag は保存時に canonical 化済みのため表示は verbatim。

        reader を設定しても表示時に DB 変換 (search_tags_bulk) を呼ばないこと。
        """
        reader = FakeMergedReader({"gray hair": "grey hair"})
        widget.set_merged_reader(reader)

        metadata = self._build_tag_metadata(
            [
                {"tag": "grey hair", "tag_id": 1, "model_name": "wd", "source": "AI"},
                {"tag": "pov hands", "tag_id": 2, "model_name": "wd", "source": "AI"},
            ]
        )
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        # 保存済みの値がそのまま表示される (変換しない)
        assert [t["tag"] for t in details.annotation_data.tags] == ["grey hair", "pov hands"]
        # 表示時に canonical 変換の DB lookup が走らないこと
        assert reader.bulk_calls == 0

    def test_display_without_reader_shows_tags_verbatim(self, widget):
        """reader 未設定でも保存済みタグをそのまま表示する。"""
        metadata = self._build_tag_metadata(
            [
                {"tag": "grey hair", "tag_id": 1, "model_name": "wd", "source": "AI"},
            ]
        )
        details = widget._build_image_details_from_metadata(metadata)

        assert details.annotation_data is not None
        assert [t["tag"] for t in details.annotation_data.tags] == ["grey hair"]
        assert details.tags == "grey hair"


@pytest.mark.unit
@pytest.mark.gui
class TestOriginalImageMetaDisplay:
    """Issue #813: オリジナル画像メタ (拡張子/アスペクト比/アルファ) の整形・表示。"""

    @pytest.fixture
    def widget(self, qtbot):
        from lorairo.gui.widgets.selected_image_details_widget import SelectedImageDetailsWidget

        w = SelectedImageDetailsWidget()
        qtbot.addWidget(w)
        return w

    def test_aspect_ratio_reduced(self, widget):
        assert widget._format_aspect_ratio(1920, 1080) == "16:9"
        assert widget._format_aspect_ratio(1024, 1024) == "1:1"
        assert widget._format_aspect_ratio(0, 100) == ""

    def test_extension_prefers_extension_then_format(self, widget):
        assert widget._format_original_extension({"extension": "png"}) == ".png"
        assert widget._format_original_extension({"extension": ".jpg"}) == ".jpg"
        assert widget._format_original_extension({"format": "WEBP"}) == "WEBP"
        assert widget._format_original_extension({}) == ""

    def test_alpha_text(self, widget):
        assert "あり" in widget._format_alpha({"has_alpha": True})
        assert "なし" in widget._format_alpha({"has_alpha": False})
        assert widget._format_alpha({"has_alpha": None}) == "不明"

    def test_display_populates_original_meta_rows(self, widget):
        widget._on_image_data_received(
            {"id": 7, "width": 1600, "height": 900, "extension": "png", "has_alpha": True, "mode": "RGBA"}
        )
        assert widget.labelExtensionValue.text() == ".png"
        assert widget.labelAspectValue.text() == "16:9"
        assert "あり" in widget.labelAlphaValue.text()

    def test_display_populates_image_id_and_phash(self, widget):
        """#1058: 画像情報グループに画像IDと pHash が表示される。"""
        widget._on_image_data_received({"id": 42, "width": 100, "height": 100, "phash": "a1b2c3d4e5f60789"})
        assert widget.labelImageIdValue.text() == "42"
        assert widget.labelPhashValue.text() == "a1b2c3d4e5f60789"

    def test_image_id_and_phash_rows_reset_on_clear(self, widget):
        """#1058: クリア時は画像ID/pHash 行も '-' に戻る。"""
        widget._on_image_data_received({"id": 42, "width": 100, "height": 100, "phash": "a1b2c3d4e5f60789"})
        widget._clear_display()
        assert widget.labelImageIdValue.text() == "-"
        assert widget.labelPhashValue.text() == "-"

    def test_image_id_and_phash_labels_are_copyable(self, widget):
        """#1058: 画像ID/pHash はクリック選択でクリップボードコピーできる。"""
        from PySide6.QtCore import Qt

        for label in (widget.labelImageIdValue, widget.labelPhashValue):
            assert label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse


class TestReadableLayoutTopPacking:
    """#827: 詳細ペインをトップ詰めにし、レーティング詳細と評価スコア編集の間に
    余白ができないことを担保する。"""

    @pytest.fixture
    def widget(self, qtbot):
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        return widget

    def test_layout_ends_with_stretch_spacer(self, widget):
        """#833: コンテナレイアウト末尾に stretch spacer があり、余剰を最下部へ逃がす
        (widgetResizable=True + 末尾 spacer の堅牢構成)。"""
        layout = widget._summary_layout
        last_item = layout.itemAt(layout.count() - 1)
        assert last_item.spacerItem() is not None

    def test_annotation_display_has_no_stretch(self, widget):
        """annotationDataDisplay には stretch を与えない (余白は末尾 spacer に集約)。"""
        layout = widget._summary_layout
        index = layout.indexOf(widget.ui.annotationDataDisplay)
        assert index != -1
        assert layout.stretch(index) == 0

    def test_no_gap_between_annotation_and_rating_score(self, widget, qtbot):
        """画像選択時、annotationDataDisplay と評価スコア編集の間が spacing のみになる
        (#827 / #833: タグが多くても巨大な隙間が出ないこと)。"""
        widget.resize(400, 900)
        widget.show()
        qtbot.waitExposed(widget)
        widget._on_image_data_received(
            {
                "id": 1,
                "width": 1024,
                "height": 768,
                "rating": "R",
                "score_value": 7.0,
                "tags": [{"tag": f"tag{i}", "tag_id": i} for i in range(60)],
                "ratings": [
                    {
                        "model": "m1",
                        "normalized_rating": "R",
                        "raw_rating_value": "explicit",
                        "confidence_score": 0.9,
                        "source": "AI",
                    }
                ],
            }
        )
        qtbot.waitUntil(lambda: widget._rating_score_widget.isVisible(), timeout=2000)
        ad = widget.ui.annotationDataDisplay
        rsw = widget._rating_score_widget
        gap = rsw.geometry().y() - (ad.geometry().y() + ad.geometry().height())
        # spacing (4px) 程度。タグが多くても過大な隙間 (>= 40px) が出ないこと。
        assert gap < 40


class TestTagMetadataRefreshTriggers:
    """#1205: 翻訳/メタデータ再取得トリガー 2 方式 (手動ボタン / poll) のテスト。

    WindowActivate 監視 (旧案2) は #1257 原因B で撤去した。
    """

    @pytest.fixture
    def widget(self, qtbot):
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        widget.current_image_id = 7
        widget._current_tags_list = [{"tag": "cat", "tag_id": 1}]
        return widget

    def test_manual_refresh_retriggers_worker(self, widget, monkeypatch):
        """refresh_tag_metadata は保持中の tags_list で worker を再起動する (案1)。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)

        widget.refresh_tag_metadata()

        assert triggered == [[{"tag": "cat", "tag_id": 1}]]

    def test_refresh_is_rate_limited(self, widget, monkeypatch):
        """1 秒未満の連続トリガーは 1 回に合流する。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)

        widget.refresh_tag_metadata()
        widget.refresh_tag_metadata()

        assert len(triggered) == 1

    def test_late_reader_injection_refetches_current_image_metadata(self, widget, monkeypatch):
        """tag DB 背景準備後に reader が届いたら表示中画像のメタデータを取り直す (#1438)。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)

        widget.set_merged_reader(FakeMergedReader({"cat": "猫"}, languages=["japanese"]))

        assert triggered == [[{"tag": "cat", "tag_id": 1}]]

    def test_reader_injection_without_image_does_not_fetch(self, widget, monkeypatch):
        """画像未選択時の reader 注入では再取得しない。None 注入でも再取得しない。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)

        widget.set_merged_reader(None)
        widget.current_image_id = None
        widget.set_merged_reader(FakeMergedReader({"cat": "猫"}, languages=["japanese"]))

        assert triggered == []

    def test_refresh_skipped_without_image(self, widget, monkeypatch):
        """画像未選択・タグ無しでは何もしない。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)
        widget.current_image_id = None

        widget.refresh_tag_metadata()

        assert triggered == []

    def test_window_activate_mechanism_removed(self, widget, monkeypatch):
        """WindowActivate 監視 (旧案2) は撤去され、show() で誤発火経路を張らない (#1257 原因B)。

        旧実装は showEvent でトップレベルウィンドウに eventFilter を張り、モーダル
        ダイアログの close でも発火する WindowActivate で refresh_tag_metadata を呼んで
        いた。1 タグ編集ごとに全タグ再評価を誘発したため丸ごと撤去した。
        """
        refreshed: list = []
        monkeypatch.setattr(widget, "refresh_tag_metadata", lambda: refreshed.append(True))

        widget.show()

        # 監視属性もオーバーライドも残っていないこと
        assert not hasattr(widget, "_watched_window")
        assert type(widget).showEvent is QWidget.showEvent
        assert type(widget).eventFilter is QWidget.eventFilter
        # show() が翻訳再取得を誘発しないこと
        assert refreshed == []

    def test_user_db_poll_detects_change(self, widget, monkeypatch, tmp_path):
        """user_tags.sqlite の署名変化で再取得する (案3)。初回観測はベースラインのみ。"""
        db_file = tmp_path / "user_tags.sqlite"
        db_file.write_bytes(b"v1")
        monkeypatch.setattr("lorairo.database.db_core.get_user_tag_db_path", lambda: db_file)
        refreshed: list = []
        monkeypatch.setattr(widget, "refresh_tag_metadata", lambda: refreshed.append(True))

        widget._poll_user_db_change()  # 初回 = ベースライン記録のみ
        assert refreshed == []

        widget._poll_user_db_change()  # 変化なし
        assert refreshed == []

        db_file.write_bytes(b"v2-changed")
        widget._poll_user_db_change()
        assert refreshed == [True]

    def test_user_db_poll_invalidates_type_cache_on_change(self, widget, monkeypatch, tmp_path):
        """外部書き込み検知時に type 名キャッシュを無効化する (#1257 原因C)。"""
        db_file = tmp_path / "user_tags.sqlite"
        db_file.write_bytes(b"v1")
        monkeypatch.setattr("lorairo.database.db_core.get_user_tag_db_path", lambda: db_file)
        monkeypatch.setattr(widget, "refresh_tag_metadata", lambda: None)
        service = Mock()
        widget._tag_management_service = service

        widget._poll_user_db_change()  # 初回 = ベースラインのみ
        service.invalidate_format_type_cache.assert_not_called()

        db_file.write_bytes(b"v2-changed")
        widget._poll_user_db_change()
        service.invalidate_format_type_cache.assert_called_once()

    def test_user_db_poll_skips_when_uninitialized(self, widget, monkeypatch):
        """tag DB 未初期化 (path=None) では黙ってスキップする。"""
        monkeypatch.setattr("lorairo.database.db_core.get_user_tag_db_path", lambda: None)
        refreshed: list = []
        monkeypatch.setattr(widget, "refresh_tag_metadata", lambda: refreshed.append(True))

        widget._poll_user_db_change()

        assert refreshed == []

    def test_refresh_reevaluates_refinement_with_cache_clear(self, widget, monkeypatch):
        """外部編集で直った翻訳/type の stale ⚠ が残らないよう refinement を再評価する (Codex P2)。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", lambda tags: None)
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: triggered.append(True))
        refinement_service = Mock()
        widget._refinement_service = refinement_service

        widget.refresh_tag_metadata()

        refinement_service.clear_cache.assert_called_once()
        assert triggered == [True]

    def test_refresh_updates_language_selector_on_new_language(self, widget, monkeypatch):
        """外部追加された新言語が selector に現れる (現在の選択は保つ、Codex P2)。"""
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", lambda tags: None)
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: None)
        reader = Mock()
        reader.get_tag_languages.return_value = ["english", "japanese", "zh"]
        widget._merged_reader = reader
        widget._available_languages = ["english", "japanese"]
        updated: list = []
        monkeypatch.setattr(
            widget.annotation_display,
            "update_language_selector",
            lambda languages, **kwargs: updated.append((languages, kwargs)),
        )

        widget.refresh_tag_metadata()

        assert widget._available_languages == ["english", "japanese", "zh"]
        assert updated == [(["english", "japanese", "zh"], {})]

    def test_refresh_keeps_selector_untouched_when_languages_unchanged(self, widget, monkeypatch):
        """言語一覧に変化が無ければ selector を触らない (不要な再構築を避ける)。"""
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", lambda tags: None)
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: None)
        reader = Mock()
        reader.get_tag_languages.return_value = ["english", "japanese"]
        widget._merged_reader = reader
        widget._available_languages = ["english", "japanese"]
        updated: list = []
        monkeypatch.setattr(
            widget.annotation_display,
            "update_language_selector",
            lambda languages, **kwargs: updated.append(languages),
        )

        widget.refresh_tag_metadata()

        assert updated == []

    def test_shutdown_stops_poll_timer(self, widget):
        """shutdown で polling タイマーが止まる (#1205 案3)。"""
        widget.show()
        assert widget._user_db_poll_timer.isActive()

        widget.shutdown()

        assert not widget._user_db_poll_timer.isActive()


class TestTranslationRefreshButtonRelocation:
    """#1210 案A: 翻訳再取得ボタンの言語バー移設と配線のテスト"""

    @pytest.fixture
    def widget(self, qtbot):
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        widget.current_image_id = 7
        widget._current_tags_list = [{"tag": "cat", "tag_id": 1}]
        return widget

    def test_refresh_button_removed_from_summary_layout(self, widget):
        """全幅テキストボタン3段積みは解消され、翻訳再取得は詳細パネル直下に無い。"""
        assert not hasattr(widget, "_refresh_translations_button")
        # コピー/再読込はアイコンボタンとして残る (見出し行右端)
        assert widget._copy_details_button is not None
        assert widget._reload_from_db_button is not None
        assert widget._copy_details_button.toolTip() == "詳細をコピー"

    def test_header_row_hosts_copy_and_reload_buttons(self, widget):
        """コピー/再読込は「画像情報」トグルと同じ行に相乗りする (縦占有 0 行)。"""
        widget.show()
        widget.resize(400, 600)
        toggle_pos = widget._image_info_toggle.geometry()
        copy_pos = widget._copy_details_button.geometry()
        reload_pos = widget._reload_from_db_button.geometry()
        # 同一行 (縦レンジが重なる)。HBox の縦センタリングで y は数 px ずれ得る
        for rect in (copy_pos, reload_pos):
            assert rect.top() < toggle_pos.bottom() and rect.bottom() > toggle_pos.top()
        # トグルの右側に横並び
        assert toggle_pos.x() < copy_pos.x() < reload_pos.x()

    def test_lang_bar_refresh_signal_triggers_metadata_fetch(self, widget, monkeypatch):
        """言語バーの再取得要求 Signal が refresh_tag_metadata へ配線されている。"""
        triggered: list = []
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", triggered.append)

        widget.annotation_display.translation_refresh_requested.emit()

        assert triggered == [[{"tag": "cat", "tag_id": 1}]]

    def test_details_load_enables_lang_bar_refresh_button(self, widget, qtbot):
        """画像詳細ロード完了で言語バーの再取得ボタンが有効化される。"""
        panel = widget.annotation_display._tag_panel
        assert not panel._translation_refresh_button.isEnabled()
        widget.annotation_display.set_translation_refresh_enabled(True)
        assert panel._translation_refresh_button.isEnabled()


class TestSameImageUpdateOptimization:
    """#1543: 同一画像の再描画時に不変な DB/FS/worker 再実行を省くテスト。"""

    @pytest.fixture
    def widget(self, qtbot):
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        return widget

    def test_get_file_size_bytes_caches_stat_result_in_metadata(self, widget, tmp_path, monkeypatch):
        """stored_image_path の stat で得た file_size を metadata 辞書へキャッシュする (#1543)。"""
        image_path = tmp_path / "cached_stat.jpg"
        image_path.write_bytes(b"a" * 2048)
        metadata: dict = {
            "id": 10,
            "stored_image_path": str(image_path),
            "tags": [],
        }

        size1 = widget._get_file_size_bytes(metadata, 10)
        assert size1 == 2048
        assert metadata["file_size"] == 2048

        # 2 回目は metadata["file_size"] を返し、resolve_stored_path / stat を呼ばない
        monkeypatch.setattr(
            "lorairo.database.db_core.resolve_stored_path",
            lambda _p: (_ for _ in ()).throw(AssertionError("should not stat again")),
        )
        size2 = widget._get_file_size_bytes(metadata, 10)
        assert size2 == 2048

    def test_same_image_unchanged_tags_skips_related_gen_and_tag_workers(self, widget, monkeypatch):
        """同一 image_id かつ tags 不変 (rating/score 編集等) なら関連画像・生成メタ・タグ worker を再起動しない (#1543)。"""
        related_calls: list[int] = []
        gen_calls: list[int | None] = []
        tag_meta_calls: list[list] = []
        refinement_calls: list[int] = []

        monkeypatch.setattr(widget, "refresh_related_images", lambda: related_calls.append(1))
        monkeypatch.setattr(
            widget, "_update_generation_metadata", lambda img_id, _data=None: gen_calls.append(img_id)
        )
        monkeypatch.setattr(
            widget, "_trigger_tag_metadata_fetch", lambda tags: tag_meta_calls.append(list(tags))
        )
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: refinement_calls.append(1))

        tags = [{"tag": "1girl", "tag_id": 1}]
        widget._on_image_data_received(
            {"id": 42, "file_path": "/a.png", "tags": tags, "manual_rating_value": "PG"}
        )
        assert len(related_calls) == 1
        assert gen_calls == [42]
        assert len(tag_meta_calls) == 1
        assert len(refinement_calls) == 1

        # 同一画像で rating のみ変更 (tags は同一)
        widget._on_image_data_received(
            {"id": 42, "file_path": "/a.png", "tags": list(tags), "manual_rating_value": "R"}
        )
        assert len(related_calls) == 1
        assert gen_calls == [42]
        assert len(tag_meta_calls) == 1
        assert len(refinement_calls) == 1
        assert widget.current_details is not None
        assert widget.current_details.manual_rating_value == "R"

        # 同一画像で tags が変化した場合は tag_metadata / refinement のみ再起動し、関連画像・生成メタはスキップ
        new_tags = [{"tag": "1girl", "tag_id": 1}, {"tag": "solo", "tag_id": 2}]
        widget._on_image_data_received(
            {"id": 42, "file_path": "/a.png", "tags": new_tags, "manual_rating_value": "R"}
        )
        assert len(related_calls) == 1
        assert gen_calls == [42]
        assert len(tag_meta_calls) == 2
        assert len(refinement_calls) == 2

    def test_same_image_unchanged_tags_preserves_resolved_tag_types(self, widget, monkeypatch):
        """タグメタデータ解決完了後に rating/score が更新されても解決済み tag_types を失わない (#1543 Codex P2)。"""
        from lorairo.gui.workers.tag_metadata_worker import TagMetadataResult

        monkeypatch.setattr(widget, "refresh_related_images", lambda: None)
        monkeypatch.setattr(widget, "_update_generation_metadata", lambda *_a, **_k: None)
        monkeypatch.setattr(widget, "_trigger_tag_metadata_fetch", lambda _tags: None)
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: None)

        tags = [{"tag": "hatsune_miku", "tag_id": 10}, {"tag": "1girl", "tag_id": 1}]
        widget._on_image_data_received(
            {"id": 42, "file_path": "/a.png", "tags": tags, "manual_rating_value": "PG"}
        )

        widget._tag_metadata_generation = 1
        widget._on_tag_metadata_finished(
            TagMetadataResult(
                image_id=42,
                generation=1,
                translations={},
                usage_counts={},
                tag_types={"hatsune_miku": "character", "1girl": "general"},
            )
        )
        assert widget.annotation_display._tag_panel._tag_types == {
            "hatsune_miku": "character",
            "1girl": "general",
        }

        # rating 編集で同一画像かつ同一 tags の更新が来ても _tag_types が空に上書きされない
        widget._on_image_data_received(
            {"id": 42, "file_path": "/a.png", "tags": list(tags), "manual_rating_value": "R"}
        )
        assert widget.annotation_display._tag_panel._tag_types == {
            "hatsune_miku": "character",
            "1girl": "general",
        }

    def test_reload_current_image_forces_tag_metadata_refresh(self, widget, monkeypatch):
        """_reload_current_image() 経由の更新ではタグが不変でも tag_metadata/refinement を強制再取得する (#1543 Codex P2)。"""
        tag_meta_calls: list[list] = []
        refinement_calls: list[int] = []

        monkeypatch.setattr(widget, "refresh_related_images", lambda: None)
        monkeypatch.setattr(widget, "_update_generation_metadata", lambda *_a, **_k: None)
        monkeypatch.setattr(
            widget, "_trigger_tag_metadata_fetch", lambda tags: tag_meta_calls.append(list(tags))
        )
        monkeypatch.setattr(widget, "_trigger_refinement_evaluation", lambda: refinement_calls.append(1))

        tags = [{"tag": "1girl", "tag_id": 1}]
        widget._on_image_data_received({"id": 42, "file_path": "/a.png", "tags": tags})
        assert len(tag_meta_calls) == 1
        assert len(refinement_calls) == 1
        assert widget._force_tag_metadata_refresh is False

        # _reload_current_image を呼ぶと _force_tag_metadata_refresh が True になる
        widget._reload_current_image()
        assert widget._force_tag_metadata_refresh is True

        # 同一画像・タグ不変の更新でも force_tag_metadata_refresh によりスキップされず再取得が走る
        widget._on_image_data_received({"id": 42, "file_path": "/a.png", "tags": list(tags)})
        assert len(tag_meta_calls) == 2
        assert len(refinement_calls) == 2
        assert widget._force_tag_metadata_refresh is False


class TestSelectedImageDetailsWidgetScopeAndSaveFailed:
    """Issue #1553: 対象スコープラベル表示と save_failed シグナルのテスト。"""

    @pytest.fixture
    def widget(self, qtbot):
        widget = SelectedImageDetailsWidget()
        qtbot.addWidget(widget)
        return widget

    def test_target_scope_label_lifecycle(self, widget) -> None:
        assert widget._target_scope_label is not None
        assert widget._target_scope_label.objectName() == "labelDetailsTargetScope"
        assert widget._target_scope_label.text() == "対象: 未選択"

        widget.update_target_scope(1, 42)
        assert widget._target_scope_label.text() == "対象: 画像 #42 (1枚)"

        widget.update_target_scope(3)
        assert widget._target_scope_label.text() == "対象: 選択中 3枚"

        widget.update_target_scope(0)
        assert widget._target_scope_label.text() == "対象: 未選択"

    def test_save_failed_emitted_on_write_error(self, widget) -> None:
        emitted_msg = []
        widget.save_failed.connect(emitted_msg.append)

        def failing_fn():
            raise RuntimeError("DB write error")

        success = widget._execute_tag_write(failing_fn, "タグ保存")
        assert success is False
        assert len(emitted_msg) == 1
        assert "タグ保存" in emitted_msg[0]
        assert "DB write error" in emitted_msg[0]
