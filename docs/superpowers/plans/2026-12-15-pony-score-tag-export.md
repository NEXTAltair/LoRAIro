---
type: plan
title: Pony V7 美的スコアと score_N タグ書き出し 実装計画
description: iam-lib への PonyV7Aesthetic 追加と LoRAIro TXT エクスポートの品質タグ opt-in を、2 リポジトリ・タスク単位で実装する計画
timestamp: 2026-12-15
status: active
tags: [image-annotator-lib, export, score-labels, pony]
---

# Pony V7 美的スコアと score_N タグ書き出し 実装計画

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** iam-lib で Pony V7 美的スコア (数値 + `score_N` ラベル) を出し、LoRAIro の TXT エクスポートで利用者が選んだときだけ `score_N` をタグ列の最先頭に書き出す。

**Architecture:** iam-lib は既存 `ClipBaseAnnotator` / `CLIPLoader` を拡張し、Lightning checkpoint を読めるようにして `PonyV7Aesthetic` を追加する。ラベルは既存の score_labels 経路で LoRAIro の `ScoreLabel` に保存される。LoRAIro はエクスポートに `quality_tag_model: str | None` (models.name) を通し、翻訳まで終えた最終タグ列の先頭にそのモデルの label を置く。

**Tech Stack:** Python 3.12, PyTorch, transformers (HF CLIP), PySide6, SQLAlchemy, typer, pytest / pytest-qt

**Spec:** `docs/superpowers/specs/2026-12-11-pony-score-tag-export-design.md`

## Global Constraints

- ラベル式は参照実装と同一: `int(max(0.0, min(0.99, raw)) * 10)` → `f"score_{n}"` (値域 `score_0`〜`score_9`)。数値スコアは clamp しない。
- `SCORE_SCALE = {"aesthetic": ScoreScale((0.0, 1.0), higher_is_better=True)}`。
- 重み: `https://huggingface.co/purplesmartai/aesthetic-classifier/resolve/main/v2.ckpt`、`base_model = "openai/clip-vit-large-patch14"`、`activation_type = "ReLU"`、`final_activation_type` は書かない。重みは同梱しない (実行時ダウンロード)。
- `torch.load` は既定の `weights_only=True` のまま (`weights_only=False` を足さない)。
- `quality_tag_model` が `None` のとき、全エクスポート経路の出力 (ファイル内容・`ExportResult.summary()` のキー) は現状と完全に同じ。
- `score_N` は tagdb 変換・overlay・翻訳の後に挿入し、overlay の trigger よりも前 (最先頭) に置く。アンダースコアは保つ。
- JSON 形式の `tags` には挿入しない (`score_labels` は既存どおり構造化で入る)。preview / dry-run は対象外。
- タグ列に既存の `score_*` がある場合の特別処理はしない。
- iam-lib は `local_packages/image-annotator-lib` 内で直接ブランチを切って作業する (worktree だと editable install に反映されない)。LoRAIro 側は `.agents/worktree/` の worktree で作業する。
- mypy は `flock /tmp/lorairo-mypy.lock` で直列化し、型を変えたファイルに絞って実行する。全体の型チェックとテストは CI に任せる。

## Review Focus

1. 既存 CLIP scorer (ImprovedAesthetic / WaifuAesthetic) が missing-keys チェックで落ちないこと → Task L1 に、両者の実際のキー構成を模した state_dict でロードが通るテストを入れる。
2. 選んだモデルのラベルが無い画像 → タグなしで書き出し、`quality_tag_missing_ids` に入る (Task A2 のテスト)。
3. `txt_candidates` (複数候補形式) → `score_N` はタグ候補行の先頭だけに入り、キャプション候補行には入らない (Task A2 のテスト)。
4. 多言語出力 (`tag_languages=["canonical","ja"]`) → どの言語でも `score_N` が翻訳されず先頭に入る (Task A2 のテスト)。
5. 対象画像に score_labels が 1 件も無い → 品質タグのコンボは「付けない」だけになり、エクスポートは従来どおり (Task A4 のテスト)。

---

## Part 1: image-annotator-lib

作業場所: `/workspaces/LoRAIro/local_packages/image-annotator-lib`、ブランチ `feat/pony-v7-aesthetic` (`origin/main` から)。テストは同ディレクトリで `uv run pytest ...` (LoRAIro の Makefile では `make test-iam-lib`)。

