---
type: Plan
title: "取り込みダイアログを作業単位に組み直す実装計画 (段階 1)"
description: "取り込みダイアログを「画像とテキスト / 学習に使ったデータセット」の切り替え式に組み直し、全画像に付けるタグ・完了通知の統一・走査 worker の一本化・死にコードの削除を行う"
timestamp: 2026-11-29
status: draft
tags: [gui, import, refactoring]
---
# 取り込みダイアログの組み直し Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 取り込みダイアログを、最初に作業(画像とテキスト / 学習に使ったデータセット)を選び、選んだ側の欄だけが見える形に組み直す。あわせて、全画像に付けるタグの欄を足し、2 経路の完了通知をそろえ、関係する重複配線と死にコードを削る。

**Architecture:** 1,221 行の `DatasetSelectDialog` を、枠 (`ImportDialog`)、ペアのページ (`PairImportPage`)、学習データセットのページ (`KohyaImportPage`)、走査の実行役 (`FolderScanRunner`) の 4 つに分ける。ダイアログの戻り値は `PairImportRequest` / `KohyaImportRequest` の 2 つの型にし、`DatasetController` は型で経路を分ける。完了・失敗の受け取りは `ResultHandlerService` に集め、2 経路とも `RegistrationSummaryWidget` に出す。

**Tech Stack:** Python 3.12、PySide6、pytest + pytest-qt、Ruff、既存の DS 部品 (`DsSegmentedControl`)。新しい依存は足さない。

**Spec:** `docs/superpowers/specs/2026-11-29-gui-import-and-search-filter-refocus-design.md` (§8.1、§8.2、§8.4)。段階 2 (検索の絞り込み) は別の計画 `docs/superpowers/plans/2026-11-29-gui-search-filter-refocus.md` にある。

## Global Constraints

