---
type: Plan
title: "GUI 抜本見直し自律実行ゴール (Epic #1684)"
description: "承認済みモックアップと全体設計に基づき Epic #1684 (#1680 #1681 #1682 #1683 #1685) を 1 Issue = 1 PR で実装・検証・マージまで完了する /goal の完了条件と実行ブリーフ"
timestamp: 2026-11-29
status: active
tags: [gui, goal, refactoring, epic-1684]
---

# 完了条件

```text
/goal /workspaces/LoRAIro/docs/plans/goal-gui-overhaul-2026-11-29.md の実行ブリーフに従い、次の G1〜G5 をすべて満たす。判定は、最終確認として同一ターンに再実行したコマンドとその出力・exit code が会話に表示されている場合に限る。報告文だけでは達成としない。

G1 Issue 状態:
`gh issue view <番号> -R NEXTAltair/LoRAIro --json number,state,stateReason` を実行し、親 Epic #1684 と全サブ Issue #1680 #1681 #1682 #1683 #1685（計 6 件）がすべて `CLOSED` / `COMPLETED` である。

G2 実装と PR マージの証拠:
サブ Issue #1680 #1681 #1682 #1683 #1685 の各 1 件につき、次を表示する。
(a) 対応 PR の `gh pr view <PR> -R NEXTAltair/LoRAIro --json number,state,isDraft,mergeCommit,url` が `state: "MERGED"`、`isDraft: false`
(b) 各 Issue に「## 完了証拠」で始まるコメントが投稿されており、`gh issue view <番号> -R NEXTAltair/LoRAIro --json comments --jq '.comments[].body | select(startswith("## 完了証拠"))'` で表示した内容に、Issue の完了条件ごとのテスト名または実行コマンドと exit code 0 が記載されている
(c) Windows 実機 GUI 確認が必要な項目を分離した場合のみ、`[実機確認] #<元番号>` の OPEN Issue として起票し、手順と合否基準を記載する

G3 最終 main の品質検証:
最新 `origin/main` を取り込んだ状態で以下をすべて実行し、すべて exit code 0 であることを表示する。
- `uv run --no-sync ruff check src tests`（違反 0 件）
- `uv run --no-sync ruff format --check src tests`
- `QT_QPA_PLATFORM=offscreen uv run --no-sync pytest -m "not slow and not llm and not real_model and not integration"`（全件 pass）

G4 CI 成功:
`gh api repos/NEXTAltair/LoRAIro/commits/main --jq .sha` の最新 main SHA に対し、`gh run list -R NEXTAltair/LoRAIro --workflow CI --branch main --commit <SHA> --json databaseId` で取得した run を `gh run view <id> -R NEXTAltair/LoRAIro --json headSha,conclusion,jobs` で表示し、`headSha` 一致かつ `conclusion: "success"` かつ全 job が `success` である。

G5 後始末:
- `gh pr list -R NEXTAltair/LoRAIro --state open --json number,headRefName` に本ゴールで作成した PR が残っていない
- `/workspaces/LoRAIro` の `git worktree list` に本ゴールで作成した `.agents/worktree/` 配下のマージ済み worktree が残っていない

不変制約:
- 設計書（`docs/superpowers/specs/2026-11-29-gui-overhaul-design.md`）およびモックアップ（`docs/design/gui-overhaul-mock.html`）で明示的に廃止合意した項目（ジョブタブ、完了サマリー 6 タブモーダル、結果タブの `ResultsWidget`、「レーティング選択時も未設定を含める」チェック、アスペクト比コンボボックス、エクスポート下部バーの常設プレビュー箱）以外の既存機能は削らない
- アプリコードの変更は必ず `.agents/worktree/` 配下の専用 worktree（1 Issue = 1 PR）で行い、共有チェックアウト（`/workspaces/LoRAIro`）でアプリコードを編集・コミットしない（設計ドキュメント群の事前コミットのみ例外）
- `local_packages/`（submodule）、DB スキーマの破壊的変更、`.github/workflows/**`、secret・権限設定、`lorairo_data/` の実 DB・画像を変更しない
- main へのアプリコード直接 push、force push、Git 履歴改変、テスト削除・skip 追加・assert 緩和・カバレッジ閾値引き下げを行わない
- 未完了の Issue を条件合わせのために close しない

