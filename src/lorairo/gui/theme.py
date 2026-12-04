"""LoRAIro Theme v1 デザイントークンとグローバル QSS 生成 (Issue #760)。

SSoT は ``docs/design/theme-v1/hifi-mock.html``。トークン hex を変更する場合は
モックと本モジュールを必ず同時に更新する。

提供する API:

- 色 / フォント / 角丸 / 余白のトークン定数
- :func:`build_global_qss` — ``QApplication.setStyleSheet()`` に渡すグローバル QSS
- :func:`apply_theme` — QSS + placeholder palette の一括適用
- :func:`chip_qss` / :func:`badge_qss` / :func:`job_status_color` —
  ウィジェット個別スタイルから参照するトークンベースのスタイル生成
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

from ..utils.log import logger

# checked QCheckBox の白 ✓ アイコン (実ファイル SVG)。Qt QSS の image: url() は
# CSS data URI をデコードしないため、パッケージ同梱の実ファイルを絶対パスで参照する
# (#1092)。QSS の url() は forward slash 前提なので as_posix() で正規化する。
CHECK_ICON_PATH: str = (Path(__file__).parent / "assets" / "check.svg").resolve().as_posix()

# QComboBox::drop-down の下向き矢印アイコン (実ファイル SVG)。QSS で ::drop-down を
# スタイルするとネイティブのデフォルト矢印描画が失われるため、CHECK_ICON_PATH と同じ
# 実ファイル絶対パス参照で明示する (#1255)。
DROPDOWN_ARROW_ICON_PATH: str = (Path(__file__).parent / "assets" / "chevron_down.svg").resolve().as_posix()

# ---------------------------------------------------------------------------
# カラートークン (hifi-mock.html :root と 1:1 対応)
# ---------------------------------------------------------------------------

# --- surface ---
PAPER = "#fbfaf6"  # アプリ背景
PAPER_SHADE = "#f1efe6"  # サイドバー・ヘッダ帯・行 hover
CARD = "#ffffff"  # カード・入力欄の地
TERMINAL = "#23211d"  # コード / JSONL ダークペイン

# --- ink ---
INK = "#1a1a1a"  # 本文
INK_SOFT = "#4a4a4a"  # 補助テキスト
INK_MUTED = "#6b6b6b"  # 情報を伝える薄い文言 (CARD/PAPER/PAPER_SHADE 上で WCAG 4.5:1 以上, #1571)
INK_FAINT = "#9a9a9a"  # 無効 (disabled) ・装飾専用。情報を伝える文言には使わない

# --- line ---
LINE = "#dcd8cc"  # 標準 border (1px)
LINE_STRONG = "#b9b4a5"  # 強調 border・フォーカス枠の下地

# --- accent ---
ACCENT = "#c25e3f"  # 主アクション・選択状態・アクティブタブ下線
ACCENT_HOVER = "#a94e33"
ACCENT_SOFT = "#f6e3dc"  # 選択行の背景・accent バッジ地
ACCENT_BORDER = "#ecc9bd"  # accent チップの同系 border (mock .tagchip)
TEXT_ON_ACCENT = "#ffffff"  # accent 地の上のテキスト (colors.css --text-on-accent)

# --- status ---
OK = "#3c8a55"  # 成功・installed・API ready
OK_SOFT = "#e2f0e6"
OK_BORDER = "#bedfc8"
WARN = "#b87f1f"  # 警告・needs key・low confidence
WARN_SOFT = "#f7ecd8"
WARN_BORDER = "#e7d3a8"
ERR = "#b8402c"  # エラー・failed
ERR_SOFT = "#f7e1dc"
ERR_BORDER = "#e8c2ba"
INFO = "#3d6f9e"  # 実行中・進捗
INFO_SOFT = "#e1ebf4"
INFO_BORDER = "#bcd2e5"
# --- tagdb userdb (タグ情報そのものの編集レイヤー、ADR 0083 §2 / #989) ---
# image DB 系 (この画像、青 INFO) と保存先を視覚的に分けるためのティール (--udb)。
# 翻訳追加 / タグ種別補正など canonical 主キーで全画像に反映される操作に使う。
UDB = "#2f8079"  # タグ情報の編集 (tagdb userdb)
UDB_SOFT = "#dcebe8"
UDB_BORDER = "#b6d8d2"

# --- terminal pane (mock .term の構文色) ---
TERMINAL_FG = "#d8d4c8"
TERMINAL_KEY = "#8ab4d8"
TERMINAL_STR = "#a8c890"
TERMINAL_NUM = "#d8b070"
TERMINAL_BOOL = "#c98a8a"
TERMINAL_MUTED = "#8a877f"  # ダークペイン上の補助テキスト (TERMINAL_FG から減光)

# ---------------------------------------------------------------------------
# タイポグラフィ (フォントファイルは同梱しない。フォールバックチェーンのみ)
# ---------------------------------------------------------------------------

FONT_SANS_FAMILIES: tuple[str, ...] = ("Noto Sans JP", "Segoe UI", "Hiragino Sans")
FONT_MONO_FAMILIES: tuple[str, ...] = ("JetBrains Mono", "Cascadia Mono", "monospace")

# QSS の font-family 値 (tokens/typography.css の --font-sans / --font-mono と 1:1)。
# QLabel 等の個別 QSS で mono 表示が必要な箇所はこの定数を参照する。
FONT_SANS_CSS = ", ".join(f"'{name}'" for name in FONT_SANS_FAMILIES)
FONT_MONO_CSS = ", ".join(f"'{name}'" for name in FONT_MONO_FAMILIES)

# フォントサイズ (tokens/typography.css --fs-* と 1:1、px)
FONT_SIZE_BASE = 13  # --fs-base : 本文
FONT_SIZE_SMALL = 11  # --fs-small : メタ・チップ・テーブルヘッダ・補助テキスト
FONT_SIZE_H2 = 14  # --fs-h2 : カード / セクション見出し
FONT_SIZE_H1 = 18  # --fs-h1 : 画面見出し
FONT_SIZE_META = 10  # --fs-meta : サムネ上の mono 数値メタ・種別バッジ

# フォントウェイト (tokens/typography.css --fw-* と 1:1)
FONT_WEIGHT_REGULAR = 400
FONT_WEIGHT_MEDIUM = 500
FONT_WEIGHT_SEMIBOLD = 600
FONT_WEIGHT_BOLD = 700

# 小型大文字ラベルの字間 (tokens/typography.css --letter-caps と 1:1)。
# UPPERCASE のグループ見出し等で QSS letter-spacing に渡す。
LETTER_CAPS = "0.06em"

# NOTE: tokens/typography.css の --lh-base / --lh-tight (line-height) は Qt QSS が
# line-height を解さないため定数化しない。必要箇所は QFont / レイアウト余白で表現する。

# ---------------------------------------------------------------------------
# 形状・余白
# ---------------------------------------------------------------------------

# 角丸 (tokens/spacing.css --radius-* と 1:1、px)
RADIUS = 6  # --radius : カード・ボタン・入力欄
RADIUS_CHIP = 10  # --radius-chip : ステータス / タグチップ
RADIUS_BADGE = 3  # --radius-badge : 種別バッジ・プログレス fill
RADIUS_SHELL = 8  # --radius-shell : 外枠アプリウィンドウ

# 余白スケール (tokens/spacing.css --gap-* と 1:1、px)
SPACE_1 = 4
SPACE_2 = 8
SPACE_3 = 12
SPACE_4 = 16
SPACE_5 = 24

# border 幅 (tokens/spacing.css --bw / --bw-accent と 1:1、px)
BORDER_WIDTH = 1  # 標準ヘアライン
BORDER_WIDTH_ACCENT = 2  # アクティブタブ下線・選択サムネ枠

# NOTE: tokens/spacing.css の --shadow-shell は Qt QSS が box-shadow を解さないため
# 定数化しない (borders-not-shadows: 窓内はフラット)。--scrim は LOADING_OVERLAY_QSS
# の rgba(26, 26, 26, 120) ≒ rgba(.., .47) として既に表現している。

# ---------------------------------------------------------------------------
# チップ / バッジ (チップ文法: ● = 利用可 ok / ○ = 要対応 warn or 無効 faint)
# ---------------------------------------------------------------------------

ChipKind = Literal[
    "ok",
    "warn",
    "err",
    "info",
    "neutral",
    "muted",
    "accent",
    "primary",
    "multi",
    "derived",
]

_CHIP_PALETTE: dict[str, tuple[str, str, str]] = {
    # kind: (背景, 文字, border) — soft 地 + 同系 border
    "ok": (OK_SOFT, OK, OK_BORDER),  # installed / API ready / 完了
    "warn": (WARN_SOFT, WARN, WARN_BORDER),  # needs key / 要対応
    "err": (ERR_SOFT, ERR, ERR_BORDER),  # failed
    "info": (INFO_SOFT, INFO, INFO_BORDER),  # 実行中
    "neutral": (PAPER_SHADE, INK_SOFT, LINE),  # 待機 / queued / ledger entry
    "muted": (PAPER_SHADE, INK_MUTED, LINE),  # 無効 / discontinued / 中止 / route=local
    "accent": (ACCENT_SOFT, ACCENT_HOVER, ACCENT_BORDER),  # タグチップ / multi バッジ / route=api
    # #1105: pipeline_stage_table_widget の手書き chip 定数から色を移植 (新色は発明しない)。
    # 構造差 (mono / dashed / italic) は各利用側の helper が担い、色だけを SSoT 化する。
    "primary": (CARD, INK, LINE_STRONG),  # 主割当ステージ (card 地 + strong border)
    "multi": (CARD, ACCENT_HOVER, ACCENT_BORDER),  # multimodal 強調 (card 地 + accent border)
    "derived": ("transparent", INK_SOFT, LINE_STRONG),  # 派生ステージ (地なし + strong border)
}


def chip_qss(
    kind: ChipKind,
    *,
    mono: bool = False,
    radius: int | None = None,
    border_style: str = "solid",
    italic: bool = False,
    weight: int | None = 600,
    size: int | None = None,
    padding: str = "1px 9px",
) -> str:
    """ステータスチップ用の QLabel QSS を返す。

    既定 (キーワード引数なし) は soft 地 + 同系 border + 角丸 10px の
    標準ステータスチップ。構造パラメータで mono フォント・角丸・border 種別・
    斜体・font-weight・font-size・padding を差し替えられる (#1105: 各画面が
    自作していた mono/badge/dashed chip 意匠を色 SSoT を共有したまま再現する)。

    Args:
        kind: チップ種別 (色の SSoT)。利用可 = "ok"、要対応 = "warn"、失敗 = "err"、
            実行中 = "info"、待機/entry = "neutral"、無効/route-local = "muted"、
            タグ/multi/route-api = "accent"、主割当 = "primary"、multimodal = "multi"、
            派生 = "derived"。
        mono: True で mono フォント (font-family) を付与する。
        radius: 角丸半径 (px)。None (既定) は ``RADIUS_CHIP``。バッジ調は ``RADIUS_BADGE``。
        border_style: border の線種 ("solid" 既定 / "dashed" 等)。
        italic: True で font-style: italic を付与する。
        weight: font-weight。既定 600。None で font-weight 宣言を省略 (Qt 既定 = 通常)。
        size: font-size (px)。None (既定) は ``FONT_SIZE_SMALL``。
        padding: padding 指定。既定 "1px 9px"。

    Returns:
        指定意匠の QLabel スタイル文字列。``background-color`` が transparent の
        kind (derived) は宣言を省略する (QLabel の既定地と等価)。
    """
    bg, fg, border = _CHIP_PALETTE[kind]
    chip_radius = RADIUS_CHIP if radius is None else radius
    font_size = FONT_SIZE_SMALL if size is None else size

    declarations: list[str] = []
    if mono:
        declarations.append(f"font-family: {FONT_MONO_CSS}")
    if bg != "transparent":
        declarations.append(f"background-color: {bg}")
    declarations.append(f"color: {fg}")
    declarations.append(f"border: 1px {border_style} {border}")
    declarations.append(f"border-radius: {chip_radius}px")
    declarations.append(f"padding: {padding}")
    declarations.append(f"font-size: {font_size}px")
    if italic:
        declarations.append("font-style: italic")
    if weight is not None:
        declarations.append(f"font-weight: {weight}")

    body = "; ".join(declarations)
    return f"QLabel {{ {body}; }}"


def badge_qss(kind: ChipKind | None = None) -> str:
    """種別バッジ (mock .badge-type) 用の QLabel QSS を返す。

    provider 名や job 種別などの中立的なメタ情報表示に使う。chip より小角丸
    (RADIUS_BADGE) で控えめな地色のバッジ。

    Args:
        kind: None (既定) は中立の type バッジ (paper-shade 地 + line border)。
            ``ChipKind`` を渡すと ``_CHIP_PALETTE`` の色で recolor する
            (バッジの geometry・font は共通のまま、色だけ差し替える)。

    Returns:
        指定色の地 + 同系 border + 小角丸の QLabel スタイル文字列。
    """
    if kind is None:
        bg, fg, border = PAPER_SHADE, INK_SOFT, LINE
    else:
        bg, fg, border = _CHIP_PALETTE[kind]
    return (
        f"QLabel {{ background-color: {bg}; color: {fg};"
        f" border: {BORDER_WIDTH}px solid {border}; border-radius: {RADIUS_BADGE}px; padding: 1px 6px;"
        f" font-size: {FONT_SIZE_SMALL}px; font-weight: {FONT_WEIGHT_MEDIUM}; }}"
    )


def tag_chip_untranslated_qss() -> str:
    """翻訳が存在しないタグ chip 用の QLabel QSS を返す。

    表示言語に翻訳が無く英語原文へフォールバックしたタグを、点線 border +
    faint 文字色で視覚的に区別する (DS wireframe v12 TagChip: borderStyle dashed)。

    Returns:
        paper-shade 地 + 点線 border + faint 文字の chip スタイル文字列。
    """
    return (
        f"QLabel {{ background-color: {PAPER_SHADE}; color: {INK_MUTED};"
        f" border: 1px dashed {LINE}; border-radius: {RADIUS_CHIP}px; padding: 1px 9px;"
        f" font-size: {FONT_SIZE_SMALL}px; font-weight: 600; }}"
    )


# ---------------------------------------------------------------------------
# タグ種別カラーパレット (Issue #1233 / #1241)
# ---------------------------------------------------------------------------

# タグ chip の種別 (character/copyright/artist/meta) 色分け専用パレット。
# ChipKind (ok/warn/err 等の状態意味論、_CHIP_PALETTE) とは別語彙にして混同を避ける
# (installed/failed 等の状態色をタグ種別へ転用すると、緑チップ=成功 のような既存の
# 意味と衝突する)。既存の状態色相 (OK=緑/WARN=琥珀/ERR=赤/INFO=青/UDB=ティール/
# ACCENT=橙赤) から外れた紫・褐色・薔薇・スレートを、既存トークンと同じ
# soft地+濃色文字+同系borderの構成で選定する。general (無印) はエントリを持たず、
# 呼び出し側は既存の accent 表示を据え置く。
TAG_TYPE_PALETTE: dict[str, tuple[str, str, str]] = {
    # 種別名: (soft背景, 濃色文字 / ストライプ, soft border) — _CHIP_PALETTE と同型
    "character": ("#efe7f6", "#7b5aa6", "#dccbea"),  # 紫 — 画像の主役
    "copyright": ("#f1e6da", "#8a5a3c", "#ddc4a8"),  # 褐色 — 版権 / 作品
    "artist": ("#f5e2ec", "#a34a72", "#e6c1d5"),  # 薔薇 — 絵師
    "meta": ("#e8ecef", "#5b6b7a", "#ccd5db"),  # スレート — メタ情報
}


def tag_type_chip_qss(type_name: str | None) -> str | None:
    """タグ種別 chip 用の QLabel QSS を返す (#1233)。

    ``TAG_TYPE_PALETTE`` に無い種別 (general・不明・None) は None を返し、
    呼び出し側は既存の accent chip 表示 (``chip_qss("accent")``) を据え置く。

    Args:
        type_name: tagdb type 名 (小文字)。None なら不明扱い。

    Returns:
        該当種別の soft 地 + 同系 border の QLabel スタイル文字列。未知種別は None。
    """
    if not type_name:
        return None
    palette = TAG_TYPE_PALETTE.get(type_name)
    if palette is None:
        return None
    bg, fg, border = palette
    return (
        f"QLabel {{ background-color: {bg}; color: {fg};"
        f" border: 1px solid {border}; border-radius: {RADIUS_CHIP}px; padding: 1px 9px;"
        f" font-size: {FONT_SIZE_SMALL}px; font-weight: 600; }}"
    )


def tag_type_badge_qss(type_name: str | None) -> str:
    """種別グループヘッダ用のバッジ QSS を返す (#1241)。

    ``TAG_TYPE_PALETTE`` に無い種別 (general・不明) は中立バッジ (``badge_qss(None)``
    相当) にフォールバックする。

    Args:
        type_name: tagdb type 名 (小文字)。None なら不明扱い。

    Returns:
        該当種別の soft 地 + 同系 border の小角丸 QLabel スタイル文字列。
    """
    palette = TAG_TYPE_PALETTE.get(type_name) if type_name else None
    if palette is None:
        return badge_qss(None)
    bg, fg, border = palette
    return (
        f"QLabel {{ background-color: {bg}; color: {fg};"
        f" border: {BORDER_WIDTH}px solid {border}; border-radius: {RADIUS_BADGE}px; padding: 1px 6px;"
        f" font-size: {FONT_SIZE_SMALL}px; font-weight: {FONT_WEIGHT_MEDIUM}; }}"
    )


# ジョブ状態 → トークン色 (実行中=info / 待機=灰 / 完了=ok / 失敗=err / 中止=灰)
_JOB_STATUS_COLORS: dict[str, str] = {
    "submitted": INFO,
    "validating": INFO,
    "running": INFO,
    "canceling": INFO,
    "queued": INK_SOFT,
    "waiting": INK_SOFT,
    "pending": INK_SOFT,
    "completed": OK,
    "imported": OK,
    "done": OK,
    "failed": ERR,
    "error": ERR,
    "canceled": INK_MUTED,
    "cancelled": INK_MUTED,
    "expired": INK_MUTED,
    "unrecoverable": ERR,
}


def job_status_color(status: str) -> str:
    """ジョブ状態文字列に対応するトークン色 hex を返す。

    Args:
        status: ジョブ状態 (例: "running", "completed", "failed")。

    Returns:
        対応するトークン色。未知の状態は補助テキスト色 (INK_SOFT)。
    """
    return _JOB_STATUS_COLORS.get(status.lower(), INK_SOFT)


# 半透明スクリム (ページロード中オーバーレイ等)。token palette 外だが一元管理する。
LOADING_OVERLAY_QSS = "background-color: rgba(26, 26, 26, 120); color: white; font-weight: bold;"

# 完了状態のプログレスバー chunk を ok 色へ切り替える追加 QSS
PROGRESS_CHUNK_OK_QSS = f"QProgressBar::chunk {{ background-color: {OK}; }}"

# ---------------------------------------------------------------------------
# グローバル QSS
# ---------------------------------------------------------------------------


def build_global_qss() -> str:
    """Theme v1 のグローバル QSS 文字列を生成する。

    フォント family/size はウィジェット個別の ``QFont`` 指定 (monospace ラベル等)
    を壊さないよう QSS には含めず、``QApplication.setFont()`` 側で設定する。

    Returns:
        ``QApplication.setStyleSheet()`` に渡す QSS 文字列。
    """
    return f"""
/* === LoRAIro Theme v1 — SSoT: docs/design/theme-v1/hifi-mock.html === */

QMainWindow, QDialog {{
    background-color: {PAPER};
}}
QWidget {{
    color: {INK};
}}
QWidget:disabled {{
    color: {INK_FAINT};
}}
QLabel {{
    background: transparent;
}}

/* --- ナビタブ (mock .nav): アクティブ = accent 下線 + 太字 --- */
QTabWidget::pane {{
    border: 1px solid {LINE};
    background-color: {PAPER};
    top: -1px;
}}
QTabBar {{
    background: {PAPER_SHADE};
}}
QTabBar::tab {{
    background: transparent;
    color: {INK_SOFT};
    padding: 7px {SPACE_4}px;
    border: none;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:hover {{
    color: {INK};
}}
QTabBar::tab:selected {{
    color: {INK};
    font-weight: 600;
    border-bottom: 2px solid {ACCENT};
    background: {PAPER};
}}
QTabBar::tab:focus {{
    color: {INK};
    border-bottom: 2px solid {ACCENT_BORDER};
}}

/* --- ボタン (mock .btn) --- */
QPushButton {{
    background-color: {CARD};
    color: {INK};
    border: 1px solid {LINE_STRONG};
    border-radius: {RADIUS}px;
    padding: {SPACE_1}px {SPACE_3}px;
}}
QPushButton:hover {{
    border-color: {ACCENT};
    color: {ACCENT};
}}
QPushButton:focus, QToolButton:focus {{
    border-color: {ACCENT};
}}
QPushButton:pressed {{
    background-color: {ACCENT_SOFT};
}}
QPushButton:disabled {{
    background-color: {PAPER_SHADE};
    color: {INK_FAINT};
    border-color: {LINE};
}}
QPushButton:default {{
    background-color: {ACCENT};
    border-color: {ACCENT};
    color: {TEXT_ON_ACCENT};
    font-weight: 600;
}}
QPushButton:default:hover {{
    background-color: {ACCENT_HOVER};
    color: {TEXT_ON_ACCENT};
}}
QToolButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {RADIUS}px;
    padding: 2px 6px;
}}
QToolButton:hover {{
    background-color: {PAPER_SHADE};
    border-color: {LINE_STRONG};
}}

/* --- チェックボックス / checkable QGroupBox 折りたたみ (選択系: radio とトーン統一) --- */
/* checkable QGroupBox の見出しチェックは QGroupBox::indicator で描画されるため、
   QCheckBox::indicator と同一ルールをセレクタ併記で共有する (#1092 / #1146)。 */
QCheckBox {{
    spacing: 7px;
    background: transparent;
}}
QCheckBox::indicator, QGroupBox::indicator {{
    width: 16px;
    height: 16px;
}}
/* 未チェック枠は INK_SOFT (背景 PAPER に対し ~7:1 と十分なコントラスト、#1092)。
   LINE_STRONG (~1.4:1) では枠が視認できなかった。 */
QCheckBox::indicator:unchecked, QGroupBox::indicator:unchecked {{
    border: 1px solid {INK_SOFT};
    border-radius: 3px;
    background: {CARD};
}}
QCheckBox::indicator:unchecked:hover, QGroupBox::indicator:unchecked:hover {{
    border-color: {ACCENT};
}}
/* checked は ACCENT 塗り + 白 ✓ (実ファイル SVG、#1092)。 */
QCheckBox::indicator:checked, QGroupBox::indicator:checked {{
    border: 1px solid {ACCENT};
    border-radius: 3px;
    background: {ACCENT};
    image: url({CHECK_ICON_PATH});
}}
QCheckBox::indicator:checked:hover, QGroupBox::indicator:checked:hover {{
    border-color: {ACCENT_HOVER};
    background: {ACCENT_HOVER};
}}
QCheckBox::indicator:focus, QGroupBox::indicator:focus {{
    border-color: {ACCENT};
}}
QCheckBox:disabled {{
    color: {INK_FAINT};
}}
QCheckBox::indicator:disabled, QGroupBox::indicator:disabled {{
    border-color: {LINE};
    background: {PAPER_SHADE};
}}
/* checked のまま disabled でも「塗り + ✓」を残し unchecked と区別する (accent 減光) */
QCheckBox::indicator:checked:disabled, QGroupBox::indicator:checked:disabled {{
    border-color: {LINE_STRONG};
    background: {ACCENT_SOFT};
    image: url({CHECK_ICON_PATH});
}}

/* --- 入力欄 (mock .input) --- */
QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox,
QDateEdit, QDateTimeEdit, QTimeEdit {{
    background-color: {CARD};
    color: {INK};
    border: 1px solid {LINE};
    border-radius: {RADIUS}px;
    padding: 3px {SPACE_2}px;
    selection-background-color: {ACCENT_SOFT};
    selection-color: {INK};
}}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus,
QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {ACCENT};
}}
QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled,
QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background-color: {PAPER_SHADE};
    color: {INK_FAINT};
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: center right;
    border: none;
    width: 18px;
}}
/* 矢印マークは ::drop-down (ボタン領域) ではなく ::down-arrow サブコントロールで
   描画する。::drop-down に image を置くとボタン地の描画になり矢印が復活しない
   (Qt 公式 stylesheet 例に準拠、#1255)。 */