- 互換のための別名・旧入口を残さない。`DatasetSelectDialog` / `DatasetSelection` / `kohya_check` の名前は、この計画が終わった時点で `src/` と `tests/` のどこにも残らない。
- 進捗はステータスバー常設の部品に出す。`showMessage` は操作結果の通知だけに使う (ADR 0108)。
- worker の結果は `QObject` の slot で GUI スレッドに受け取る。`lambda` で signal を中継しない (Issue #1676 と同じ形を作らない)。worker と `QThread` の参照は GUI スレッドで解放する。
- 画像の走査と拡張子の判定は `FileSystemManager` に従う (ADR 0086)。
- 共通タグは手動タグ (`MANUAL_EDIT`) として `db_manager.add_verbatim_manual_tag_batch` で付ける。学習データセットのトリガーワードはフォルダの属性のままにする (ADR 0098 / 0104 / 0111)。データモデルは変えない。
- 学習データセット取り込みの挙動を変えない: 版の作り方、学習テキストの同期、トリガーワード候補は「採用」を押したときだけ入る、途中キャンセルは拒否する。
- `QMessageBox` は直接使わず `gui/message_box.py` の `show_*` を使う。テストでは既存の autouse モックに任せる。
- GUI のテストは `qtbot.waitSignal` / `qtbot.waitUntil` で待つ。固定時間の sleep を書かない。
- 画面のテストは offscreen で実測する (`isVisibleTo(dialog)`、`isEnabled()`)。属性の存在確認だけで済ませない。
- Ruff (行長 108)、型ヒント必須、`# type: ignore` / `# noqa` を足さない。docstring とコメントは日本語、Google 形式。
- ログは `.claude/rules/logging.md` に従う (INFO はまとめだけ、1 件ごとは DEBUG)。
- 画面の文言は次のとおりに固定する。

| 場所 | 文言 |
|---|---|
| メニュー項目・検索タブのボタン | `取り込み…` |
| ダイアログの題 | `取り込み` |
| 切り替えの選択肢 | `画像とテキスト` / `学習に使ったデータセット` |
| フォルダ欄のラベル | `フォルダ` |
| 全画像タグ欄のラベル | `全画像に付けるタグ` |
| 全画像タグ欄の説明 | `トリガーワードなど。カンマ区切り。フォルダ直下の画像にも、サブフォルダの画像にも付きます。` |
| サブフォルダ表のラベル | `サブフォルダごとに追加で付けるタグ (任意)` |
| サブフォルダ表の列 | `サブフォルダ` / `画像数` / `追加するタグ` |
| 確定ボタン | `取り込む` |
| 学習データセット側の未設定表示 | `トリガーワード未設定: {n} フォルダ` |

## 実行の前提

- 作業は `.claude/rules/git-workflow.md` に従う。下の「PR の単位」ごとに Issue を起票し (`issue-create` skill)、`.agents/worktree/` 配下の worktree で実装し、PR を出して `pr-autoloop` で保守する。
- worktree での `uv run` は `.claude/rules/parallel-execution.md` に従う。テストが worktree のソースを読んでいることを、最初に次で確かめる。

  ```bash
  uv run python -c "import lorairo, pathlib; print(pathlib.Path(lorairo.__file__).resolve())"
  ```

  worktree 配下のパスが出なければ、`uv run --no-sync pytest -o pythonpath=<worktree>/src <worktree>/tests/...` の形で実行する。
- 各 Task の確認は、その Task のテストファイルだけを回す。PR を出す前に 1 度だけ、CI と同じ条件で回す。

  ```bash
  uv run pytest tests/unit/gui -m "not gui_show and not calls_real_webapi and not downloads_and_runs_model and not slow" --timeout=120 --timeout-method=thread -q
  uv run pytest tests/unit --ignore=tests/unit/gui -m "not gui_show and not calls_real_webapi and not downloads_and_runs_model and not slow" --timeout=120 --timeout-method=thread -q
  uv run pytest tests/integration tests/bdd -m "not gui_show and not calls_real_webapi and not downloads_and_runs_model and not slow" --timeout=300 --timeout-method=thread -q
  uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/
  ```

### PR の単位

| PR | Task | 内容 | 依存 |
|---|---|---|---|
| A | 1 | 全画像に付けるタグを登録 worker に通す | なし |
| B | 2 | 走査の実行役 `FolderScanRunner` | なし |
| C | 3, 4, 5, 6 | ダイアログの組み直し、入口の名前、ADR | A, B |
| D | 7, 8 | 完了通知の統一、再検索、死にコードの削除 | C |

## File Structure

| ファイル | 役割 | 操作 |
|---|---|---|
| `src/lorairo/gui/widgets/folder_scan_runner.py` | フォルダ走査を背景スレッドで 1 本ずつ実行し、最新の結果だけを GUI スレッドに渡す | 新規 |
| `src/lorairo/gui/widgets/import_requests.py` | ダイアログの戻り値 `PairImportRequest` / `KohyaImportRequest` | 新規 |
| `src/lorairo/gui/widgets/import_pair_page.py` | 「画像とテキスト」のページ (全画像タグ欄、サブフォルダ表) | 新規 |
| `src/lorairo/gui/widgets/import_kohya_page.py` | 「学習に使ったデータセット」のページ (名前・版・親の版、フォルダ表、設定 JSON) | 新規 |
| `src/lorairo/gui/widgets/import_dialog.py` | 枠 (切り替え、フォルダ欄、確定)。2 ページを `QStackedWidget` に載せる | 新規 |
| `src/lorairo/gui/widgets/dataset_select_dialog.py` | 旧ダイアログ | 削除 (Task 5) |
| `src/lorairo/gui/workers/registration_worker.py` | `all_image_tags` の受け取りと付与 | 変更 |
| `src/lorairo/gui/services/worker_service.py` | `all_image_tags` の受け渡し。死にコードの削除 | 変更 |
| `src/lorairo/gui/controllers/dataset_controller.py` | 戻り値の型で経路を分ける。完了通知の受け取りを手放す | 変更 |
| `src/lorairo/gui/services/result_handler_service.py` | 2 経路の完了・失敗の受け取り | 変更 |
| `src/lorairo/gui/widgets/registration_summary_widget.py` | 学習データセットの結果と共通タグ件数の表示 | 変更 |
| `src/lorairo/gui/designer/SearchTab.ui` | 上段の帯を「取り込み…」ボタン 1 つにする | 変更 (+ `scripts/generate_ui.py`) |
| `src/lorairo/gui/tab/search_tab.py` | 帯の配線の付け替え、`set_dataset_path` の削除 | 変更 |
| `src/lorairo/gui/window/main_window.py` | メニュー名、ダイアログの呼び出し、完了時の再検索 | 変更 |
| `docs/decisions/0114-gui-one-screen-one-task.md` | 判断の物差しと取り込み画面の決定 | 新規 |

## Review Focus

仕様が含意しているが、放っておくとどの Task のテストも通らない入力・条件。各行のテストは括弧内の Task に入れてある。

1. 全画像タグ欄に区切りや空白だけを入れた (`" , ,, "`) → タグを 1 つも付けず、エラーにもならない (Task 1、Task 3)。
2. フォルダ欄を書き換え、走査が終わる前に確定した → ペア側は全画像タグだけが渡り、サブフォルダ表の値は渡らない。学習データセット側は「取り込む」が押せない (Task 3、Task 4)。
3. 作業を切り替えて戻った → 切り替える前に入れた値 (全画像タグ、トリガーワード、繰り返し回数) が残っている (Task 5)。
4. 走査の途中でダイアログを閉じた → スレッドが残らず、閉じた後に結果が届いても何も起きない (Task 2)。
5. 同じタグを全画像欄とサブフォルダ欄の両方に入れた → 画像には 1 回だけ付き、件数も 1 回だけ数える (Task 1)。

---

### Task 1: 全画像に付けるタグを登録 worker に通す

**Files:**
- Modify: `src/lorairo/gui/workers/registration_worker.py` (`DatabaseRegistrationResult`、`DatabaseRegistrationWorker.__init__`、`_execute_registration`)
- Modify: `src/lorairo/gui/services/worker_service.py` (`start_batch_registration_with_fsm`)
- Modify: `src/lorairo/gui/widgets/registration_summary_widget.py` (`show_result`)
- Test: `tests/unit/workers/test_database_related_workers.py`、`tests/unit/gui/services/test_worker_service.py`、`tests/unit/gui/widgets/test_registration_summary_widget.py`

**Interfaces:**
- Consumes: `db_manager.add_verbatim_manual_tag_batch(image_ids: list[int], tag: str) -> int` (既存)。
- Produces:
  - `DatabaseRegistrationWorker.__init__(self, directory: Path, db_manager, fsm, folder_tags: FolderCommonTags | None = None, all_image_tags: Sequence[str] = ())`
  - `DatabaseRegistrationResult.all_image_tag_added_count: int = 0`
  - `WorkerService.start_batch_registration_with_fsm(self, directory: Path, fsm: FileSystemManager, folder_tags: FolderCommonTags | None = None, all_image_tags: Sequence[str] = ()) -> str`
  - サマリー欄の件数表示: `folder_tag_added_count + all_image_tag_added_count > 0` のとき、末尾に ` · 共通タグ +{合計}` を足す。

- [ ] **Step 1: 失敗するテストを書く** (`tests/unit/workers/test_database_related_workers.py` に追加。既存の worker 用 fixture があればそれを使い、無ければ下の組み立てを使う)

```python
def _registration_worker(tmp_path, monkeypatch, *, folder_tags=None, all_image_tags=()):
    """画像 3 枚 (直下 1、sub 2) を ID 1..3 として登録したことにする worker を作る。"""
    paths = [tmp_path / "a.png", tmp_path / "sub" / "b.png", tmp_path / "sub" / "c.png"]
    db_manager = MagicMock()
    db_manager.add_verbatim_manual_tag_batch.side_effect = lambda ids, tag: len(ids)
    fsm = MagicMock()
    fsm.get_image_files.return_value = paths
    worker = DatabaseRegistrationWorker(
        tmp_path, db_manager, fsm, folder_tags=folder_tags, all_image_tags=all_image_tags
    )
    monkeypatch.setattr(worker, "_preload_associated_annotations", lambda files: {})
    monkeypatch.setattr(worker, "_build_tag_id_cache", lambda annotations: {})
    ids = iter([1, 2, 3])
    monkeypatch.setattr(worker, "_process_single_image_in_batch", lambda *a, **k: next(ids))
    return worker, db_manager


def test_all_image_tags_are_added_to_root_and_subfolder_images(tmp_path, monkeypatch):
    worker, db_manager = _registration_worker(tmp_path, monkeypatch, all_image_tags=("mychar", "1girl"))
    result = worker.execute()
    assert db_manager.add_verbatim_manual_tag_batch.call_args_list == [
        call([1, 2, 3], "mychar"),
        call([1, 2, 3], "1girl"),
    ]
    assert result.all_image_tag_added_count == 6
    assert result.folder_tag_added_count == 0


def test_blank_all_image_tags_add_nothing(tmp_path, monkeypatch):
    worker, db_manager = _registration_worker(tmp_path, monkeypatch, all_image_tags=("", "  "))
    result = worker.execute()
    db_manager.add_verbatim_manual_tag_batch.assert_not_called()
    assert result.all_image_tag_added_count == 0


def test_tag_in_both_all_and_folder_is_counted_once(tmp_path, monkeypatch):
    worker, db_manager = _registration_worker(
        tmp_path, monkeypatch, folder_tags={Path("sub"): ("mychar",)}, all_image_tags=("mychar",)
    )
    # 2 回目の同じタグは DB 側が「既に持っている」として 0 を返す
    db_manager.add_verbatim_manual_tag_batch.side_effect = [3, 0]
    result = worker.execute()
    assert result.all_image_tag_added_count + result.folder_tag_added_count == 3


def test_cancelled_registration_adds_no_all_image_tags(tmp_path, monkeypatch):
    worker, db_manager = _registration_worker(tmp_path, monkeypatch, all_image_tags=("mychar",))
    worker.cancel()
    result = worker.execute()
    assert result.cancelled is True
    db_manager.add_verbatim_manual_tag_batch.assert_not_called()
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/workers/test_database_related_workers.py -k "all_image_tag or both_all_and_folder" --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`TypeError: ... unexpected keyword argument 'all_image_tags'`)

- [ ] **Step 3: `DatabaseRegistrationWorker` に `all_image_tags` を実装する**

`__init__` で空白だけの要素を除き、順序を保って重複を落とした `tuple[str, ...]` として `self.all_image_tags` に持つ。`_execute_registration` のループで、`self.all_image_tags` が空でなければ `image_id is not None` の ID を登録順に集める。ループの後、全画像タグを先に、サブフォルダの共通タグを後に付ける。付与は既存の `_apply_folder_common_tags` と同じ扱いにする (保存に失敗したらエラーレコードを残し、登録結果は残す)。中断時は付けない。結果の `all_image_tag_added_count` に件数を入れる。

- [ ] **Step 4: `WorkerService.start_batch_registration_with_fsm` に `all_image_tags` を足し、worker に渡す。** テストを `tests/unit/gui/services/test_worker_service.py` に 1 本足す。

```python
def test_start_batch_registration_passes_all_image_tags(worker_service, tmp_path, monkeypatch):
    created = {}

    def fake_worker(directory, db_manager, fsm, folder_tags=None, all_image_tags=()):
        created["all_image_tags"] = tuple(all_image_tags)
        return MagicMock()

    monkeypatch.setattr("lorairo.gui.services.worker_service.DatabaseRegistrationWorker", fake_worker)
    worker_service.worker_manager.start_worker = MagicMock(return_value=True)
    worker_service.start_batch_registration_with_fsm(tmp_path, MagicMock(), all_image_tags=("mychar",))
    assert created["all_image_tags"] == ("mychar",)
```

(`worker_service` はこのテストファイルの既存 fixture の名前に合わせる。)

- [ ] **Step 5: サマリー欄に共通タグの件数を出す。** テストを `tests/unit/gui/widgets/test_registration_summary_widget.py` に足す。

```python
def test_counts_label_shows_common_tag_total(qtbot):
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    result = DatabaseRegistrationResult(3, 0, 0, [], 1.0, directory=Path("d"))
    result.folder_tag_added_count = 2
    result.all_image_tag_added_count = 6
    widget.show_result(result)
    assert widget._counts_label.text().endswith(" · 共通タグ +8")


def test_counts_label_omits_common_tags_when_zero(qtbot):
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(DatabaseRegistrationResult(3, 0, 0, [], 1.0, directory=Path("d")))
    assert "共通タグ" not in widget._counts_label.text()
```

- [ ] **Step 6: 通ることを確かめる**

Run: `uv run pytest tests/unit/workers/test_database_related_workers.py tests/unit/gui/services/test_worker_service.py tests/unit/gui/widgets/test_registration_summary_widget.py --timeout=120 --timeout-method=thread -q`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add src/lorairo/gui/workers/registration_worker.py src/lorairo/gui/services/worker_service.py src/lorairo/gui/widgets/registration_summary_widget.py tests/unit/workers/test_database_related_workers.py tests/unit/gui/services/test_worker_service.py tests/unit/gui/widgets/test_registration_summary_widget.py
git commit -m "feat(import): 全画像に付けるタグを登録 worker に通す"
```

---

### Task 2: 走査の実行役 `FolderScanRunner`

**Files:**
- Create: `src/lorairo/gui/widgets/folder_scan_runner.py`
- Test: `tests/unit/gui/widgets/test_folder_scan_runner.py`

**Interfaces:**
- Consumes: `LoRAIroWorkerBase` (`src/lorairo/gui/workers/base.py`)。
- Produces:

```python
ScanFunction = Callable[[Path, Callable[[], None]], object]
"""(走査するフォルダ, キャンセルされていたら例外を出す関数) -> 走査結果。"""


class FolderScanRunner(QObject):
    scan_finished = Signal(object, object)  # (directory: Path, result: object)。最新の走査だけが出す
    scan_failed = Signal(object, str)       # (directory: Path, message: str)。最新の走査だけが出す

    def __init__(self, scan: ScanFunction, operation_type: str, parent: QObject | None = None) -> None: ...
    def start(self, directory: Path) -> None: ...   # 進行中の走査を捨てて新しく始める
    def invalidate(self) -> None: ...               # 進行中の走査の結果を捨てる (新しくは始めない)
    @property
    def is_scanning(self) -> bool: ...
    @property
    def scanning_directory(self) -> Path | None: ...
    def shutdown(self, wait_ms: int = 5000) -> None: ...  # 全スレッドを止めて待つ。以後 signal を出さない
```

- [ ] **Step 1: 失敗するテストを書く**

```python
def test_emits_result_for_started_directory(qtbot, tmp_path):
    runner = FolderScanRunner(lambda directory, check: ["x"], "test_scan")
    with qtbot.waitSignal(runner.scan_finished, timeout=5000) as blocker:
        runner.start(tmp_path)
    assert blocker.args == [tmp_path, ["x"]]
    assert runner.is_scanning is False
    runner.shutdown()


def test_only_latest_scan_reports(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        if directory.name == "old":
            gate.wait(5)
        return directory.name

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path / "old")
    with qtbot.waitSignal(runner.scan_finished, timeout=5000):
        runner.start(tmp_path / "new")
    gate.set()
    runner.shutdown()
    assert results == ["new"]


def test_os_error_is_reported_as_failure(qtbot, tmp_path):
    def scan(directory, check):
        raise PermissionError("denied")

    runner = FolderScanRunner(scan, "test_scan")
    with qtbot.waitSignal(runner.scan_failed, timeout=5000) as blocker:
        runner.start(tmp_path)
    assert blocker.args[0] == tmp_path
    assert "PermissionError" in blocker.args[1]
    runner.shutdown()


def test_invalidate_drops_running_result(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        gate.wait(5)
        return "late"

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path)
    runner.invalidate()
    assert runner.is_scanning is False
    gate.set()
    runner.shutdown()
    assert results == []


def test_shutdown_stops_threads_and_silences_signals(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        gate.wait(5)
        check()
        return "late"

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path)
    gate.set()
    runner.shutdown()
    assert results == []
    assert runner.is_scanning is False
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_folder_scan_runner.py --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`ModuleNotFoundError: lorairo.gui.widgets.folder_scan_runner`)

- [ ] **Step 3: `FolderScanRunner` を実装する**

スレッドの立て方・止め方は、`dataset_select_dialog.py` の `_start_kohya_scan_worker` / `_on_scan_thread_finished` / `_stop_scan_workers` の現行の作りを移す (専用 `QThread`、`moveToThread`、モジュール変数での参照保持、世代番号、協調キャンセル、共通の締め切りでの待機)。変える点は次の 3 つだけ。

1. 世代番号は worker 自身が持ち、結果と一緒に返す。`lambda` での中継をやめ、worker の `finished` / `error_occurred` を runner の `@Slot` に直接つなぐ (runner は GUI スレッドに居るので、配送は自動で GUI スレッドになる)。
2. `QThread.finished` も runner の `@Slot` で受け、終了済みのスレッドの参照をそこで外す。
3. `scan` が `OSError` を出したら、`scan_failed` に `f"{type(e).__name__}"` を含む文を渡す。キャンセルは失敗として出さない。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_folder_scan_runner.py --timeout=60 --timeout-method=thread -q`
Expected: PASS (5 件)

- [ ] **Step 5: Commit**

```bash
git add src/lorairo/gui/widgets/folder_scan_runner.py tests/unit/gui/widgets/test_folder_scan_runner.py
git commit -m "refactor(import): フォルダ走査の実行役を FolderScanRunner にまとめる"
```

---

### Task 3: ペアのページ `PairImportPage` と戻り値の型

**Files:**
- Create: `src/lorairo/gui/widgets/import_requests.py`
- Create: `src/lorairo/gui/widgets/import_pair_page.py`
- Test: `tests/unit/gui/widgets/test_import_pair_page.py`

**Interfaces:**
- Consumes: `FolderScanRunner` (Task 2)、`list_image_subfolders` / `parse_common_tags` / `ImageSubfolder` (`src/lorairo/services/folder_common_tags.py`)。
- Produces:

```python
# import_requests.py
@dataclass(frozen=True)
class PairImportRequest:
    directory: Path
    all_image_tags: tuple[str, ...] = ()
    folder_tags: dict[Path, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class KohyaImportRequest:
    directory: Path
    dataset_name: str
    version_name: str = ""
    config_files: tuple[Path, ...] = ()
    folder_overrides: tuple[FolderOverride, ...] | None = None
    parent_version_id: int | None = None


ImportRequest = PairImportRequest | KohyaImportRequest

# import_pair_page.py
class PairImportPage(QWidget):
    state_changed = Signal()

    def __init__(self, parent: QWidget | None = None, *, subfolder_scanner: Callable[[Path], Sequence[ImageSubfolder]] | None = None) -> None: ...
    def set_directory(self, directory: Path | None) -> None: ...   # 変わったら走査をやり直す
    def is_ready(self) -> bool: ...                                # ペア側は常に True (走査中でも確定できる)
    def build_request(self, directory: Path) -> PairImportRequest: ...
    def summary_text(self) -> str: ...
    def shutdown(self) -> None: ...
    # 部品 (テストと枠から触る公開属性)
    all_tags_edit: QLineEdit
    folder_table: QTableWidget
    folder_section: QWidget    # サブフォルダ表とそのラベルを包む。サブフォルダが 0 個なら非表示
```

- [ ] **Step 1: 失敗するテストを書く**

```python
SUBFOLDERS = [ImageSubfolder(Path("outdoor"), 52), ImageSubfolder(Path("school"), 32)]


def _page(qtbot, subfolders):
    page = PairImportPage(subfolder_scanner=lambda directory: subfolders)
    qtbot.addWidget(page)
    page.show()
    return page


def test_all_tags_field_is_visible_without_subfolders(qtbot, tmp_path):
    page = _page(qtbot, [])
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    assert page.all_tags_edit.isVisibleTo(page)
    assert not page.folder_section.isVisibleTo(page)


def test_subfolder_table_lists_scanned_folders(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    assert page.folder_section.isVisibleTo(page)
    assert page.folder_table.item(0, 0).text() == "outdoor"


def test_request_carries_all_tags_and_filled_folder_tags(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.all_tags_edit.setText("mychar, 1girl")
    page.folder_table.item(0, 2).setText("outdoors")
    request = page.build_request(tmp_path)
    assert request == PairImportRequest(
        directory=tmp_path,
        all_image_tags=("mychar", "1girl"),
        folder_tags={Path("outdoor"): ("outdoors",)},
    )


def test_separator_only_all_tags_become_empty(qtbot, tmp_path):
    page = _page(qtbot, [])
    page.all_tags_edit.setText(" , ,, ")
    assert page.build_request(tmp_path).all_image_tags == ()


def test_folder_tags_are_dropped_when_table_is_for_another_directory(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.all_tags_edit.setText("mychar")
    page.folder_table.item(0, 2).setText("outdoors")
    request = page.build_request(tmp_path / "elsewhere")
    assert request.all_image_tags == ("mychar",)
    assert request.folder_tags == {}
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_pair_page.py --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: `import_requests.py` と `PairImportPage` を実装する**

走査は `FolderScanRunner` を 1 つ持って行う。`subfolder_scanner` が渡されなければ `list_image_subfolders(directory, cancel_check=check)` を使う。全画像タグは `parse_common_tags` で解釈する。`is_scanning()` を公開メソッドとして足す (テストと枠の要約表示が使う)。表の列と編集のしかたは旧ダイアログの `folder_table` と同じにし、列名は Global Constraints の表のとおりにする。`summary_text()` は、走査済みなら `"{合計枚数} 枚を取り込みます。"` を返し、走査中は `"フォルダをスキャン中..."`、未走査は空文字を返す (合計枚数はサブフォルダ分だけでなく直下の画像も含むので、走査結果に直下の枚数が無い場合は枚数を出さず `"取り込みます。"` とする)。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_pair_page.py --timeout=60 --timeout-method=thread -q`
Expected: PASS (5 件)

- [ ] **Step 5: Commit**

```bash
git add src/lorairo/gui/widgets/import_requests.py src/lorairo/gui/widgets/import_pair_page.py tests/unit/gui/widgets/test_import_pair_page.py
git commit -m "feat(import): 画像とテキストの取り込みページを追加する"
```

---

### Task 4: 学習データセットのページ `KohyaImportPage`

**Files:**
- Create: `src/lorairo/gui/widgets/import_kohya_page.py`
- Test: `tests/unit/gui/widgets/test_import_kohya_page.py`

**Interfaces:**
- Consumes: `FolderScanRunner` (Task 2)、`KohyaImportRequest` (Task 3)、`scan_kohya_directory` / `summarize_folder` / `FolderOverride` / `FolderScanSummary` (既存)。
- Produces:

```python
FolderScanEntry = tuple[str, int, FolderScanSummary]   # 旧ダイアログと同じ (フォルダ名, 繰り返し, 要約)
ParentVersionEntry = tuple[int, str]                   # (version_id, version_name)


class KohyaImportPage(QWidget):
    state_changed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        parent_versions_by_dataset: Mapping[str, Sequence[ParentVersionEntry]] | None = None,
        folder_scanner: Callable[[Path], Sequence[FolderScanEntry]] | None = None,
    ) -> None: ...
    def set_directory(self, directory: Path | None) -> None: ...
    def is_scanning(self) -> bool: ...
    def is_ready(self) -> bool: ...     # 名前あり、走査済み、取り込むフォルダが 1 つ以上
    def build_request(self, directory: Path) -> KohyaImportRequest: ...
    def summary_text(self) -> str: ...
    def unset_trigger_count(self) -> int: ...   # 取り込む行のうちトリガーワードが空の数
    def shutdown(self) -> None: ...
    dataset_name_edit: QLineEdit
    version_name_edit: QLineEdit
    parent_version_combo: QComboBox
    folder_table: QTableWidget          # 列は旧 _K_HEADERS と同じ
    unset_trigger_label: QLabel         # 0 のとき非表示
    config_list: QListWidget
    add_config_button: QPushButton
    remove_config_button: QPushButton
```

- 旧ダイアログの次の部分は、動作を変えずにこのページへ移す: `_setup_kohya_table`、`_fill_kohya_row`、`adopt_trigger`、`_collect_folder_overrides`、`_kohya_table_is_current`、`_kohya_summary_text`、親の版の候補 (`_refresh_parent_version_combo`、`selected_parent_version_id`)、設定 JSON の追加・削除、フォルダ名からのデータセット名の自動入力。
- 親の版の候補は辞書だけを受け取る。旧ダイアログの `parent_versions_provider` と「列をそのまま渡す」形 (`_direct_parent_versions`) は移さない (`src/` に使い手がいない)。

- [ ] **Step 1: 失敗するテストを書く**

```python
def _summary(images: int, without_text: int, candidate: str | None) -> FolderScanSummary:
    """既存の FolderScanSummary を、このテストに要る 3 値だけ変えて作る。"""
    ...  # test_dataset_select_dialog.py の同等の補助関数を移す


ENTRIES = [
    ("10_mychar", 10, _summary(84, 0, "mychar")),
    ("5_mychar_alt", 5, _summary(36, 2, "mychar alt")),
]


def _page(qtbot, entries=ENTRIES, versions=None):
    page = KohyaImportPage(parent_versions_by_dataset=versions, folder_scanner=lambda directory: entries)
    qtbot.addWidget(page)
    page.show()
    return page


def _scanned(qtbot, page, directory):
    page.set_directory(directory)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == len(ENTRIES), timeout=5000)


def test_not_ready_while_scanning_or_without_name(qtbot, tmp_path):
    page = _page(qtbot)
    assert page.is_ready() is False
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.dataset_name_edit.text() == "mychar"
    assert page.is_ready() is True
    page.dataset_name_edit.setText("")
    assert page.is_ready() is False


def test_candidates_are_not_adopted_until_pressed(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.unset_trigger_count() == 2
    assert page.unset_trigger_label.isVisibleTo(page)
    assert page.unset_trigger_label.text() == "トリガーワード未設定: 2 フォルダ"
    page.adopt_trigger(0)
    assert page.unset_trigger_count() == 1
    assert page.unset_trigger_label.text() == "トリガーワード未設定: 1 フォルダ"


def test_unset_label_hides_when_all_set(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    page.adopt_trigger(0)
    page.adopt_trigger(1)
    assert not page.unset_trigger_label.isVisibleTo(page)


def test_excluded_folders_do_not_count_as_unset(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    page.folder_table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
    assert page.unset_trigger_count() == 1


def test_request_carries_overrides_and_parent_version(qtbot, tmp_path):
    page = _page(qtbot, versions={"mychar": [(7, "v01")]})
    _scanned(qtbot, page, tmp_path / "mychar")
    page.adopt_trigger(0)
    page.parent_version_combo.setCurrentIndex(page.parent_version_combo.findData(7))
    request = page.build_request(tmp_path / "mychar")
    assert request.dataset_name == "mychar"
    assert request.parent_version_id == 7
    assert [o.trigger_word for o in request.folder_overrides] == ["mychar", None]


def test_overrides_are_none_when_table_is_for_another_directory(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.build_request(tmp_path / "elsewhere").folder_overrides is None


def test_adding_config_json_lists_it(qtbot, tmp_path):
    page = _page(qtbot)
    config = tmp_path / "train.json"
    config.write_text("{}", encoding="utf-8")
    page.add_config_file(config)
    assert page.build_request(tmp_path).config_files == (config,)
```

(`FolderOverride` の欄名は `src/lorairo/services/dataset_import_service.py` の定義に合わせる。空のトリガーワードが `None` か空文字かも、旧ダイアログの `_collect_folder_overrides` が返す値に合わせる。)

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_kohya_page.py --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: `KohyaImportPage` を実装する**

走査は `FolderScanRunner` を 1 つ持ち、`folder_scanner` が渡されなければ旧 `_scan_kohya_folders` と同じ走査 (`scan_kohya_directory` + `summarize_folder`) を使う。`unset_trigger_label` の色は警告の配色 (`theme.WARN_SOFT` / `theme.WARN_BORDER`) にする。設定 JSON の欄は、ラベルを `Kohya 設定 JSON (任意。版に学習設定として保存します)` とし、追加しても作業は切り替わらない。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_kohya_page.py --timeout=60 --timeout-method=thread -q`
Expected: PASS (7 件)

- [ ] **Step 5: Commit**

```bash
git add src/lorairo/gui/widgets/import_kohya_page.py tests/unit/gui/widgets/test_import_kohya_page.py
git commit -m "feat(import): 学習データセットの取り込みページを追加する"
```

---

### Task 5: 枠 `ImportDialog` と、旧ダイアログからの切り替え

**Files:**
- Create: `src/lorairo/gui/widgets/import_dialog.py`
- Delete: `src/lorairo/gui/widgets/dataset_select_dialog.py`、`tests/unit/gui/widgets/test_dataset_select_dialog.py`
- Modify: `src/lorairo/gui/controllers/dataset_controller.py` (`select_and_register_images`、`_start_dataset_import`、`_start_batch_registration`)
- Modify: `src/lorairo/gui/window/main_window.py` (`select_dataset_directory`、`_populate_file_menu` の `actionRegisterImages`)
- Modify: `tests/unit/gui/controllers/test_dataset_controller.py`、`tests/unit/gui/widgets/test_ds_no_scroll_combo_box.py`、`tests/unit/test_file_system_manager.py` 相当 (旧ダイアログを import している箇所)、`tests/bdd/steps/test_folder_common_tags.py`
- Test: `tests/unit/gui/widgets/test_import_dialog.py`

**Interfaces:**
- Consumes: `PairImportPage` (Task 3)、`KohyaImportPage` (Task 4)、`ImportRequest` (Task 3)、`DsSegmentedControl` (`value_changed = Signal(str)`、`value()`、`set_value(str)`)、`start_batch_registration_with_fsm(..., all_image_tags=...)` (Task 1)。
- Produces:

```python
MODE_PAIR = "pair"
MODE_KOHYA = "kohya"


class ImportDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        parent_versions_by_dataset: Mapping[str, Sequence[tuple[int, str]]] | None = None,
        subfolder_scanner: Callable[[Path], Sequence[ImageSubfolder]] | None = None,
        folder_scanner: Callable[[Path], Sequence[FolderScanEntry]] | None = None,
    ) -> None: ...
    def request(self) -> ImportRequest | None: ...     # フォルダ未入力なら None
    @classmethod
    def get_request(cls, parent: QWidget | None = None, *, parent_versions_by_dataset=None) -> ImportRequest | None: ...
    mode_control: DsSegmentedControl
    directory_edit: QLineEdit
    browse_button: QPushButton
    pair_page: PairImportPage
    kohya_page: KohyaImportPage
    summary_label: QLabel
    button_box: QDialogButtonBox      # Ok の文言は「取り込む」
