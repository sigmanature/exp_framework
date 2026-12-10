"""视觉主题：参照 Perfetto UI 的浅色风格（灰底导航栏 + 白色内容区 + 蓝色强调）。

集中在一处，面板只设 objectName（nav / navPane / navCaption / content /
title / subtitle / hint / code / primary / danger），不各自写样式。
"""
from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

from exp_framework.ui import palette

ACCENT = "#3d5a8d"        # Perfetto 选中/主按钮蓝
ACCENT_HOVER = "#34507f"
ACCENT_SOFT = "#dde5f2"   # 树选中行（浅蓝，保证文字可读）
NAV_BG = "#eef0f4"
BORDER = "#d4d8df"
TEXT = "#202124"
MUTED = "#6b7280"


def _tone_rules() -> str:
    """审计结论条 / 徽章按 tone 属性着色的规则。色值全部来自 palette（成败配色的唯一来源），这里不手写十六进制。"""
    out = []
    for tone in palette.TONES:
        fg, bg, bd = palette.fg(tone), palette.bg(tone), palette.border(tone)
        out.append(f'QFrame#auditBanner[tone="{tone}"] {{ background: {bg}; border: 1px solid {bd}; border-left: 6px solid {fg}; border-radius: 4px; }}')
        out.append(f'QLabel#auditHeadline[tone="{tone}"] {{ color: {fg}; }}')
        out.append(f'QLabel#auditBadge[tone="{tone}"] {{ color: {fg}; background: {bg}; border: 1px solid {bd}; border-radius: 9px; padding: 1px 9px; font-weight: 600; }}')
    return "\n".join(out)