QComboBox::down-arrow {{
    image: url({DROPDOWN_ARROW_ICON_PATH});
    width: 12px;
    height: 12px;
}}
QComboBox QAbstractItemView {{
    background-color: {CARD};
    color: {INK};
    border: 1px solid {LINE};
    selection-background-color: {ACCENT_SOFT};
    selection-color: {INK};
}}

/* --- テーブル / ツリー / リスト (mock .tbl) --- */
QTableView, QTreeView, QListView, QListWidget {{
    background-color: {CARD};
    alternate-background-color: {PAPER};
    color: {INK};
    border: 1px solid {LINE};
    gridline-color: {LINE};
    selection-background-color: {ACCENT_SOFT};
    selection-color: {INK};
}}
QTableView::item:hover, QTreeView::item:hover, QListView::item:hover {{
    background-color: {PAPER_SHADE};
}}
QTableView::item:selected, QTreeView::item:selected, QListView::item:selected {{
    background-color: {ACCENT_SOFT};
    color: {INK};
}}
QHeaderView::section {{
    background-color: {PAPER_SHADE};
    color: {INK_SOFT};
    border: none;
    border-bottom: 1px solid {LINE_STRONG};
    padding: {SPACE_1}px {SPACE_2}px;
    font-size: {FONT_SIZE_SMALL}px;
    font-weight: 600;
}}
QTableCornerButton::section {{
    background-color: {PAPER_SHADE};
    border: none;
    border-bottom: 1px solid {LINE_STRONG};
}}