```

- `DatasetController.select_and_register_images(self, dialog_callback: Callable[[], ImportRequest | None]) -> None`。`KohyaImportRequest` なら `_start_dataset_import`、`PairImportRequest` なら `_start_batch_registration(request.directory, request.folder_tags, request.all_image_tags)`。`Path` だけを受け取る旧い形は受け付けない。
- `_start_dataset_import` の `start_dataset_import` 呼び出しは 1 つにし、`parent_version_id=request.parent_version_id` を常に渡す。
- `MainWindow.select_dataset_directory` は `select_import_request(self) -> ImportRequest | None` に名前を変える。
- メニュー項目 `actionRegisterImages` の文言は `取り込み…` (ショートカット Ctrl+I はそのまま)。

- [ ] **Step 1: 失敗するテストを書く** (`tests/unit/gui/widgets/test_import_dialog.py`)

```python
def _dialog(qtbot, **kwargs):
    kwargs.setdefault("subfolder_scanner", lambda directory: [])
    kwargs.setdefault("folder_scanner", lambda directory: ENTRIES)   # Task 4 のテストと同じ 2 フォルダ
    dialog = ImportDialog(**kwargs)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def test_opens_on_pair_page_and_hides_kohya_fields(qtbot):
    dialog = _dialog(qtbot)
    assert dialog.windowTitle() == "取り込み"
    assert dialog.mode_control.value() == MODE_PAIR
    assert dialog.pair_page.all_tags_edit.isVisibleTo(dialog)
    assert not dialog.kohya_page.dataset_name_edit.isVisibleTo(dialog)
    assert dialog.button_box.button(QDialogButtonBox.StandardButton.Ok).text() == "取り込む"


