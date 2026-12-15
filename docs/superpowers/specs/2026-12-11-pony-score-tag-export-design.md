---
type: design
title: Pony V7 美的スコアの取り込みと score_N タグ書き出し
description: purplesmartai/aesthetic-classifier を iam-lib に scorer として追加し、配布元の score_N ラベルを LoRAIro の TXT エクスポートへ opt-in で書き出す設計
timestamp: 2026-12-11
status: active
tags: [image-annotator-lib, export, score-labels, pony]
---

# Pony V7 美的スコアの取り込みと score_N タグ書き出し

## 1. 目的

Pony V7 や Anima など、学習データに `score_9`〜`score_0` の品質タグを付けて学習されたモデルを土台に LoRA を作るとき、**元データセットと同じ指針で品質タグを付けられる**ようにする。品質タグの値は、それらのモデルが学習データの作成に使った配布元の美的スコアモデル (`purplesmartai/aesthetic-classifier`) で算出する。

## 2. ゴール / 非ゴール / アンチゴール

**ゴール**

- iam-lib から Pony V7 美的スコアモデルを他の scorer と同じ API で実行でき、数値スコアと `score_N` ラベルの両方が得られる。
- LoRAIro のエクスポート (TXT 形式) で、利用者が明示的に選んだときだけ `score_N` をタグ列の先頭に書き出せる。

**非ゴール**

- Anima / Pony のその他のキャプション規約 (年代タグ `year 2025` / `newest`、安全タグ、`@artist`、データセットタグ `ye-pop` / `deviantart`、人手品質タグ `masterpiece` 等)。必要になれば別 Issue。
- kohya round trip エクスポート (`KohyaDatasetExportService`)。これは取り込んだ学習テキストを書き戻す経路で、DB の score_labels からタグを組み立てる経路ではない。
- 既存 scorer (`aesthetic_shadow` 等) のラベルを TXT に書き出すこと。仕組みは同じなので選択肢に出てもよいが、要求ではない (§5.3 参照)。
- score_label によるフィルタ (ADR 0028 で予約済みの UC-A)。

**アンチゴール (動いても失敗とみなすもの)**

- 配布元の参照実装と異なるスコアが出る。とくに、重みが読み込まれないまま乱数の分類器ヘッドで推論し、エラーなくスコアを返すこと (§4.2)。
- オプション未指定のエクスポート結果が変わること。
- `score_N` が tagdb 変換・overlay・翻訳を通って変形・削除・翻訳されること。

## 3. 確認済みの事実

- 配布元: Hugging Face `purplesmartai/aesthetic-classifier` の `v2.ckpt` (約 15.8MB)。README は「Pony V7 captioning 用の CLIP ベース美的分類器」とだけ記載し、使い方は公式 Colab (`19PG-0ltob8EynxUZSwOdjMFmqyJ7ZOCB`) を参照させる。**ライセンス表記はリポジトリにも Colab にもない。**
- 公式 Colab の参照実装 (2026-12-11 に .ipynb を読んで確認):
  - バックボーン: `openai/CLIP` パッケージの `clip.load("ViT-L/14")`、特徴量は `encode_image` (768 次元)。
  - 特徴量は行ごとに L2 正規化 (ノルム 0 は 1 に置換)。
  - ヘッド: `Sequential(Linear(768,1024), ReLU, Dropout(0.5), Linear(1024,512), ReLU, Dropout(0.3), Linear(512,1))`。出力活性化なし (非有界)。
  - ラベル化: `score = int(max(0.0, min(0.99, raw)) * 10)` → `f"score_{score}"`。値域は `score_0`〜`score_9`。
- チェックポイント形式: PyTorch Lightning 2.3.3 の checkpoint。`state_dict` 配下にキー `model.0.*` / `model.3.*` / `model.6.*`、その他 `epoch` / `loops` / `callbacks` / `optimizer_states` 等。pickle を静的に解析した結果、参照する global は `collections.OrderedDict` / `torch.FloatStorage` / `torch._utils._rebuild_tensor_v2` のみで、`torch.load(weights_only=True)` で読める。テンソルは `cuda:0` 保存のため `map_location` が必須。
- iam-lib の既存部品:
  - `ClipBaseAnnotator` は HF `CLIPModel.get_image_features` → L2 正規化 → 分類器ヘッドで、参照実装と同じ流れ。HF `openai/clip-vit-large-patch14` は OpenAI ViT-L/14 と同じ重み。
  - `Classifier(input=768, hidden=[1024,512], use_activation=True)` は `layers.0 / 3 / 6` に Linear を置き、Pony のキー番号と一致する (Dropout 率は eval 時に無関係)。
  - `CLIPLoader` は平坦な `layers.N.*` か `fcN.*` しか想定せず、構造推測に失敗すると既定構造 `[1024,128,64,16]` を使い、`load_state_dict(strict=False)` で読む。
