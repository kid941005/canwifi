"""统一的浅色界面主题：深蓝状态卡、暖橙主操作与清晰的分层表单。"""

import os
import sys


def _asset_url(filename):
    if getattr(sys, "_MEIPASS", None):
        base_dir = sys._MEIPASS
    else:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return (os.path.join(base_dir, "assets", filename)).replace("\\", "/")


def build_stylesheet():
    chevron = _asset_url("chevron_down.png")
    check = _asset_url("check.png")
    return """
QMainWindow, QDialog {
    background-color: #F3F5F9;
}

/* 滚动区只负责在小屏提供纵向滚动，不改变正常尺寸下的卡片外观。 */
QScrollArea#contentScroll {
    background: transparent;
    border: none;
}
QScrollArea#contentScroll > QWidget > QWidget {
    background: transparent;
}
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 6px 1px;
}
QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 3px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}

QWidget {
    font-family: 'Microsoft YaHei UI';
    color: #0F172A;
}

QToolTip {
    color: #F8FAFC;
    background-color: #172033;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 8px;
    font-size: 12px;
}

/* ---------- 品牌栏 ---------- */
#brandTitle {
    color: #0F172A;
    font-family: 'Segoe UI';
    font-size: 24px;
    font-weight: 700;
}

#brandSubtitle {
    color: #64748B;
    font-size: 11px;
    font-weight: 500;
}

#versionBadge {
    color: #475569;
    background-color: #E8EDF5;
    border: 1px solid #DCE4EF;
    border-radius: 11px;
    padding: 3px 10px;
    font-family: 'Segoe UI';
    font-size: 11px;
    font-weight: 600;
}

/* ---------- 状态主视觉 ---------- */
#heroCard {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                                stop:0 #0B1220, stop:0.52 #14233B, stop:1 #243B61);
    border: 1px solid #223859;
    border-radius: 20px;
}

#heroTitle {
    color: #FFFFFF;
    font-size: 22px;
    font-weight: 700;
}

#heroSubtitle {
    color: #B8C6DA;
    font-size: 12px;
}

#statusLabel {
    color: #E2E8F0;
    background-color: rgba(148, 163, 184, 35);
    border: 1px solid rgba(203, 213, 225, 40);
    border-radius: 11px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
}

#statusLabel[state="running"] {
    color: #BBF7D0;
    background-color: rgba(74, 222, 128, 30);
    border: 1px solid rgba(134, 239, 172, 70);
}

#statusLabel[state="busy"], #statusLabel[state="warning"] {
    color: #FDE68A;
    background-color: rgba(251, 191, 36, 30);
    border: 1px solid rgba(253, 230, 138, 70);
}

#statusLabel[state="error"] {
    color: #FECACA;
    background-color: rgba(248, 113, 113, 35);
    border: 1px solid rgba(252, 165, 165, 75);
}

/* ---------- 设置卡片 ---------- */
#settingsCard {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 18px;
}

#divider {
    background-color: #EEF2F6;
    border: none;
}

#sectionTitle {
    color: #0F172A;
    font-size: 15px;
    font-weight: 700;
}

#sectionMeta {
    color: #64748B;
    font-size: 11px;
}

#fieldLabel, #inputLabel {
    color: #334155;
    font-size: 12px;
    font-weight: 600;
}

#adapterHint {
    color: #64748B;
    font-size: 11px;
    padding: 1px 1px 0 1px;
}

#adapterHint[tone="warning"] {
    color: #B45309;
}

#adapterHint[tone="error"] {
    color: #B91C1C;
}

#adapterHint[tone="running"] {
    color: #047857;
}

#adapterCombo, #bandCombo {
    background-color: #F8FAFC;
    border: 1px solid #DCE3ED;
    border-radius: 10px;
    padding: 0 36px 0 13px;
    color: #0F172A;
    font-size: 13px;
    font-weight: 500;
}

#adapterCombo:hover, #bandCombo:hover {
    background-color: #FFFFFF;
    border-color: #FDBA74;
}

#adapterCombo:focus, #bandCombo:focus {
    background-color: #FFFFFF;
    border-color: #F97316;
    color: #0F172A;
}

#adapterCombo:disabled, #bandCombo:disabled {
    background-color: #F1F5F9;
    color: #64748B;
    border-color: #E2E8F0;
}

#adapterCombo::drop-down, #bandCombo::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 36px;
    border: none;
    background-color: transparent;
}

#adapterCombo::down-arrow, #bandCombo::down-arrow {
    image: url("__CHEVRON__");
    width: 14px;
    height: 14px;
}

QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #DCE3ED;
    border-radius: 8px;
    padding: 4px;
    outline: none;
    selection-background-color: #FFF1E6;
    selection-color: #9A3412;
}

QComboBox QAbstractItemView::item {
    min-height: 34px;
    padding-left: 8px;
}

#preflightLink {
    background-color: transparent;
    color: #2563EB;
    border: 1px solid #BFDBFE;
    border-radius: 8px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}

#preflightLink:hover {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border-color: #93C5FD;
}

#preflightLink:disabled {
    color: #94A3B8;
    border-color: #E2E8F0;
}

#secondaryButton {
    background-color: #FFFFFF;
    color: #334155;
    border: 1px solid #DCE3ED;
    border-radius: 10px;
    padding: 0 12px;
    font-size: 12px;
    font-weight: 600;
}

#secondaryButton:hover {
    background-color: #FFF7ED;
    color: #9A3412;
    border-color: #FDBA74;
}

#secondaryButton:pressed {
    background-color: #FFEDD5;
}

#secondaryButton:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
}

#ssidInput, #ssid24Input, #inputContainer {
    background-color: #F8FAFC;
    border: 1px solid #DCE3ED;
    border-radius: 10px;
}

#ssidInput, #ssid24Input {
    padding: 0 13px;
    color: #0F172A;
    font-size: 13px;
    selection-background-color: #FED7AA;
    selection-color: #7C2D12;
}

#ssidInput:hover, #ssid24Input:hover, #inputContainer:hover {
    background-color: #FFFFFF;
    border-color: #FDBA74;
}

#ssidInput:focus, #ssid24Input:focus, #inputContainer[focused="true"] {
    background-color: #FFFFFF;
    border-color: #F97316;
}

#ssidInput:disabled, #ssid24Input:disabled {
    background-color: #F1F5F9;
    color: #64748B;
    border-color: #E2E8F0;
}

#inputContainer:disabled {
    background-color: #F1F5F9;
    border-color: #E2E8F0;
}

#passwordInput {
    border: none;
    padding: 0 4px 0 13px;
    background-color: transparent;
    color: #0F172A;
    font-size: 13px;
    selection-background-color: #FED7AA;
    selection-color: #7C2D12;
}

#passwordInput:disabled {
    color: #64748B;
}

#togglePasswordButton {
    border: none;
    background-color: transparent;
    margin-right: 4px;
    border-radius: 10px;
    padding: 0;
}

#togglePasswordButton:hover {
    background-color: #F1F5F9;
}

#autostartCheckBox, #separateSsidCheckBox {
    color: #334155;
    font-size: 12px;
    font-weight: 600;
    spacing: 9px;
}

#autostartCheckBox::indicator, #separateSsidCheckBox::indicator {
    width: 18px;
    height: 18px;
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 5px;
}

#autostartCheckBox::indicator:hover, #separateSsidCheckBox::indicator:hover {
    border-color: #F97316;
}

#autostartCheckBox::indicator:checked, #separateSsidCheckBox::indicator:checked {
    background-color: #F97316;
    border-color: #F97316;
    image: url("__CHECK__");
}

#autostartCheckBox:disabled, #separateSsidCheckBox:disabled {
    color: #94A3B8;
}

#autostartCheckBox::indicator:disabled, #separateSsidCheckBox::indicator:disabled {
    background-color: #F1F5F9;
    border-color: #E2E8F0;
}

#autostartHint {
    color: #64748B;
    font-size: 11px;
    padding-left: 27px;
}

/* ---------- 操作按钮 ---------- */
#primaryButton {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FBBF24, stop:1 #FB923C);
    color: #201504;
    border: none;
    border-radius: 12px;
    padding: 0 18px;
    font-size: 14px;
    font-weight: 700;
}

#primaryButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FDE68A, stop:1 #FDBA74);
}

#primaryButton:pressed {
    background: #F59E0B;
}

#primaryButton[variant="danger"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #EF4444, stop:1 #DC2626);
    color: #FFFFFF;
}

#primaryButton[variant="danger"]:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #F87171, stop:1 #EF4444);
}

#primaryButton[variant="danger"]:pressed {
    background: #B91C1C;
}

#primaryButton:disabled {
    background: #E2E8F0;
    color: #94A3B8;
}

#primaryButton[variant="danger"]:disabled {
    background: #FECACA;
    color: #991B1B;
}

#speedTestButton {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #D6DEE9;
    border-radius: 12px;
    padding: 0 18px;
    font-size: 13px;
    font-weight: 600;
}

#speedTestButton:hover {
    background-color: #F8FAFC;
    color: #9A3412;
    border-color: #FDBA74;
}

#speedTestButton:pressed {
    background-color: #FFF7ED;
}

#speedTestButton:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
}

#copyrightLabel {
    color: #64748B;
    font-size: 11px;
}

/* ---------- 可选热点 MAC（沿用同一套输入/勾选视觉） ---------- */
#hotspotMacInput {
    background-color: #F8FAFC;
    border: 1px solid #DCE3ED;
    border-radius: 10px;
    padding: 0 13px;
    color: #0F172A;
    font-size: 13px;
    selection-background-color: #FED7AA;
    selection-color: #7C2D12;
}

#hotspotMacInput:hover {
    background-color: #FFFFFF;
    border-color: #FDBA74;
}

#hotspotMacInput:focus {
    background-color: #FFFFFF;
    border-color: #F97316;
}

#hotspotMacInput:disabled {
    background-color: #F1F5F9;
    color: #64748B;
    border-color: #E2E8F0;
}

#macHint {
    color: #64748B;
    font-size: 11px;
}

#customMacCheckBox {
    color: #334155;
    font-size: 12px;
    font-weight: 600;
    spacing: 9px;
}

#customMacCheckBox::indicator {
    width: 18px;
    height: 18px;
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 5px;
}

#customMacCheckBox::indicator:hover {
    border-color: #F97316;
}

#customMacCheckBox::indicator:checked {
    background-color: #F97316;
    border-color: #F97316;
    image: url("__CHECK__");
}

#customMacCheckBox:disabled {
    color: #94A3B8;
}

#customMacCheckBox::indicator:disabled {
    background-color: #F1F5F9;
    border-color: #E2E8F0;
}

/* ---------- 通用消息框 ---------- */
QMessageBox {
    background-color: #FFFFFF;
}

QMessageBox QLabel {
    color: #1E293B;
    font-size: 13px;
}

QMessageBox QPushButton {
    min-width: 82px;
    min-height: 32px;
    border-radius: 8px;
    border: 1px solid #DCE3ED;
    background-color: #FFFFFF;
    color: #334155;
    font-size: 12px;
    font-weight: 500;
    padding: 2px 12px;
}

QMessageBox QPushButton:hover {
    background-color: #FFF7ED;
    border-color: #FDBA74;
}

QMessageBox QPushButton:default {
    background-color: #F97316;
    border-color: #F97316;
    color: #FFFFFF;
}

/* ---------- 网络测速面板 ---------- */
#speedHero {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                                stop:0 #0B1220, stop:0.52 #14233B, stop:1 #243B61);
    border: 1px solid #223859;
    border-radius: 18px;
}

#speedTitle {
    color: #FFFFFF;
    font-size: 22px;
    font-weight: 700;
}

#speedSubtitle {
    color: #B8C6DA;
    font-size: 12px;
}

#metricCard {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 14px;
}

#metricDot {
    border: none;
    border-radius: 4px;
}

#metricDot[metric="latency"] {
    background-color: #F97316;
}

#metricDot[metric="download"] {
    background-color: #3B82F6;
}

#metricDot[metric="upload"] {
    background-color: #10B981;
}

#metricName {
    color: #64748B;
    font-size: 11px;
    font-weight: 500;
}

#metricValue {
    color: #0F172A;
    font-family: 'Segoe UI';
    font-size: 28px;
    font-weight: 700;
}

#phaseLabel {
    color: #334155;
    font-size: 12px;
    font-weight: 600;
}

#speedTip {
    background-color: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
}

#speedNote {
    color: #64748B;
    font-size: 11px;
}

#speedError {
    color: #B91C1C;
    background-color: #FEF2F2;
    border: 1px solid #FECACA;
    border-radius: 10px;
    padding: 9px 10px;
    font-size: 12px;
}

#speedPrimaryButton {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FBBF24, stop:1 #FB923C);
    color: #201504;
    border: 1px solid transparent;
    border-radius: 12px;
    padding: 0 20px;
    font-size: 14px;
    font-weight: 700;
}

#speedPrimaryButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FDE68A, stop:1 #FDBA74);
}

#speedPrimaryButton:pressed {
    background: #F59E0B;
}

#speedPrimaryButton[variant="stop"] {
    background: #FFFFFF;
    color: #B91C1C;
    border: 1px solid #FCA5A5;
}

#speedPrimaryButton[variant="stop"]:hover {
    background: #FEF2F2;
    border-color: #F87171;
}

#speedPrimaryButton[variant="stop"]:pressed {
    background: #FEE2E2;
}

#speedPrimaryButton:disabled, #speedPrimaryButton[variant="stop"]:disabled {
    background: #E2E8F0;
    color: #94A3B8;
    border: 1px solid #E2E8F0;
}

#speedProgress {
    background-color: #E2E8F0;
    border: none;
    border-radius: 4px;
}

#speedProgress::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #F97316, stop:1 #FBBF24);
    border-radius: 4px;
}
/* ---------- 键盘焦点（与鼠标悬停分开，保证 Tab 导航可见） ---------- */
#primaryButton:focus, #speedPrimaryButton:focus, #secondaryButton:focus, #speedTestButton:focus {
    border: 2px solid #0F172A;
}
#primaryButton[variant="danger"]:focus {
    border-color: #FFFFFF;
}
#speedPrimaryButton[variant="stop"]:focus {
    border-color: #0F172A;
}
#togglePasswordButton:focus {
    border: 2px solid #F97316;
}
#autostartCheckBox::indicator:focus, #separateSsidCheckBox::indicator:focus, #customMacCheckBox::indicator:focus {
    border: 2px solid #0F172A;
}

""".replace("__CHEVRON__", chevron).replace("__CHECK__", check)


MAIN_STYLE = build_stylesheet()