### Task L1: CLIPLoader の Lightning checkpoint 対応と読み込み欠落の検出

**Files:**
- Modify: `src/image_annotator_lib/core/loaders/clip_loader.py`
- Test: `tests/unit/model_class/test_scorer_models.py` (既存の Issue #142 回帰テスト群の直後に追加)

**Interfaces:**
- Produces: `CLIPLoader._normalize_checkpoint(self, loaded: dict[str, Any]) -> dict[str, Any]`。`_create_clip_model_internal` が `torch.load` 直後に呼ぶ。
- Produces: `_create_and_load_classifier_head` は、ヘッド側の missing keys が 1 つでもあれば `ModelLoadError` を raise する。

- [ ] **Step 1: 失敗するテストを書く**

```python
@pytest.mark.unit
def test_normalize_checkpoint_unwraps_lightning_and_renames_model_prefix():
    loader = CLIPLoader("pony_v7_aesthetic", "cpu")
    w0 = torch.randn(1024, 768)
    ckpt = {
        "epoch": 3, "pytorch-lightning_version": "2.3.3",
        "state_dict": {
            "model.0.weight": w0, "model.0.bias": torch.zeros(1024),
            "model.3.weight": torch.zeros(512, 1024), "model.3.bias": torch.zeros(512),
            "model.6.weight": torch.zeros(1, 512), "model.6.bias": torch.zeros(1),
        },
    }
    sd = loader._normalize_checkpoint(ckpt)
    assert set(sd) == {f"layers.{i}.{p}" for i in (0, 3, 6) for p in ("weight", "bias")}
    assert torch.equal(sd["layers.0.weight"], w0)
    assert loader._infer_classifier_structure(sd) == [1024, 512]

@pytest.mark.unit
def test_normalize_checkpoint_passes_flat_state_dict_through():
    loader = CLIPLoader("ImprovedAesthetic", "cpu")
    flat = {"layers.0.weight": torch.zeros(2, 2)}
    assert loader._normalize_checkpoint(flat) is flat

@pytest.mark.unit
def test_pony_head_loads_all_weights_with_relu():
    # 正規化後の state_dict が Classifier([1024,512], ReLU) に欠落なく載る
    ...  # _create_and_load_classifier_head(input_size=768, hidden_sizes=[1024, 512],
         #   activation_type="ReLU", final_activation_type=None, ...) 後、
         #   state_dict()["layers.6.weight"] が入力と torch.equal

@pytest.mark.unit
def test_classifier_head_missing_keys_raises_model_load_error():
    # hidden_sizes=[1024, 512] のヘッドに {"layers.0.weight", "layers.0.bias"} だけを渡す
    with pytest.raises(ModelLoadError):
        loader._create_and_load_classifier_head(...)

@pytest.mark.unit
def test_improved_aesthetic_layout_passes_missing_keys_check():
    # ImprovedAesthetic の実キー構成: layers.{0,2,4,6,7}, hidden [1024,128,64,16]、activation なし
    # → 例外なくロードでき、layers.7.weight が入力と一致する
```

既存の `test_waifuaesthetic_classifier_loads_fc_weights` も missing-keys チェック下で通ること (WaifuAesthetic のレイアウト確認を兼ねる)。

- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/unit/model_class/test_scorer_models.py -k "normalize_checkpoint or pony_head or missing_keys or improved_aesthetic_layout" -v` → `AttributeError: _normalize_checkpoint` 等で FAIL
- [ ] **Step 3: 実装** — `_normalize_checkpoint`: トップレベルに dict 値の `state_dict` があれば取り出し、`^model\.(\d+)\.(weight|bias)$` のキーを `layers.\1.\2` へ読み替える。該当しなければ引数をそのまま返す。`_create_and_load_classifier_head` は `load_state_dict(..., strict=False)` の戻り値の `missing_keys` が空でなければ、欠落キーを含むメッセージで `ModelLoadError` を raise。
- [ ] **Step 4: 通過を確認** — 同じコマンドと `uv run pytest tests/unit/model_class/test_scorer_models.py` 全体が PASS
- [ ] **Step 5: Commit** — `feat: CLIPLoader で Lightning checkpoint を読み、重みの読み込み欠落をエラーにする`

### Task L2: PonyV7Aesthetic と設定・ADR

**Files:**
- Modify: `src/image_annotator_lib/core/base/clip.py` (`_format_predictions` にラベルのフックを追加)
- Modify: `src/image_annotator_lib/model_class/scorer_clip.py`
- Modify: `config/annotator_config.toml`、`src/image_annotator_lib/resources/system/annotator_config.toml`、`config/annotator_config-sample.toml`
- Modify: `docs/decisions/0002-score-model-output-contract.md` (補遺) — frontmatter を保ち、索引再生成が必要ならリポジトリの手順に従う
- Test: `tests/unit/model_class/test_scorer_models.py`

**Interfaces:**
- Consumes: Task L1 の Lightning 対応ローダー
- Produces: `ClipBaseAnnotator._generate_score_labels(self, score: float) -> list[str] | None` (既定 `None`)。`_format_predictions` は capabilities に `SCORE_LABELS` があるとき、その戻り値を `UnifiedAnnotationResult.score_labels` に入れる。
- Produces: `scorer_clip.pony_score_label(raw: float) -> str`、`class PonyV7Aesthetic(ClipBaseAnnotator)`、設定キー `[pony_v7_aesthetic]`

- [ ] **Step 1: 失敗するテストを書く**

```python
@pytest.mark.unit
@pytest.mark.parametrize(("raw", "label"), [
    (-0.5, "score_0"), (0.0, "score_0"), (0.0999, "score_0"), (0.1, "score_1"),
    (0.5, "score_5"), (0.7, "score_7"), (0.99, "score_9"), (1.0, "score_9"), (3.2, "score_9"),
])
def test_pony_score_label_matches_reference(raw, label):
    assert pony_score_label(raw) == label

@pytest.mark.unit
def test_pony_format_predictions_returns_raw_score_and_label(...):
    # ImprovedAesthetic の score_scales テストと同じモック構成。classifier が [[0.734]] を返す
    # → scores == {"aesthetic": pytest.approx(0.734)} (clamp なし)、score_labels == ["score_7"]、
    #   score_scales == {"aesthetic": ScoreScale((0.0, 1.0), higher_is_better=True)}

@pytest.mark.unit
def test_improved_aesthetic_still_returns_no_score_labels(...):
    # 既存 regression scorer は score_labels が None のまま
```

設定の整合: 既存の設定読み込みテストがあれば `pony_v7_aesthetic` が runtime / system の両方に存在し capabilities が一致することを確かめるケースを足す。

- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/unit/model_class/test_scorer_models.py -k "pony or improved_aesthetic_still" -v` → ImportError で FAIL
- [ ] **Step 3: 実装** — フックを `ClipBaseAnnotator` に追加し、`PonyV7Aesthetic` は `SCORE_SCALE` と `_generate_score_labels` (→ `[pony_score_label(score)]`) のみ持つ。設定 3 ファイルに以下を追加 (sample は既存の書式に合わせる):

```toml
[pony_v7_aesthetic]
model_path = "https://huggingface.co/purplesmartai/aesthetic-classifier/resolve/main/v2.ckpt"
base_model = "openai/clip-vit-large-patch14"
device = "cuda"
class = "PonyV7Aesthetic"
activation_type = "ReLU"
estimated_size_gb = 0.016
type = "scorer"
capabilities = ["scores", "score_labels"]
```

ADR 0002 補遺の要点: 配布元の参照実装が変換式を定める `score_N` は canonical label であり、排除対象の「配布元保証外の整数ビンタグ」には当たらない。

- [ ] **Step 4: 通過を確認** — `uv run pytest tests/unit/model_class/test_scorer_models.py` と `uv run pytest -m unit -k "config or registry"` が PASS。`uv run ruff check src tests` / `uv run ruff format --check src tests` が clean。
- [ ] **Step 5: 実重みで一致検証 (手動、CI 外)** — スクラッチ領域に使い捨てスクリプトを置き、10 枚以上の画像で `annotate(model_name_list=["pony_v7_aesthetic"])` の生スコアと、公式 Colab のスコア計算部分 (OpenAI `clip` パッケージ + 同じ MLP) の生スコアを比べる。合格: 全画像で絶対差 0.01 以下。あわせて ImprovedAesthetic と WaifuAesthetic を実重みで 1 枚ずつ推論し、missing-keys チェックで落ちないことを確認する。結果 (画像数・最大差・既存 2 モデルの成否) を PR に書く。スクリプトはリポジトリに入れない。
- [ ] **Step 6: Commit** — `feat: Pony V7 美的スコアモデル (PonyV7Aesthetic) を追加`
- [ ] **Step 7: PR** — push して ready-for-review の PR を作成し、CI と Codex レビューを経て merge する (`pr-autoloop` / `pr-maintainer`)。lib の origin が SSH で fetch できない場合は blocker として報告する。

---

## Part 2: LoRAIro

作業場所: `.agents/worktree/pony-score-tag` (ブランチ `feat/pony-score-tag-export`、`origin/main` から)。worktree では pytest 前に `git submodule update --init` を実行する。

### Task A1: ADR (Proposed)

**Files:**
- Create: `docs/decisions/<NNNN>-pony-score-tag-export.md` — 番号は全ブランチ横断で使用済みの最大番号 + 1 (現時点の main は 0118 まで)。`make adr-index` で索引を再生成。

- [ ] **Step 1: ADR を書く** — frontmatter `status: Proposed`、ADR 0028 の「TXT に出力しない」「UC-B 不採用」を改める旨、理由 (元データセットと同じ指針でのタグ付け)、既定オフ・明示選択時のみ、配置 (最先頭、trigger より前、`keep_tokens` +1 の注意)、canonical label のみ (整数ビンタグ排除は維持)。Related に ADR 0027 / 0028 / 本設計書。
- [ ] **Step 2: 検証** — `make adr-okf` が OK
- [ ] **Step 3: Commit** — `docs: Pony score_N タグ書き出しの ADR を追加 (Proposed)`

### Task A2: エクスポートへの品質タグ挿入 (サービス層)

**Files:**
- Create: `src/lorairo/domain/quality_tag.py`
- Modify: `src/lorairo/services/dataset_export_service.py` (`ExportResult`、`export_dataset_txt_format`、`_export_single_txt_image`、`export_dataset_all_formats`、`_export_all_record`)
- Test: `tests/unit/domain/test_quality_tag.py` (なければ作成)、`tests/unit/test_dataset_export_service.py`

**Interfaces:**
- Produces (`domain/quality_tag.py`):
  - `resolve_quality_tag(score_labels: list[dict[str, Any]], model_name: str) -> str | None` — `score_labels` は `_get_image_export_data` の `data["score_labels"]` (`{"label", "model", ...}` の list)。`model` が一致する最初の `label` を返す。
  - `prepend_quality_tag(tags: list[str], quality_tag: str | None) -> list[str]`
- Produces (`ExportResult`): フィールド `quality_tag_model: str | None = None`、`quality_tag_missing_ids: list[int]`。`summary()` は `quality_tag_model` が設定されているときだけ `"quality_tag_model"` と `"quality_tag_missing_ids"` を追加する。
- Produces: `export_dataset_txt_format(..., quality_tag_model: str | None = None)`、`export_dataset_all_formats(..., *, quality_tag_model: str | None = None)` (キーワード専用)。

- [ ] **Step 1: 失敗するテストを書く**

```python
def test_resolve_quality_tag_picks_label_of_named_model():
    labels = [{"model": "aesthetic_shadow_v1", "label": "aesthetic"},
              {"model": "pony_v7_aesthetic", "label": "score_7"}]
    assert resolve_quality_tag(labels, "pony_v7_aesthetic") == "score_7"
    assert resolve_quality_tag(labels, "missing_model") is None

def test_prepend_quality_tag():
    assert prepend_quality_tag(["mychar", "1girl"], "score_7") == ["score_7", "mychar", "1girl"]
    assert prepend_quality_tag(["1girl"], None) == ["1girl"]
```

`tests/unit/test_dataset_export_service.py` (既存の TXT エクスポートテストの fixture を使う):
- `test_txt_export_prepends_quality_tag_before_trigger`: overlay で trigger `mychar` を追加し `quality_tag_model="pony_v7_aesthetic"` → `.txt` が `"score_7, mychar, ..."` で始まる。
- `test_txt_export_without_quality_tag_is_unchanged`: `quality_tag_model=None` の出力と `summary()` のキー集合が、引数を渡さない場合と同一。
- `test_txt_export_missing_label_records_id`: ラベルの無い画像はタグなしで書かれ、`summary()["quality_tag_missing_ids"] == [その id]`。
- `test_txt_candidates_quality_tag_only_on_tag_line`: `caption_candidates=True` → 1 行目だけが `score_7, ` で始まり、`---===---` 以降には含まれない。
- `test_txt_export_quality_tag_not_translated`: `tag_languages=["canonical", "ja"]` → 両言語の `.txt` が `score_7` で始まる。
- `test_all_formats_quality_tag_in_txt_not_json`: `export_dataset_all_formats(..., quality_tag_model=...)` → `.txt` は `score_7` で始まり、`metadata.json` の `tags` には `score_7` が含まれない。

- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/unit/domain/test_quality_tag.py tests/unit/test_dataset_export_service.py -k "quality_tag" -v` → FAIL
- [ ] **Step 3: 実装** — 翻訳後の list に `prepend_quality_tag` を適用してから join する (merge_caption / caption_candidates の結合より前)。all_formats では TXT 用の文字列だけに挿入し、`_json_export_payload` には元の `tags` を渡す。ラベルが無ければ `report.quality_tag_missing_ids` に追加 (多言語でも 1 回)。
- [ ] **Step 4: 通過を確認** — 同コマンドと `uv run pytest tests/unit/test_dataset_export_service.py` 全体が PASS
- [ ] **Step 5: Commit** — `feat: TXT エクスポートで選択した scorer の品質タグを先頭に書き出す`

### Task A3: 品質タグの選択肢 (score_labels を持つモデルの一覧)

**Files:**
- Modify: `src/lorairo/domain/quality_tag.py` (Task A2 で作成) に `ScoreLabelSource` を追加
- Modify: `src/lorairo/database/repository/image.py`、`src/lorairo/database/db_manager.py`、`src/lorairo/services/dataset_export_service.py`
- Test: `tests/integration/database/test_score_label_sources_repository.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) class ScoreLabelSource: model_name: str; image_count: int`
- Produces: `ImageRepository.get_score_label_sources(image_ids: list[int]) -> list[ScoreLabelSource]` (`get_tag_sources` と同じ chunk 方式。画像数の多い順、同数は名前順)、`ImageDatabaseManager.get_score_label_sources(...)`、`DatasetExportService.get_score_label_sources(...)` (薄い委譲)

選択肢を「capability を持つ全 scorer」でなく「対象画像に実際にラベルがあるモデル」にするのは、選んでも 1 枚も付かない選択肢を出さないため (設計書 §5.2 の選択肢の範囲内での絞り込み)。

- [ ] **Step 1: 失敗するテストを書く** — テスト DB に 3 画像を作り、画像 1・2 に `pony_v7_aesthetic` の ScoreLabel、画像 1 に `aesthetic_shadow_v1` の ScoreLabel を保存。`get_score_label_sources([1, 2, 3]) == [ScoreLabelSource("pony_v7_aesthetic", 2), ScoreLabelSource("aesthetic_shadow_v1", 1)]`、`get_score_label_sources([]) == []`、`get_score_label_sources([3]) == []`。
- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/integration/database/test_score_label_sources_repository.py -v` → FAIL
- [ ] **Step 3: 実装**
- [ ] **Step 4: 通過を確認** — 同コマンドが PASS
- [ ] **Step 5: Commit** — `feat: エクスポート対象の score_labels を持つモデルを一覧する`