- LoRAIro の既存部品:
  - scorer の categorical label は `ScoreLabel` テーブルに `{model, label}` で保存され、GUI のピル表示と JSON エクスポートに既に流れる (ADR 0027 / 0028)。
  - ADR 0028 は TXT へのラベル出力を禁止し、UC-B (学習キャプションへのラベル混入) を不採用としている。
  - iam-lib ADR 0002 / LoRAIro ADR 0027 は `[CAFE]score_N` 等の整数ビンタグを「配布元保証外の独自ポリシー」として出さない方針。

## 4. iam-lib 側の設計

### 4.1 モデルクラス

`model_class/scorer_clip.py` に `PonyV7Aesthetic(ClipBaseAnnotator)` を追加する。

- `SCORE_SCALE = {"aesthetic": ScoreScale((0.0, 1.0), higher_is_better=True)}`。参照実装が 0〜1 を想定して clamp しているため名目値域は 0〜1 とし、数値スコア自体は clamp せず生値を返す (ImprovedAesthetic と同じ ADR 0009 の扱い)。
- capabilities は `scores` と `score_labels`。ラベルは §3 の式で生成した `score_N` 1 件。
- これは ADR 0002 の「配布元が canonical な分類ラベルを提供する scorer」に該当する。`score_N` の変換式は配布元自身の参照実装に含まれるため、ADR 0002 が排除した「配布元保証外の整数ビンタグ」には当たらない。この位置づけを iam-lib の ADR (0002 の補遺か新規) に記録する。

### 4.2 チェックポイント読み込み

`CLIPLoader` に次を加える。

1. 読み込んだオブジェクトが Lightning checkpoint (トップレベルに `state_dict` キーがあり、その値が dict) なら `state_dict` を取り出す。
2. キーが `model.<N>.(weight|bias)` 形式なら `layers.<N>.*` に読み替える。
3. **分類器ヘッドへのロード後、ヘッド側のパラメータで読み込まれなかったもの (missing keys) が 1 つでもあれば `ModelLoadError` にする。** 今回の形式不一致は、これが無いと乱数ヘッドのまま黙って動く。

設定は `activation_type = "ReLU"`、`final_activation_type` は指定しない (出力活性化なし)、`base_model = "openai/clip-vit-large-patch14"`。

### 4.3 設定ファイル

runtime の `config/annotator_config.toml` と template の両方に同じエントリを追加する (片方だけだと capabilities の検証で落ちる既知の drift)。モデル名は `pony_v7_aesthetic` を想定 (最終名は実装者が既存命名に合わせてよい)。

### 4.4 一致検証

- **単体テスト (CI)**: 小さな合成 Lightning 形式 state_dict でキー読み替えと missing keys エラーを検証。`score_N` 変換の境界値 (負値、0.0、0.0999、0.5、0.99、1.0 以上) を検証。
- **手動検証 (CI 外、`downloads_and_runs_model` 相当)**: 実重みで数枚の画像を推論し、参照実装 (OpenAI `clip` パッケージ + 同じ MLP) の生スコアと比較する。HF fp32 と参照実装 (CUDA では fp16) で微差は出るため、許容差を決めて記録する。ビン境界付近でラベルが 1 段ずれる可能性は既知の差として扱う。
  - 合格基準 **[判断: Claude]**: 10 枚以上の画像で、生スコアの絶対差がすべて 0.01 以下 (0〜1 スケール)。乱数ヘッドなら桁違いにずれるので、重みが読めたかの判定としても十分。
  - 参照実装は公式 Colab のスコア計算部分を写した使い捨てスクリプトをリポジトリ外で実行し、比較結果 (画像数・最大差) を PR に記録する。スクリプトはリポジトリに残さない。

## 5. LoRAIro 側の設計

### 5.1 保存

新規実装は不要の見込み。iam-lib が `score_labels` を返せば、既存経路で `ScoreLabel` に保存され、GUI ピルと JSON に出る。モデルの DB 登録が自動で行われるかは実装時に確認する。

### 5.2 TXT エクスポートへの書き出し