/* --- スクロールバー --- */
QScrollBar:vertical {{
    background: transparent;
    width: 12px;
    margin: 0;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 12px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {LINE_STRONG};
    border-radius: 4px;
    min-height: 24px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: {LINE_STRONG};
    border-radius: 4px;
    min-width: 24px;
    margin: 2px;
}}
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover {{
    background: {INK_FAINT};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0;
    height: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: transparent;
}}

/* --- グループボックス (mock .card) --- */
QGroupBox {{
    background-color: {CARD};
    border: 1px solid {LINE};
    border-radius: {RADIUS}px;
    margin-top: {SPACE_2}px;
    padding-top: {SPACE_2}px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: {SPACE_2}px;
    padding: 0 {SPACE_1}px;
    color: {INK};
    font-weight: 600;
}}

/* --- ツールチップ / メニュー --- */
QToolTip {{
    background-color: {CARD};
    color: {INK};
    border: 1px solid {LINE_STRONG};
    padding: {SPACE_1}px 6px;
}}
QMenu {{
    background-color: {CARD};
    color: {INK};
    border: 1px solid {LINE};
}}
QMenu::item {{
    padding: {SPACE_1}px 20px;
}}
QMenu::item:selected {{
    background-color: {ACCENT_SOFT};
    color: {INK};
}}
QMenu::separator {{
    height: 1px;
    background: {LINE};
    margin: {SPACE_1}px {SPACE_2}px;
}}
QMenuBar {{
    background-color: {PAPER_SHADE};
    color: {INK};
}}
QMenuBar::item:selected {{
    background-color: {ACCENT_SOFT};
}}