### Task A4: GUI (エクスポートの品質タグ選択)

**Files:**
- Modify: `src/lorairo/gui/widgets/export_overlay_bar.py`、`src/lorairo/gui/tab/export_tab.py`、`src/lorairo/gui/widgets/dataset_export_worker.py`
- Test: `tests/unit/gui/widgets/test_export_overlay_bar.py`、`tests/unit/gui/tab/test_export_tab.py`

**Interfaces:**
- Consumes: Task A3 の `DatasetExportService.get_score_label_sources`、Task A2 の `quality_tag_model` 引数 (`export_with_criteria` は kwargs を `export_dataset_txt_format` に渡す)
- Produces: `ExportOverlayBar.set_score_label_sources(sources: list[ScoreLabelSource]) -> None`、`ExportOverlayBar.selected_quality_tag_model() -> str | None`、`DatasetExportWorker(..., quality_tag_model: str | None = None)`

- [ ] **Step 1: 失敗するテストを書く**
  - overlay bar: 初期状態と `set_score_label_sources([])` 後は `selected_quality_tag_model() is None` で選択肢は「付けない」のみ。`set_score_label_sources([ScoreLabelSource("pony_v7_aesthetic", 2)])` 後に該当項目を選ぶと `"pony_v7_aesthetic"`。ソース再設定で選択中のモデルが消えたら `None` に戻る。コンボの tooltip に `keep_tokens` を含む。
  - export tab: `get_tag_sources` と同じタイミングで `get_score_label_sources` が呼ばれバーに渡る。TXT 形式で品質タグを選んでエクスポートすると worker に `quality_tag_model="pony_v7_aesthetic"` が渡る。JSON 形式では worker が `export_with_criteria` に `quality_tag_model` を渡さない。
- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/unit/gui/widgets/test_export_overlay_bar.py tests/unit/gui/tab/test_export_tab.py -k "quality" -v` → FAIL
- [ ] **Step 3: 実装** — コンボはエクスポート行 (`_build_export_row`、形式コンボの隣) に「品質タグ」ラベル付きで置き、項目は「付けない」+ `"{model_name} ({image_count}枚)"`、userData に `model_name`。tooltip: 「選んだモデルの品質タグをタグ列の先頭 (トリガー語より前) に書き出します。kohya の keep_tokens でトリガー語を固定している場合は値を 1 増やしてください。」
- [ ] **Step 4: 通過を確認** — 同コマンドと両テストファイル全体が PASS
- [ ] **Step 5: Commit** — `feat: エクスポート画面に品質タグの選択を追加`

### Task A5: CLI と public_api

**Files:**
- Modify: `src/lorairo/cli/commands/export.py`、`src/lorairo/public_api/export.py`
- Test: `tests/unit/cli/test_commands_export.py`

**Interfaces:**
- Consumes: Task A2 の `export_dataset_all_formats(..., quality_tag_model=...)`
- Produces: CLI `lorairo-cli export create --quality-tag-model <models.name>`、`export_images_all_formats(..., *, quality_tag_model: str | None = None)`

- [ ] **Step 1: 失敗するテストを書く** — `--quality-tag-model pony_v7_aesthetic` 指定時に `export_dataset_all_formats` が `quality_tag_model="pony_v7_aesthetic"` で呼ばれる。未指定時は `quality_tag_model=None`。JSON モードの結果に `quality_tag_missing_ids` が含まれる (指定時のみ)。`--dry-run` との併用は preview に渡さない (preview は対象外)。
- [ ] **Step 2: 失敗を確認** — Run: `uv run pytest tests/unit/cli/test_commands_export.py -k "quality" -v` → FAIL
- [ ] **Step 3: 実装** — 非 JSON 出力では指定時のみ表に「Quality Tag Missing」の件数行を足す。
- [ ] **Step 4: 通過を確認** — 同コマンドとテストファイル全体が PASS
- [ ] **Step 5: Commit** — `feat: CLI と public_api に品質タグのオプションを追加`

### Task A6: サブモジュール更新・検証・PR

- [ ] **Step 1: pin 更新** — Part 1 の merge 後、worktree で `local_packages/image-annotator-lib` を lib main の merge commit に進め、`uv.lock` に差分があれば同じ commit に含める。Commit: `chore: image-annotator-lib を PonyV7Aesthetic 追加版に更新`
- [ ] **Step 2: 変更範囲の検証** — `uv run ruff check` / `uv run ruff format --check` を変更ファイルに対して実行し clean。型を変えたファイルだけ `flock /tmp/lorairo-mypy.lock uv run mypy <files>`。Part 2 で触れたテストファイルがすべて PASS。サブモジュール pin を含むので、`.claude/rules/testing.md` の CI-equivalent filter で `make test-iam-lib` 相当を 1 回実行。
- [ ] **Step 3: 実機確認 (手動)** — GUI で数枚に `pony_v7_aesthetic` を実行 → スコアラベルのピルに `score_N` が出る → エクスポートで品質タグを選び、`.txt` 先頭が `score_N, <trigger>, ...` であることを確認。結果を PR に書く。
- [ ] **Step 4: PR** — ready-for-review の PR を作成 (ADR が Proposed のため merge は保留し、ADR の Accepted 化をユーザーに確認してから merge)。