停止:
90 ターンに達したとき、またはユーザーの判断・権限が無いと残りが 1 件も進められないときは停止する。その場合は「未達」と明記し、G1〜G5 ごとの現在状態と blocker を表示して終了する。
```

# 実行ブリーフ

## タスク

承認済みモックアップ [gui-overhaul-mock.html](../design/gui-overhaul-mock.html) と全体設計書 [2026-11-29-gui-overhaul-design.md](../superpowers/specs/2026-11-29-gui-overhaul-design.md) に従い、Epic **#1684** の全 5 サブ Issue を 1 Issue = 1 PR で実装・検証・PR 保守自走・squash merge・worktree 掃除まで完了する。

着手前に、未コミットの設計ドキュメント群（`docs/superpowers/specs/2026-11-29-gui-overhaul-design.md`, `docs/superpowers/specs/2026-11-29-gui-import-and-search-filter-refocus-design.md`, `docs/superpowers/plans/2026-11-29-gui-import-dialog-refocus.md`, `docs/plans/2026-11-29-gui-overhaul-context.md`, `docs/plans/goal-gui-overhaul-2026-11-29.md`, `docs/design/gui-overhaul-mock.html`）を `docs:` コミットで `main` に push し、各 worktree が最新設計を参照できる状態にしてから実装を開始する。

## 確定済みの仕様（再質問しない）

1. **メインタブ（6 枚）**: `検索` / `アノテーション` / `データセット` / `エクスポート` / `マップ` / `CLI`
2. **Phase 1（#1680・取り込みダイアログ）**: [2026-11-29-gui-import-dialog-refocus.md](../superpowers/plans/2026-11-29-gui-import-dialog-refocus.md) に従い、1 ダイアログ内で「画像とテキストのペア」⇔「学習に使ったデータセット (Kohya)」を切替（案 A）。ペア側では全画像共通タグ／トリガーワード欄を常に表示。完了通知を統一し、完了後に検索一覧を自動更新。
3. **Phase 2（#1681・検索絞り込み）**:
   - 「キーワード・タグ」欄は折りたたまず最上部に常設。
   - その他の条件グループは折りたたみ、現在効いている条件を一覧表示して個別解除可能、「検索実行」「クリア」を常設（案 A）。
   - データセット／版での絞り込みを追加。
   - レーティング整理（「未設定を含める」チェック廃止、条件未指定時は R/X/XXX も既定表示、呼び名を「未設定」統一、「未設定のみ」維持）。
   - アスペクト比コンボボックスを廃止し、解像度フィルターを「短辺／長辺 ○○px 以上（低解像度を除外）」へ刷新。
4. **Phase 3（#1682・進捗・Batch API・エラー集約）**:
   - 進捗はモデル単位（例: `モデル 3 / 5`）の確定進捗バー 1 本のみ。実行開始時にタブ移動しない。
   - ステータスバーに常設 1 行＋「中止」＋「内訳」パネル（モデル別成否・失敗やり直し・Batch API 確認／取り込み）。
   - ジョブタブと 6 タブ完了サマリーダイアログを廃止。
   - 結果タブの `ResultsWidget` を廃止し、同居のアノテーション点検（Clef: `AnnotationReviewBatchWidget`）をエクスポートタブ内のボタンから開いて実行できるタグ編集補助へ移設する。
   - エラータブをメインタブから外し、ステータスバーのエラーバッジ／内訳パネルからエラー一覧ダイアログを開く。
5. **Phase 4（#1683・データセットタブ新設）**:
   - `KohyaVersionExportDialog` と版作成導線（`DatasetVersionBuildDialog`）をメイン「データセット」タブ（`DatasetTabWidget`）へ昇格し 6 タブ構成を確定。
   - あわせて #1676 の worker 中継 lambda（GIL デッドロック形）を解消する。
6. **Phase 5（#1685・エクスポート編集強化）**:
   - 左ペイン（`StagingTagPanel`）に翻訳言語ドロップボックス（`TagPanelWidget` 同型の日本語表示切替）と、一括タグ追加（カンマ区切り・日本語入力からの翻訳補完 `TagSuggestionWidget` 付き）・一括削除を追加。
   - 右ペインで選択中画像のキャプションをモーダル不要で直接編集・新規追加・保存できるようにする。
   - 複数画像へのキャプション一括編集（先頭／末尾追記・置換・未設定への設定）を追加。
   - 下部 `ExportOverlayBar` の常設ライブプレビュー領域（`QPlainTextEdit`）を廃止して 1 行化し、縦幅を編集領域へ解放する。
7. **既存機能の維持**: モックで省略している既存機能（お気に入りフィルター、各種ファセット、スコア、生成メタデータ、画像比較、クロップ、横断検索、プロジェクト統合、未分類タグ整理、Dry-Run、設定ウィンドウ等）は削らない。

## 実行順序と並列構成

| Wave | 対象 Issue | 並列可否・競合回避 |
|---|---|---|
| **Wave 0** | 設計書・モックアップの `docs:` コミット＆push | 先に完了させ、全 worktree のベースにする |
| **Wave 1** | `#1680`（Phase 1）、`#1681`（Phase 2）、`#1682`（Phase 3） | 3 本並列可（それぞれ専用 `.agents/worktree/issue-<N>` を作成）。`main_window.py` の軽微な競合はマージ順に rebase で解消 |
| **Wave 2** | `#1683`（Phase 4）、`#1685`（Phase 5） | Wave 1 の `#1682` マージ後に着手。`#1683` と `#1685` は `export_tab.py` を触るため直列、または `#1683` の Kohya ボタン移設を先にマージしてから `#1685` を rebase |

