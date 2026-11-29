---
type: Design
title: "GUI の抜本的な見直し: 全体構成とフェーズ別実装計画"
description: "建て増しで複雑化した LoRAIro GUI を 6 タブ構成・ステータスバー進捗集約・データセット版管理タブ昇格・作業単位の取り込み/絞り込みへ組み直す全体設計と実装計画"
timestamp: 2026-11-29
status: active
tags: [gui, refactoring, architecture, dataset, annotation, import, search]
---

# GUI の抜本的な見直し: 全体構成とフェーズ別実装計画

## 1. 背景と目的

LoRAIro の GUI は機能追加のたびに既存画面へタブ・ダイアログ・入力欄を継ぎ足してきた結果、以下の構造的な問題が生じていた。

- **メインタブの肥大化と役割のズレ**: 普段確認しない「ジョブ」「結果」「エラー」がメインタブ 8 枚のうち 3 枚を占める一方、メイン機能である「データセットのバージョン管理」はエクスポートタブの奥のモーダルダイアログ（`KohyaVersionExportDialog`）に押し込まれていた。
- **アノテーション実行〜終了後の分断**: 実行開始でジョブタブへ強制移動し、不定進捗バーが 3 本同時に動き、終了時は見ていない 6 タブのモーダル（`AnnotationSummaryDialog`）が前面に割り込む。結果タブ・エラータブも「今回の実行」と紐づかない。
- **取り込み・検索絞り込みの煩雑さ**: 2 種類の取り込み作業がチェックボックス 1 個で同居し、検索の絞り込み条件は 25 項目・9 グループが縦 1 列に並ぶ。

本計画では **「ねらいを絞る」「配線を整理する」「要らないものを削る」** の 3 原則で GUI を組み直す。

## 2. 新しい全体構成（確定仕様）

### 2.1 メインタブ（8 枚 → 6 枚）

| 順 | タブ名 | 役割 | 変更内容 |
|---|---|---|---|
| 1 | **検索** | 画像の検索・絞り込み・プレビュー・詳細編集・ステージング | 絞り込みを折りたたみ＋適用中条件一覧へ刷新。データセット／版での絞り込みを追加 |
| 2 | **アノテーション** | ステージング画像への AI アノテーション設定・実行 | 実行開始時の自動タブ移動を廃止 |
| 3 | **データセット** | データセットのバージョン管理（版一覧・詳細・作成・コミット・破棄・タグ反映／取消・版からの書き出し） | **新規昇格**（`KohyaVersionExportDialog` と版作成導線をメインタブ化） |
| 4 | **エクスポート** | ステージング画像のタグ・キャプション編集（overlay / DB 一括・直接編集）と書き出し | 版管理ダイアログの入口をデータセットタブへ移譲し、一括タグ追加・削除とキャプション直接編集／一括編集・プレビューを強化 |
| 5 | **マップ** | タグ共起マップ（`TagCloudWidget`） | 既存維持 |
| 6 | **CLI** | agent-friendly CLI リファレンス（`CliReferenceWidget`） | 既存維持 |

### 2.2 ステータスバー＋「内訳」パネル（横断・常設）

従来の「ジョブ」タブ・完了サマリーダイアログ・メイン常駐の「エラー」タブをここへ集約する。

- **ステータスバー常設 1 行**:
  - 実行中: モデル単位の進捗（例: `モデル 3 / 5`）と進捗バー **1 本**（完了モデル数のみ。不明な枚数単位の不定バーは出さない）＋「中止」ボタン＋「内訳」ボタン。
  - 完了時: モーダルを出さず、1 行を完了表示（例: `完了: 5 / 5 モデル` または `完了: 4 / 5 成功・1 失敗`）へ更新する。
- **「内訳」パネル（ポップオーバー／ドック／小型ダイアログ）**:
  - 今回の実行におけるモデル別の状態（待機／実行中／完了／失敗）と、失敗画像の「やり直し（再実行）」1 クリック導線。
  - Provider Batch API ジョブの確認・取り込み（旧 `JobsTabWidget` / `ProviderBatchJobWidget` の機能を移設）。
- **エラー一覧**:
  - ステータスバーの既存エラー通知バッジ（`ErrorNotificationWidget`）および「内訳」パネルからエラー一覧ダイアログ（`ErrorsTriageWidget` のグルーピング・フィルタ・resolve・再ステージング）を開く。

### 2.3 廃止・移動するもの

| 現行の要素 | 扱い | 移設先・代替 |
|---|---|---|
| `JobsTabWidget`（ジョブタブ） | **廃止** | ステータスバー 1 行＋「内訳」パネル |
| `AnnotationSummaryDialog`（6 タブ完了モーダル） | **廃止** | ステータスバー完了表示＋「内訳」パネル |
| `ResultsTabWidget`（結果タブ） | **メインタブから廃止** | `ResultsWidget`（accept / 取消）は廃止。同居していた `AnnotationReviewBatchWidget`（Clef アノテーション点検）はエクスポートタブから開いて実行できるタグ編集補助へ移設 |
| `ErrorsTabWidget`（エラータブ） | **メインタブから外す** | ステータスバーのエラーバッジ／「内訳」パネルから開くダイアログへ移設 |

### 2.4 補助機能と既存機能の維持（削らない原則）