- エクスポートに「品質タグ」設定を追加する: 既定は「付けない」。選択肢は score_labels capability を持つ scorer モデル (`score_N` 形式に限定しない。既存 scorer の `hq` 等も選べるが、要求は Pony のみ)。**[判断: Claude]**
- 適用経路は TXT を書き出すすべての経路 (GUI の `txt` / `txt_merged` / `txt_candidates`、CLI と `public_api` が呼ぶ `export_dataset_all_formats`)。注入はサービス層の共通ヘルパー 1 か所で行い、GUI・CLI・public_api に同じオプションを通す。**[判断: Claude]** CLI と GUI の機能差を作らないため。
- 選ばれたとき、各画像のそのモデルの score_label を**タグ列の最先頭** (overlay で先頭に追加される trigger よりも前) に置く。Anima の推奨タグ順 (品質タグが先頭) に合わせる (ユーザー決定 2026-12-11)。kohya の `keep_tokens` で trigger を固定している利用者は値を 1 増やす必要がある。GUI のオプション付近にその旨を短く示す。
- タグ列に既に `score_*` が入っている画像は想定しない (ユーザー判断: 実データに無い)。重複除去などの特別な処理はしない。
- 挿入は tagdb 変換・overlay・翻訳を**すべて通した後**の最終タグ列に対して行う。`score_N` はアンダースコアを保つ (Anima では score タグだけがアンダースコア表記)。
- 該当モデルのラベルが無い画像はタグを付けずに出力し、件数をエクスポート結果の報告に含める。
- ScoreLabel は model_id ごとの upsert で 1 image × 1 model = 1 行 (`annotation_record.py` の保存処理で確認済み)。選択の規則は不要。
- JSON 形式は既存のとおり (`score_labels` が構造化で入る) で変更しない。`export_dataset_all_formats` は TXT と JSON で同じ tags 文字列を共有しているため、TXT 用だけに注入する形に分ける。

### 5.3 ADR

ADR 0028 の「TXT に出力しない」「UC-B 不採用」を改める新規 ADR を起票する (Status=Proposed の間は worktree ブランチで隔離)。要点:

- 改める理由: 品質タグ付きで学習されたベースモデル向けには、元データセットと同じ指針でのタグ付けが学習品質に直結する。
- 既定はオフで、利用者が scorer を選んだときだけ出力する。0028 が懸念した「コンテンツと品質の混在」は、保存層 (`Tag` と `ScoreLabel` の分離) では維持し、出力時の明示選択に限定する。
- 書き出せるのは配布元 canonical なラベルのみ (ADR 0002 / 0027 の整数ビンタグ排除方針は維持)。

## 6. 作り方の比較

| 案 | 内容 | 判断 |
|---|---|---|
| **A (採用)** | lib が `score_labels` を返し、LoRAIro はエクスポート時に opt-in で先頭に挿入 | 保存層の分離を保ち、既定の出力を変えない。GUI 表示も既存経路で得られる |
| B | アノテーション時に `score_N` を `Tag` テーブルへ保存 | soft-reject や tagdb 変換に巻き込まれ、付けない版を出せない。ADR 0027 の分離を崩す |
| C | LoRAIro がエクスポート時に数値スコアから `score_N` を計算 | 配布元の変換式が lib 外に散る。GUI にラベルが出ない。A に対する利点がない |

ユーザーは A を選んだ (2026-12-11)。理由は「Pony / Anima で学習するなら元データセットと同じ指針でタグ付けできることが大きい」。

## 7. 進め方

依存順に 2 リポジトリで行う。

1. iam-lib: ローダー拡張 + `PonyV7Aesthetic` + 設定 2 ファイル + テスト + ADR 補遺。merge 後に LoRAIro のサブモジュール pin を更新。
2. LoRAIro: 新規 ADR (Proposed) + エクスポートの品質タグ設定 (サービス + GUI) + テスト。
3. 手動検証: 実重みでの一致確認と、実データでのエクスポート結果確認。

## 8. 実装者に任せる事項

- モデル名、設定項目名、GUI 上の文言と配置。
- 一致検証の許容差の具体値と、比較に使う画像。
- Lightning 判定と `model.` 読み替えの実装位置 (`CLIPLoader` 内のどこに置くか)。

## 9. 未確認事項

- ライセンス: 配布元に表記なし。ローカルで推論に使う範囲では配布しないが、重みを LoRAIro / iam-lib に同梱しない (従来どおり実行時ダウンロード) ことを前提とする。
- missing keys チェックを既存の CLIP scorer (ImprovedAesthetic / WaifuAesthetic) にも適用したとき、既存モデルが通るか。通らない場合は既存側にも潜在的な読み込み欠落がある可能性があり、別 Issue にする。
