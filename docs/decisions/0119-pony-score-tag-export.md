---
type: ADR
title: Pony/Anima 向けに score_N 品質タグを TXT 先頭へ opt-in で書き出す
status: Proposed
timestamp: 2026-12-17
tags: [export, score-labels, pony, gui, cli]
---
# ADR 0119: Pony/Anima 向けに score_N 品質タグを TXT 先頭へ opt-in で書き出す

## Context

ADR 0028 は、scorer 由来のカテゴリラベル (`score_labels` テーブル) について、GUI ピル表示と JSON エクスポートへの構造化出力を採用する一方、UC-B (LoRA 学習キャプションへのラベル混入) を不採用とし、TXT エクスポートへの出力を禁止した。

しかし、Pony V7 や Anima など、学習データに `score_9`〜`score_0` の品質タグを付けて学習されたベースモデル向けに LoRA の学習データを書き出す場合、元データセットと同じ指針で品質タグを付与できることが学習品質に直結する。

## Decision

ADR 0028 の「TXT に出力しない」「UC-B 不採用」の方針を改め、TXT を出力する全エクスポート経路 (GUI・CLI・公開 API) で、利用者が明示的に scorer モデルを選んだときだけそのモデルの `score_label` を TXT のタグ列先頭へ書き出せるようにする。

- **既定はオフ (`quality_tag_model=None`)**: 既定値では従来と完全に同じ出力を保つ。保存層 (`tags` テーブルと `score_labels` テーブルの分離、ADR 0027) も維持し、出力時の opt-in 選択に限定する。
- **配置と適用順序**: tagdb 変換・overlay・翻訳をすべて通した後の最終タグ列に対して、最先頭 (overlay で先頭に追加されるトリガー語よりも前) に `score_label` を挿入し、アンダースコア表記を保つ。`txt_candidates` ではタグ候補行にのみ挿入し、`export_dataset_all_formats` の `metadata.json` の `tags` には挿入しない。
- **運用上の注意 (`keep_tokens`)**: トリガー語より前に品質タグが入るため、kohya-ss の `keep_tokens` でトリガー語を固定している利用者は値を 1 増やす必要がある。GUI の選択肢付近でこれを明示する。
- **対象ラベルの範囲**: 書き出せるのは配布元が canonical に提供する `score_labels` のみとする。ADR 0027 および iam-lib ADR 0002 が定める「配布元保証外の独自整数ビンタグを LoRAIro 側で生成・排除する」方針は維持する。

## Rationale

- **保存層の分離を維持できる**: `Tag` テーブルに品質タグを混ぜると soft-reject や tagdb 変換・翻訳に巻き込まれ、品質タグ無し版の書き出しやコンテンツタグとの分離が崩れる。エクスポート時の opt-in 挿入なら、既存の DB 分離設計を壊さずに要求を満たせる。
- **元データセット指針との一致**: Anima / Pony の推奨タグ順 (品質タグを先頭、その後にトリガー語とコンテンツタグ) に一致させるため、tagdb 変換・overlay・翻訳の後に最先頭へ置く。

## Consequences

### 良い点

- 既定値では既存の全エクスポート出力と `ExportResult.summary()` が一切変わらない。
- 利用者が明示選択した場合のみ、元データセットと同じ指針で品質タグ付き学習データを作成できる。
- `score_labels` には既存の `ScoreLabel` テーブルがそのまま使われるため、DB スキーマ変更が不要。

### 悪い点・トレードオフ

- 選択したモデルのラベルが付いていない画像は品質タグなしで出力される (`quality_tag_missing_ids` に記録する)。
- kohya の `keep_tokens` 設定を 1 増やす必要がある点を、利用者が意識する必要がある。

## Related

- **Issue**: NEXTAltair/LoRAIro#1765
- **関連 ADR**:
  - 0027 (Score Labels DB Storage) — DB 保存層の分離は維持
  - 0028 (Score Labels Usage and Display Strategy) — TXT 禁止・UC-B 不採用を本 ADR で改定
- **設計書**: `docs/superpowers/specs/2026-12-11-pony-score-tag-export-design.md`
- **実装計画**: `docs/superpowers/plans/2026-12-15-pony-score-tag-export.md`