## サブエージェント委譲方針（必須）

- 広いコード調査・grep・複数ファイル読み取りは調査系サブエージェント（`investigation` / `research`）に委譲し、結論と変更箇所の要約だけを受け取る（メインコンテキストにファイルダンプを溜めない）。
- Wave 1 の独立したサブ Issue（`#1680`, `#1681`, `#1682`）は専用 worktree ごとに並列実装ワーカーへ fan-out する。
- テスト実行・失敗解析は `test-runner`、PR 前のコード品質チェックは `code-reviewer` へ委譲し、結果の要約だけ受け取る。
- 共有 `.venv` を書き換える操作（`uv sync` / `uv lock`）は並列実行せず、各 worktree の検証は `uv run --no-sync`＋対象 worktree の `PYTHONPATH` 明示で実行する。
- メインループは「各ワーカーの進捗統合・PR 作成・CI/bot レビュー保守自走（`pr-maintainer` / `pr-autoloop`）・squash merge・worktree 削除・親 Epic チェックリスト更新」の統括に徹する。

## スコープ制約

- 廃止対象として明示された 6 項目以外の既存機能を削除しない。
- `local_packages/`、DB スキーマの破壊的変更、`.github/workflows/**`、`lorairo_data/` の実データは触らない。
- 各 PR は ready for review で作成し、CI とレビューが通って安全確認できたもののみ squash merge し、マージ直後に `git worktree remove` で掃除する。

# 仮定

- **停止上限**: ユーザーから上限指定がなかったため、5 件のサブ Issue（並列＋PR 保守自走込み）を安全に完走できる保守的上限として **90 ターン** を設定した。必要に応じて調整可。
- **マージまでの自律実行**: リポジトリの `AGENTS.md` / `git-workflow.md` に従い、PR 作成で止めず CI・レビュー保守自走〜squash merge〜worktree 掃除までを完了条件に含めた。
- **Windows 実機確認**: Dev Container 上では Windows 実機 GUI 確認ができないため、必要な場合のみ既存の慣例どおり `[実機確認] #<元番号>` Issue へ切り出す形を許可した。