_QSS = f"""
QMainWindow, QDialog {{ background: #f6f7f9; }}
QWidget {{ color: {TEXT}; }}

/* ---- 工具栏 ---- */
QToolBar {{
    background: #ffffff; border: none; border-bottom: 1px solid {BORDER};
    padding: 4px 8px; spacing: 6px;
}}
QToolBar QLabel {{ color: {MUTED}; padding-left: 6px; }}
QToolBar QToolButton {{
    padding: 5px 10px; border-radius: 4px; border: 1px solid transparent;
}}
QToolBar QToolButton:hover {{ background: #eef1f6; border-color: {BORDER}; }}
QToolBar QToolButton#primary {{
    background: {ACCENT}; color: white; font-weight: 600; padding: 5px 14px;
}}
QToolBar QToolButton#primary:hover {{ background: {ACCENT_HOVER}; }}

/* ---- 左侧模式栏：导航，不是工具栏 ---- */
QToolBar#toolbar_modes {{
    background: {NAV_BG}; border: none; border-right: 1px solid {BORDER};
    padding: 6px 4px; spacing: 2px;
}}
QToolBar#toolbar_modes QToolButton {{
    padding: 10px 6px; border-radius: 6px; color: {MUTED};
}}
QToolBar#toolbar_modes QToolButton:hover {{ background: #ffffff; color: {TEXT}; }}
QToolBar#toolbar_modes QToolButton:checked {{
    background: {ACCENT_SOFT}; color: {ACCENT}; font-weight: 600;
}}

/* ---- 测试目标：传输卡片（参照 Perfetto 的 Record 页）---- */
QFrame#transportCard {{
    background: #ffffff; border: 1px solid {BORDER}; border-radius: 8px;
}}
QFrame#transportCard:hover, QFrame#transportCard:focus {{ border-color: {ACCENT}; }}
QFrame#transportCard[selected="true"] {{ border: 2px solid {ACCENT}; background: #f3f6fb; }}
QFrame#transportCard QLabel {{ padding-left: 0; background: transparent; }}
QLabel#cardTitle {{ color: {TEXT}; font-weight: 700; font-size: 14px; }}
QLabel#cardCaption {{ color: {MUTED}; font-size: 11px; }}
QLabel#cardNote {{ color: #b45309; font-size: 11px; }}
QLabel#testResult {{ color: {MUTED}; padding-left: 2px; }}
QLabel#testResult[state="ok"] {{ color: #1b7f3b; }}
QLabel#testResult[state="fail"] {{ color: #b00020; }}

/* ---- 停靠面板标题 ---- */
QDockWidget::title {{
    background: #ffffff; padding: 6px 10px; border-bottom: 1px solid {BORDER};
    font-weight: 600;
}}
QMainWindow::separator {{ background: {BORDER}; width: 1px; height: 1px; }}
QMainWindow::separator:hover {{ background: {ACCENT}; }}

/* ---- Perfetto 风格导航栏 ---- */
QWidget#navPane {{ background: {NAV_BG}; }}
QLabel#navCaption {{
    color: {MUTED}; font-weight: 600; padding: 4px 16px 2px 16px;
}}
QListWidget#nav {{
    background: {NAV_BG}; border: none; outline: none; padding: 2px 0;
}}
QListWidget#nav::item {{ padding: 7px 16px; border: none; }}
QListWidget#nav::item:hover {{ background: #e1e6ee; }}
QListWidget#nav::item:selected {{ background: {ACCENT}; color: white; }}

/* ---- 内容区 ---- */
QWidget#content {{ background: #ffffff; }}
QLabel#title {{ font-size: 16pt; font-weight: 600; padding: 2px 0; }}
QLabel#subtitle {{ color: {MUTED}; padding-bottom: 4px; }}
QLabel#hint {{ color: {MUTED}; }}

/* ---- 输入控件 ---- */
QLineEdit, QComboBox, QPlainTextEdit {{
    background: #ffffff; border: 1px solid {BORDER}; border-radius: 4px;
    padding: 4px 6px; selection-background-color: {ACCENT};
}}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border-color: {ACCENT};
}}
QPlainTextEdit#code {{ background: #fafbfc; }}
QPushButton {{
    background: #ffffff; border: 1px solid {BORDER}; border-radius: 4px;
    padding: 5px 12px;
}}
QPushButton:hover {{ background: #eef1f6; }}
QPushButton:pressed {{ background: #e1e6ee; }}
QPushButton#primary {{ background: {ACCENT}; color: white; border-color: {ACCENT}; }}
QPushButton#danger {{ color: #b3261e; }}

/* ---- 树 / 表 ---- */
QTreeView, QTreeWidget, QListWidget {{
    background: #ffffff; border: 1px solid {BORDER}; border-radius: 4px;
    alternate-background-color: #f8f9fb; outline: none;
}}
QTreeView::item, QTreeWidget::item {{ padding: 3px 2px; }}
QTreeView::item:hover, QTreeWidget::item:hover {{ background: #f0f3f8; }}
QTreeView::item:selected, QTreeWidget::item:selected {{
    background: {ACCENT_SOFT}; color: {TEXT};
}}
QHeaderView::section {{
    background: #f6f7f9; border: none; border-bottom: 1px solid {BORDER};
    border-right: 1px solid #e6e8ec; padding: 5px 6px; color: {MUTED};
    font-weight: 600;
}}

/* ---- 标签页 ---- */
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{
    background: transparent; padding: 7px 14px; border: none;
    border-bottom: 2px solid transparent; color: {MUTED};
}}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom-color: {ACCENT}; }}
QTabBar::tab:hover {{ color: {TEXT}; }}

QStatusBar {{ background: #ffffff; border-top: 1px solid {BORDER}; color: {MUTED}; }}
QSplitter::handle {{ background: {BORDER}; }}
QSplitter::handle:horizontal {{ width: 1px; }}
QSplitter::handle:vertical {{ height: 1px; }}

/* ---- 审计面板：结论条 / 徽章 / 分层字号 ---- */
QLabel#auditHeadline {{ font-size: 22px; font-weight: 700; }}
QLabel#auditDetail {{ color: {TEXT}; font-size: 13px; }}
QLabel#auditMeta {{ color: {MUTED}; font-size: 12px; }}
QLabel#auditBadge {{ font-size: 12px; }}
QLabel#auditSection {{ color: {TEXT}; font-size: 14px; font-weight: 700; }}
QPlainTextEdit#auditPreview {{ font-family: "DejaVu Sans Mono", "Menlo", "Consolas", monospace; font-size: 12px; background: #ffffff; }}
QLabel#auditFileNote {{ color: {MUTED}; font-size: 13px; padding: 24px; }}
{_tone_rules()}
"""


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")  # 各平台一致的基础绘制，QSS 在其上生效
    font = QFont()
    font.setFamilies(["Roboto", "Inter", "Noto Sans CJK SC", "Noto Sans SC",
                      "Microsoft YaHei", "sans-serif"])
    font.setPointSize(10)
    app.setFont(font)
    pal = app.palette()
    pal.setColor(QPalette.Highlight, QColor(ACCENT))
    pal.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    app.setPalette(pal)
    app.setStyleSheet(_QSS)