/* --- プログレスバー (mock .prog): 進行 = info 色 --- */
QProgressBar {{
    background-color: {PAPER_SHADE};
    border: 1px solid {LINE};
    border-radius: {SPACE_1}px;
    text-align: center;
    color: {INK_SOFT};
    font-size: {FONT_SIZE_SMALL}px;
}}
QProgressBar::chunk {{
    background-color: {INFO};
    border-radius: {RADIUS_BADGE}px;
}}

/* --- その他 --- */
QStatusBar {{
    background-color: {PAPER_SHADE};
    border-top: 1px solid {LINE};
}}
QSplitter::handle {{
    background-color: {LINE};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
"""


def _build_light_palette() -> QPalette:
    """Theme v1 のフル light パレットを構築する。

    Windows ダークモード等、OS テーマが優先されるケースで QSS が届かない
    ウィジェット（コンテナ背景等）のフォールバックとして機能する。
    """
    p = QPalette()

    roles_light: list[tuple[QPalette.ColorRole, str]] = [
        (QPalette.ColorRole.Window, PAPER),
        (QPalette.ColorRole.WindowText, INK),
        (QPalette.ColorRole.Base, CARD),
        (QPalette.ColorRole.AlternateBase, PAPER),
        (QPalette.ColorRole.Text, INK),
        (QPalette.ColorRole.BrightText, TEXT_ON_ACCENT),
        (QPalette.ColorRole.Button, PAPER_SHADE),
        (QPalette.ColorRole.ButtonText, INK),
        (QPalette.ColorRole.Highlight, ACCENT_SOFT),
        (QPalette.ColorRole.HighlightedText, INK),
        (QPalette.ColorRole.Link, ACCENT),
        (QPalette.ColorRole.LinkVisited, ACCENT_HOVER),
        (QPalette.ColorRole.ToolTipBase, CARD),
        (QPalette.ColorRole.ToolTipText, INK),
        (QPalette.ColorRole.PlaceholderText, INK_MUTED),
        (QPalette.ColorRole.Mid, LINE),
        (QPalette.ColorRole.Midlight, PAPER_SHADE),
        (QPalette.ColorRole.Light, "#ffffff"),
        (QPalette.ColorRole.Dark, LINE_STRONG),
        (QPalette.ColorRole.Shadow, LINE_STRONG),
    ]

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        for role, hex_color in roles_light:
            p.setColor(group, role, QColor(hex_color))

    roles_disabled: list[tuple[QPalette.ColorRole, str]] = [
        (QPalette.ColorRole.Window, PAPER_SHADE),
        (QPalette.ColorRole.WindowText, INK_FAINT),
        (QPalette.ColorRole.Base, PAPER_SHADE),
        (QPalette.ColorRole.Text, INK_FAINT),
        (QPalette.ColorRole.Button, PAPER_SHADE),
        (QPalette.ColorRole.ButtonText, INK_FAINT),
        (QPalette.ColorRole.Highlight, PAPER_SHADE),
        (QPalette.ColorRole.HighlightedText, INK_FAINT),
    ]
    for role, hex_color in roles_disabled:
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(hex_color))

    return p


def apply_theme(app: QApplication) -> None:
    """Theme v1 を QApplication に適用する。

    Windows ダークモード等の OS テーマを Fusion スタイルで切り離し、
    light パレットを明示した上でグローバル QSS を上乗せする。

    Args:
        app: 適用対象の QApplication。
    """
    # Fusion スタイルはプラットフォーム固有 UI を描画せず OS ダークモードを無視する。
    # これにより QSS が全ウィジェットで一貫して機能する。
    fusion = QStyleFactory.create("Fusion")
    if fusion is not None:
        app.setStyle(fusion)

    app.setPalette(_build_light_palette())
    app.setStyleSheet(build_global_qss())
    logger.info("Theme v1 グローバル QSS を適用しました (Fusion style)")