def test_switching_mode_swaps_visible_fields(qtbot):
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    assert dialog.kohya_page.dataset_name_edit.isVisibleTo(dialog)
    assert not dialog.pair_page.all_tags_edit.isVisibleTo(dialog)


def test_ok_is_disabled_without_directory(qtbot):
    dialog = _dialog(qtbot)
    ok = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert ok.isEnabled() is False
    assert dialog.request() is None


def test_pair_request_is_available_before_scan_finishes(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.pair_page.all_tags_edit.setText("mychar")
    dialog.directory_edit.setText(str(tmp_path))
    ok = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert ok.isEnabled() is True
    assert dialog.request() == PairImportRequest(directory=tmp_path, all_image_tags=("mychar",))


def test_kohya_ok_waits_for_scan(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    ok = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
    qtbot.waitUntil(ok.isEnabled, timeout=5000)
    assert isinstance(dialog.request(), KohyaImportRequest)


def test_values_survive_mode_round_trip(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.pair_page.all_tags_edit.setText("mychar")
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: dialog.kohya_page.folder_table.rowCount() == 2, timeout=5000)
    dialog.kohya_page.adopt_trigger(0)
    dialog.mode_control.set_value(MODE_PAIR)
    dialog.mode_control.set_value(MODE_KOHYA)
    assert dialog.pair_page.all_tags_edit.text() == "mychar"
    assert dialog.kohya_page.unset_trigger_count() == 1


def test_closing_during_scan_leaves_no_running_scan(qtbot, tmp_path):
    gate = threading.Event()

    def slow_scanner(directory):
        gate.wait(5)
        return []

    dialog = _dialog(qtbot, subfolder_scanner=slow_scanner)
    dialog.directory_edit.setText(str(tmp_path))
    dialog.directory_edit.editingFinished.emit()
    gate.set()
    dialog.reject()
    assert dialog.pair_page.is_scanning() is False
    assert dialog.kohya_page.is_scanning() is False
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_dialog.py --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: `ImportDialog` を実装する**

上から、切り替え (`DsSegmentedControl`、選択肢は `(MODE_PAIR, "画像とテキスト")` と `(MODE_KOHYA, "学習に使ったデータセット")`)、フォルダ欄と「参照...」、`QStackedWidget` (2 ページ)、`summary_label`、ボタンの順に置く。フォルダの走査は、入力の確定時 (`editingFinished`) と「参照...」で選んだときに、表示中のページに対してだけ始める。ページを切り替えたとき、そのページの走査がいまのフォルダに対して済んでいなければ始める。「取り込む」は、フォルダが入っていて、表示中のページの `is_ready()` が真のときだけ押せる。`accept` / `reject` / `closeEvent` で両ページの `shutdown()` を呼ぶ。最小幅は 720 にする。

- [ ] **Step 4: `DatasetController` と `MainWindow` を新しい型に切り替える。** `tests/unit/gui/controllers/test_dataset_controller.py` の該当テストを書き換える。

```python
def test_pair_request_starts_registration_with_all_image_tags(controller, tmp_path):
    request = PairImportRequest(tmp_path, all_image_tags=("mychar",), folder_tags={Path("sub"): ("a",)})
    controller.select_and_register_images(lambda: request)
    controller.worker_service.start_batch_registration_with_fsm.assert_called_once_with(
        tmp_path, controller.file_system_manager, folder_tags={Path("sub"): ("a",)}, all_image_tags=("mychar",)
    )
    controller.worker_service.start_dataset_import.assert_not_called()


def test_kohya_request_starts_dataset_import_once(controller, tmp_path):
    request = KohyaImportRequest(tmp_path, dataset_name="mychar", parent_version_id=7)
    controller.select_and_register_images(lambda: request)
    controller.worker_service.start_dataset_import.assert_called_once_with(
        tmp_path, "mychar", "", [], controller.file_system_manager, None, parent_version_id=7
    )
    controller.worker_service.start_batch_registration_with_fsm.assert_not_called()


def test_cancelled_dialog_starts_nothing(controller):
    controller.select_and_register_images(lambda: None)
    controller.worker_service.start_batch_registration_with_fsm.assert_not_called()
    controller.worker_service.start_dataset_import.assert_not_called()
```

(`controller` は、`worker_service` と `file_system_manager` を `MagicMock` にした既存 fixture の名前に合わせる。)

- [ ] **Step 5: 旧ダイアログと、そのテストを削除する。** 旧テストのうち、新しいテスト (Task 2〜5) に対応するものが無い振る舞いが残っていないかを、旧テストの関数名の一覧で確かめる。残っていれば、対応するページのテストに公開された振る舞いとして足す。内部属性 (`_scan_runners`、`_scan_generation` など) を見ていたテストは移さない。`tests/bdd/steps/test_folder_common_tags.py` と、旧ダイアログを import している残りのテストを、新しい部品に付け替える。

Run: `grep -rn "dataset_select_dialog\|DatasetSelectDialog\|DatasetSelection\|kohya_check\|select_dataset_directory" src tests`
Expected: 出力なし

- [ ] **Step 6: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_import_dialog.py tests/unit/gui/widgets/test_import_pair_page.py tests/unit/gui/widgets/test_import_kohya_page.py tests/unit/gui/controllers/test_dataset_controller.py tests/unit/gui/window tests/bdd -k "import or dataset_controller or main_window or common_tags" --timeout=120 --timeout-method=thread -q`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add -A src/lorairo/gui tests
git commit -m "refactor(import): 取り込みダイアログを作業の切り替え式に組み直す"
```

---

### Task 6: 検索タブ上段の帯を「取り込み…」ボタンに置き換え、ADR を書く

**Files:**
- Modify: `src/lorairo/gui/designer/SearchTab.ui` (`frameDatasetSelector`)
- Regenerate: `src/lorairo/gui/designer/SearchTab_ui.py` (`uv run python scripts/generate_ui.py`)
- Modify: `src/lorairo/gui/tab/search_tab.py` (`_connect_entry_signals`、`_on_select_dataset_clicked`、`_on_settings_clicked`、`set_dataset_path`、`settings_requested`)
- Modify: `src/lorairo/gui/window/main_window.py` (`_setup_search_tab` のボタン文言の上書き、`_update_project_indicator` の `set_dataset_path` 呼び出し、`settings_requested` の接続)
- Create: `docs/decisions/0114-gui-one-screen-one-task.md`
- Test: `tests/unit/gui/tab/test_search_tab.py`

**Interfaces:**
- Produces:
  - `SearchTab.ui` の `frameDatasetSelector` は、ボタン `pushButtonImport` (文言 `取り込み…`、ツールチップ `画像とテキスト、または学習に使ったデータセットを取り込みます`) だけを持つ。`labelDataset`、`lineEditDatasetPath`、`pushButtonSelectDataset`、`pushButtonSettings` は無くなる。
  - `SearchTabWidget.import_requested = Signal()` (旧 `dataset_selection_requested` の名前を変える)。
  - `SearchTabWidget.set_dataset_path` と `SearchTabWidget.settings_requested` は無くなる。設定は「ツール」メニュー (Ctrl+,) から開く。

- [ ] **Step 1: 失敗するテストを書く** (`tests/unit/gui/tab/test_search_tab.py`。タブの生成は既存 fixture を使う)

```python
def test_import_button_emits_import_requested(qtbot, search_tab):
    assert search_tab.pushButtonImport.text() == "取り込み…"
    with qtbot.waitSignal(search_tab.import_requested, timeout=1000):
        search_tab.pushButtonImport.click()


def test_old_dataset_bar_widgets_are_gone(search_tab):
    for name in ("lineEditDatasetPath", "pushButtonSelectDataset", "pushButtonSettings", "labelDataset"):
        assert not hasattr(search_tab, name)
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/tab/test_search_tab.py -k "import_button or old_dataset_bar" --timeout=60 --timeout-method=thread -q`
Expected: FAIL (`AttributeError: ... pushButtonImport`)

- [ ] **Step 3: `.ui` を直して再生成し、タブと `MainWindow` の配線を付け替える**

Run: `uv run python scripts/generate_ui.py`

`MainWindow` では、`search_tab.import_requested` を `select_and_process_dataset` につなぎ、ボタン文言の上書き (`select_btn.setText("画像を登録…")`) と `set_dataset_path` の呼び出しを削る。プロジェクト名はウィンドウの題と `labelDbInfo` に出ているので、パスの表示は足さない。

Run: `grep -rn "dataset_selection_requested\|set_dataset_path\|pushButtonSelectDataset\|pushButtonSettings\|settings_requested\|lineEditDatasetPath" src tests`
Expected: 出力なし

- [ ] **Step 4: ADR 0114 を書く**

番号は、着手時に全ブランチを見て空いていることを確かめる (`git log --all --name-only --format= -- docs/decisions | sort -u | tail`)。使われていたら次の番号にする。frontmatter は `type: ADR`、`status: Accepted`、`timestamp` は着手日。本文は次を持つ。

- Context: 設計書 §1 と §2.1 の要点 (継ぎ足しで 2 つの作業が 1 画面に同居した)。
- Decision: 設計書 §8.1 の 5 つの物差し。取り込みは 1 つのダイアログで作業を切り替える形にする。
- Rationale: 採らなかった 2 案 (入口を 2 つに分ける、フォルダから自動で見分ける) と理由。
- Consequences: 互換の別名を残さないのでテストの書き直しが要る。後から別の画面を直すときも同じ物差しで決める。

個別の Issue 番号は本文に散らさず、Related にだけ置く。書いたら索引を再生成する。

Run: `make adr-index && make adr-okf`
Expected: 検証が通り、`docs/decisions/README.md` と `index.md` に 0114 が入る

- [ ] **Step 5: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/tab/test_search_tab.py tests/unit/gui/window --timeout=120 --timeout-method=thread -q`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add -A src/lorairo/gui tests docs/decisions
git commit -m "refactor(gui): 検索タブ上段の帯を取り込みボタンに置き換える"
```

---

### Task 7: 2 経路の完了・失敗の知らせをそろえる

**Files:**
- Modify: `src/lorairo/gui/widgets/registration_summary_widget.py` (`show_dataset_import_result` を追加)
- Modify: `src/lorairo/gui/services/result_handler_service.py` (`handle_dataset_import_finished`、`handle_import_error` を追加。`handle_batch_registration_finished` の `completion_signal` 引数を削除)
- Modify: `src/lorairo/gui/controllers/dataset_controller.py` (`_on_dataset_import_finished`、`_on_dataset_import_error`、`_on_batch_registration_finished`、`__init__` の接続を削除)
- Modify: `src/lorairo/gui/window/main_window.py` (`database_registration_completed` を削除。`_setup_worker_pipeline_signals` に `dataset_import_finished` / `dataset_import_error` の接続を追加。完了時に再検索)
- Test: `tests/unit/gui/widgets/test_registration_summary_widget.py`、`tests/unit/gui/services/test_result_handler_service.py`、`tests/unit/gui/controllers/test_dataset_controller.py`、`tests/unit/gui/window/test_main_window_coverage.py`、`tests/integration/gui/test_import_completion.py` (新規)

**Interfaces:**
- Consumes: `DatasetImportResult` (`dataset_id`、`version_id`、`folder_count`、`image_count`、`skipped_images`、`training_config_ids`、`images_without_text`)、`SearchTabWidget.load_images_from_db()` (既存。現在の条件で検索をやり直す)。
- Produces:
  - `RegistrationSummaryWidget.show_dataset_import_result(self, result: DatasetImportResult, dataset_name: str) -> None`
    - 見出し: `✓ 取り込み完了 — {dataset_name} · {image_count}枚`
    - 件数: `フォルダ {folder_count} · skip {skipped_images} · テキスト無し {images_without_text} · 学習設定 {len(training_config_ids)}`
    - 内訳の欄と中断の注記は隠す。
  - `IMPORT_DONE_MESSAGE = "取り込みが完了しました（検索タブで一覧を確認・ステージングできます）"` (`result_handler_service.py`。旧 `_REGISTRATION_DONE_MESSAGE` を置き換え、`dataset_controller.py` の直書き 2 箇所を無くす)
  - `ResultHandlerService.handle_dataset_import_finished(self, result: DatasetImportResult, dataset_name: str, status_bar: QStatusBar | None = None, summary_widget: RegistrationSummaryWidget | None = None) -> None`
  - `ResultHandlerService.handle_import_error(self, title: str, error_message: str) -> None`。2 経路とも `show_critical(self.parent, title, "取り込みに失敗しました。", detail=error_message)` で知らせる。題は `取り込みエラー`。
  - `MainWindow` の受け取り: `_on_dataset_import_finished(self, result: object)`、`_on_dataset_import_error(self, error_message: str)`。
  - データセット名は、完了時に `DatasetRepository` から `result.dataset_id` で引く。引けなければ `データセット #{dataset_id}` と出す。

- [ ] **Step 1: 失敗するテストを書く**

```python
# tests/unit/gui/widgets/test_registration_summary_widget.py
def test_shows_dataset_import_result(qtbot):
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show()
    result = DatasetImportResult(
        dataset_id=1, version_id=3, folder_count=3, image_count=132, skipped_images=1,
        training_config_ids=[9], images_without_text=14,
    )
    widget.show_dataset_import_result(result, "mychar")
    assert widget.isVisible()
    assert widget._header_label.text() == "✓ 取り込み完了 — mychar · 132枚"
    assert widget._counts_label.text() == "フォルダ 3 · skip 1 · テキスト無し 14 · 学習設定 1"
    assert not widget._detail_container.isVisibleTo(widget)


# tests/unit/gui/services/test_result_handler_service.py
def test_dataset_import_finished_goes_to_summary_and_status_bar():
    service = ResultHandlerService(parent=None)
    status_bar, summary = MagicMock(), MagicMock()
    result = MagicMock(spec=DatasetImportResult)
    service.handle_dataset_import_finished(result, "mychar", status_bar=status_bar, summary_widget=summary)
    summary.show_dataset_import_result.assert_called_once_with(result, "mychar")
    status_bar.showMessage.assert_called_once_with(IMPORT_DONE_MESSAGE, 8000)


def test_import_error_uses_one_dialog_shape(monkeypatch):
    shown = []
    monkeypatch.setattr(
        "lorairo.gui.services.result_handler_service.show_critical",
        lambda parent, title, text, detail=None: shown.append((title, text, detail)),
    )
    ResultHandlerService(parent=None).handle_import_error("取り込みエラー", "boom")
    assert shown == [("取り込みエラー", "取り込みに失敗しました。", "boom")]


# tests/unit/gui/controllers/test_dataset_controller.py
def test_controller_does_not_subscribe_to_import_results(controller):
    controller.worker_service.dataset_import_finished.connect.assert_not_called()
    controller.worker_service.dataset_import_error.connect.assert_not_called()
```

`tests/integration/gui/test_import_completion.py` (新規。`MainWindow` を組み立てる既存の統合テスト用 fixture を使う):

```python
def test_registration_completion_reruns_search(main_window, monkeypatch):
    calls = []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    main_window._on_batch_registration_finished(DatabaseRegistrationResult(1, 0, 0, [], 0.1, directory=Path("d")))
    assert calls == ["search"]
    assert main_window.registration_summary_widget.isVisibleTo(main_window)


def test_dataset_import_completion_reruns_search_without_popup(main_window, monkeypatch):
    calls, popups = [], []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    monkeypatch.setattr(
        "lorairo.gui.services.result_handler_service.show_information",
        lambda *a, **k: popups.append(a),
    )
    result = DatasetImportResult(
        dataset_id=999, version_id=1, folder_count=1, image_count=2, skipped_images=0, training_config_ids=[]
    )
    main_window._on_dataset_import_finished(result)
    assert calls == ["search"]
    assert popups == []
    assert "データセット #999" in main_window.registration_summary_widget._header_label.text()


def test_cancelled_registration_still_reruns_search(main_window, monkeypatch):
    calls = []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    result = DatabaseRegistrationResult(1, 0, 0, [], 0.1, directory=Path("d"), cancelled=True, total_count=5)
    main_window._on_batch_registration_finished(result)
    assert calls == ["search"]
```

- [ ] **Step 2: 失敗を確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_registration_summary_widget.py tests/unit/gui/services/test_result_handler_service.py tests/integration/gui/test_import_completion.py -k "dataset_import or import_error or reruns_search" --timeout=120 --timeout-method=thread -q`
Expected: FAIL (`AttributeError: ... show_dataset_import_result` など)

- [ ] **Step 3: サマリー欄、`ResultHandlerService`、`MainWindow` を実装し、`DatasetController` から受け取りを外す**

`MainWindow._on_batch_registration_finished` と `_on_dataset_import_finished` は、`ResultHandlerService` に渡した後で `self.search_tab.load_images_from_db()` と `selected_image_details_widget.refresh_dataset_usage()` 相当の読み直し (学習データセット側だけ。`SearchTabWidget.refresh_after_project_merge` が行っているのと同じ読み直し) を行う。失敗時は再検索しない。

- [ ] **Step 4: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/widgets/test_registration_summary_widget.py tests/unit/gui/services/test_result_handler_service.py tests/unit/gui/controllers/test_dataset_controller.py tests/unit/gui/window tests/integration/gui/test_import_completion.py --timeout=120 --timeout-method=thread -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add -A src/lorairo/gui tests
git commit -m "refactor(import): 2 経路の完了通知をサマリー欄にそろえ、完了後に検索をやり直す"
```

---

### Task 8: 取り込みまわりの死にコードを削る

**Files:**
- Modify: `src/lorairo/gui/services/worker_service.py`
- Modify: `src/lorairo/gui/window/main_window.py`
- Modify: 上を使っていたテスト (`tests/unit/gui/services/test_worker_service.py` ほか)

**Interfaces:**
- Produces (削るもの。削る前に、`src/` に呼び出しや接続が無いことを 1 つずつ grep で確かめる。`getattr` と文字列での参照も探す):

| 名前 | 場所 | 扱い |
|---|---|---|
| `WorkerService.start_batch_registration` (fsm なし) | `worker_service.py` | 削除。使っていたテストは `start_batch_registration_with_fsm` に書き換える |
| `WorkerService.dataset_import_started` | `worker_service.py` | 削除 (emit も) |
| `WorkerService.dataset_import_canceled` | `worker_service.py` | 削除 (終端の対応表からも外す)。取り込みはキャンセルを拒否するので発火しない |
| `WorkerService.cancel_annotation` 内の「取り込みはキャンセル不可」分岐 | `worker_service.py` | `cancel_annotation` に `src/` の呼び出しが無ければメソッドごと削除。あれば、分岐を `_is_uncancellable_job(worker_id: str) -> bool` に出して `cancel_job` と共用する |
| `MainWindow.database_registration_completed` | `main_window.py` | 削除 (Task 7 で `completion_signal` を外した残り) |

- [ ] **Step 1: 参照を確かめる**

Run:
```bash
for name in "start_batch_registration(" "dataset_import_started" "dataset_import_canceled" "cancel_annotation(" "database_registration_completed"; do
  echo "== $name"; grep -rn "$name" src | grep -v "def \|= Signal("
done
```
Expected: `start_batch_registration(` は `start_batch_registration_with_fsm(` を除くと 0 件。ほかも、定義と emit 以外は 0 件。1 件でも使い手が出たら、その名前は削らずに PR の説明へ理由を書く。

- [ ] **Step 2: 削除し、テストを書き換える。** 取り込みを途中で止められないことを守るテストは残す。

```python
def test_dataset_import_job_refuses_cancel(worker_service):
    assert worker_service.cancel_job("dataset_import_12345678") is False
```

- [ ] **Step 3: 通ることを確かめる**

Run: `uv run pytest tests/unit/gui/services/test_worker_service.py tests/unit/gui/window tests/integration/gui --timeout=300 --timeout-method=thread -q`
Expected: PASS

- [ ] **Step 4: PR を出す前に、「実行の前提」の CI と同じ条件のコマンドを 1 度だけ回す。**
Expected: 3 つの pytest がすべて PASS、Ruff の指摘なし

- [ ] **Step 5: Commit**

```bash
git add -A src/lorairo/gui tests
git commit -m "refactor(import): 取り込みまわりの未使用の入口と Signal を削る"
```

---

## 完了の確認 (全 PR のマージ後)

- [ ] `grep -rn "DatasetSelectDialog\|DatasetSelection\|kohya_check\|dataset_selection_requested\|database_registration_completed" src tests` が何も出さない。
- [ ] 実機 (Windows) で、次を確かめるための確認 Issue を起票する。未実施を確認済みと書かない。
  - 直下に画像があるフォルダで、全画像に付けるタグが全画像に付く。
  - 学習データセットを取り込むと、ポップアップが出ず、サマリー欄に結果が出て、一覧が更新される。
  - 作業を切り替えても、入れた値が残る。
- [ ] 設計書 §9 の「今回やらないが、見つけたこと」を Issue にする (取り込み後のトリガーワード編集、途中キャンセル、`trigger` の用語と保存先の 2 系統)。