**モックアップ（`docs/design/gui-overhaul-mock.html`）上でスペースの都合上省略・簡略化している既存機能は、すべて現行どおり維持する。** 削除してよいのは §2.3 に明記した廃止対象と、検索絞り込みで合意済みの 2 項目（「レーティング選択時も未設定を含める」チェック、アスペクト比コンボボックス）のみとする。

プロジェクト統合、プロジェクト横断検索、画像比較、クロップ、アノテーション点検（Clef）、生成メタデータ、マップ、CLI 一覧、未分類タグ整理、お気に入りフィルター、各種ファセット、Dry-Run、設定ウィンドウ等の既存機能はすべて残す。

### 2.5 個別画面の詳細設計（既存設計書へのポインタ）

取り込みダイアログと検索絞り込みの詳細設計は、重複記述を避けるため既存設計書を正とする。

- **詳細設計**: [2026-11-29-gui-import-and-search-filter-refocus-design.md](2026-11-29-gui-import-and-search-filter-refocus-design.md)
  - 取り込みダイアログ（案 A）: 1 ダイアログ内で「画像とテキストのペア」「学習に使ったデータセット」を切替、完了通知統一、検索一覧の自動更新。
  - 検索絞り込み（案 A）: キーワード・タグ欄は折りたたまず上部に常設、その他の条件グループは折りたたみ、適用中条件の一覧表示、「検索実行」「クリア」の常設、レーティングの整理（「未設定」統一、既定で R / X / XXX を表示、「未設定を含める」チェック廃止）、データセット／版での絞り込み追加、アスペクト比フィルター廃止＋解像度フィルターの最低解像度（短辺／長辺 ○○px 以上で低解像度を除外）への刷新。
- **取り込みダイアログ実装計画**: [2026-11-29-gui-import-dialog-refocus.md](../plans/2026-11-29-gui-import-dialog-refocus.md)

## 3. フェーズ別実装計画（親 Epic: #1684）

各フェーズは 1 サブ Issue ＝ 1 PR（専用 worktree）で独立して検証・マージできる粒度に分割する。

| Phase | Issue | 対象 | 主な変更ファイル（目安） | 依存 |
|---|---|---|---|---|
| **Phase 1** | #1680 | 取り込みダイアログの組み直し | `dataset_select_dialog.py`, `dataset_controller.py`, `worker_service.py`, `result_handler_service.py`, `main_window.py` | なし（並列可） |
| **Phase 2** | #1681 | 検索絞り込みパネルの組み直し＋データセット／版絞り込み | `filter_search_panel.py`, `search_tab.py`, `search_criteria_processor.py`, `database/repository/` | なし（並列可） |
| **Phase 3** | #1682 | 進捗・Batch API・エラーのステータスバー集約と、ジョブ／結果／エラータブ・完了ダイアログ廃止 | `main_window.py`, `status_progress_widget.py`, `annotation_worker.py`, `annotation_progress.py`, `jobs_tab.py`, `results_tab.py`, `errors_tab.py`, `annotation_summary_dialog.py` | なし（Phase 1/2 と並列可） |
| **Phase 4** | #1683 | 「データセット」タブの新規昇格と 6 タブ構成の確定 | `dataset_tab.py`（新規）, `kohya_version_export_dialog.py`, `dataset_version_build_dialog.py`, `export_tab.py`, `main_window.py` | Phase 3 後を推奨（`MainWindow` タブ配線の競合回避） |
| **Phase 5** | #1685 | エクスポートタブの一括タグ追加・削除（翻訳言語ドロップボックス＆日本語補完付き）、キャプション直接編集／一括編集、下部バー常設プレビュー廃止による 1 行化 | `export_tab.py`, `staging_tag_panel.py`, `export_overlay_bar.py`, `selected_image_details_widget.py` | なし（Phase 4 と `export_tab.py` のみ調整） |

※ Phase 4 では、既存の未解決 Issue #1676（`kohya_version_export_dialog` の worker 中継 lambda による GIL デッドロックの形）もあわせて解消する。

## 4. 検証方針（共通完了条件）

各フェーズの PR では、変更に対応するユニット／GUI テスト（`QT_QPA_PLATFORM=offscreen uv run --no-sync pytest ...`）を追加・更新したうえで、以下をすべて通過させる。

- `uv run --no-sync ruff check src tests`
- `uv run --no-sync ruff format --check src tests`
- `QT_QPA_PLATFORM=offscreen uv run --no-sync pytest -m "not slow and not llm and not real_model and not integration"`（および該当 GUI テスト）

## 5. 非ゴール・フォローアップ候補

### 非ゴール
- 推論ライブラリ（`image-annotator-lib`）側の枚数単位プログレス API の追加（モデル単位進捗で完結させる）。
- 既存 DB スキーマの破壊的変更（ADR 0098 / 0104 / 0111 のデータモデルを維持する）。
- テーマ・デザインシステム（`src/lorairo/gui/theme.py`）の全面刷新。

### 別 Issue として扱うフォローアップ候補（引き継ぎメモ §8 より）
- 取り込み後のトリガーワード・繰り返し回数編集画面
- 学習用データセット取り込みの途中キャンセル対応
- `trigger` 用語と保存先の 2 系統整理
- GUI と CLI の `include_nsfw` 既定値の統一
- Batch API 案内文のボタン名不一致修正（Phase 3 の Batch API 移設時に同時解消も可）
