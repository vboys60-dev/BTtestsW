#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Wed Mar 25 15:42:48 2026

@author: lianshi
"""

import sys
import os
import logging
import logging.handlers

# pyqtgraph 若偵測到系統同時裝有多套 Qt binding (PyQt5/PyQt6/PySide6...)，
# 預設可能選到跟本程式（PyQt5）不同的一套，導致 QApplication 不匹配而崩潰。
# 必須在 `import pyqtgraph` 之前強制指定，確保跟其餘程式碼使用同一套 Qt binding。
os.environ.setdefault("PYQTGRAPH_QT_LIB", "PyQt5")

import pyvisa
import time
import csv
import threading
import re
import math
import random
import numpy as np
from collections import deque
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                             QGroupBox, QLabel, QLineEdit, QComboBox, QCheckBox, QPushButton,
                             QTableWidget, QTableWidgetItem, QFileDialog, QMessageBox,
                             QColorDialog, QGridLayout, QSplitter,
                             QProgressBar, QSpinBox)
from PyQt5.QtCore import QThread, pyqtSignal, Qt, QPointF, QTimer
from PyQt5.QtGui import QColor

import pyqtgraph as pg

log = logging.getLogger("bt2152")


def _setup_logging():
    """背景錯誤記錄器：寫到 logs/bt2152.log（1MB x 5 份輪替）。

    PyQt5 的 slot、QTimer 與 QThread.run 內的未處理例外都會交給 sys.excepthook
    （不是 threading.excepthook），掛上它即可把例外寫進日誌；長時間無人看管的測試，
    出錯時這份檔案是唯一線索。
    """
    if log.handlers:
        return
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    try:
        os.makedirs(d, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(
            os.path.join(d, "bt2152.log"), maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    except OSError:
        h = logging.StreamHandler()      # 日誌目錄不可寫時退回 stderr，不讓程式起不來
        log.warning("日誌目錄不可寫，改輸出到 stderr")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.info("=== 啟動 python=%s pyvisa=%s pyqtgraph=%s ===",
             sys.version.split()[0], pyvisa.__version__, pg.__version__)

    def _sys_hook(t, v, tb):
        log.critical("未處理例外", exc_info=(t, v, tb))   # 執行緒名稱在日誌格式裡
        sys.__excepthook__(t, v, tb)

    sys.excepthook = _sys_hook


# 標記線色盤（最多同時釘選 2 條，依序指派不同顏色）
MARKER_COLORS = ['#e63946', '#2a9d8f']

# 深色主題 QSS（取代 Qt 預設淺色系統風格；按鈕等需要語意色的元件仍保留各自的 inline setStyleSheet，
# 其優先權高於這裡的全域規則，不會互相衝突）
DARK_QSS = """
QMainWindow, QWidget {
    background-color: #1e1f26;
    color: #e8e8ea;
    font-size: 13px;
}
QGroupBox {
    background-color: #2a2b33;
    border: 1px solid #3a3b45;
    border-radius: 8px;
    margin-top: 10px;
    padding-top: 6px;
    font-weight: bold;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #c9c9cf;
}
QLabel {
    color: #c9c9cf;
    background: transparent;
}
QLineEdit, QComboBox, QSpinBox {
    background-color: #33343d;
    border: 1px solid #4a4b56;
    border-radius: 4px;
    padding: 3px 6px;
    color: #e8e8ea;
    selection-background-color: #5b8def;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1px solid #5b8def;
}
QLineEdit:read-only {
    color: #9a9ba5;
}
QComboBox QAbstractItemView {
    background-color: #2a2b33;
    color: #e8e8ea;
    selection-background-color: #3d5a80;
}
QCheckBox {
    color: #e8e8ea;
    background: transparent;
}
QPushButton {
    background-color: #33343d;
    border: 1px solid #4a4b56;
    border-radius: 6px;
    padding: 5px 10px;
    color: #e8e8ea;
}
QPushButton:hover {
    background-color: #3d3e4a;
}
QPushButton:pressed {
    background-color: #2a2b33;
}
QPushButton:disabled {
    background-color: #2a2b33;
    color: #6a6b75;
    border: 1px solid #3a3b45;
}
QTableWidget {
    background-color: #26272e;
    alternate-background-color: #2c2d35;
    gridline-color: #3a3b45;
    color: #e8e8ea;
    border: 1px solid #3a3b45;
    selection-background-color: #3d5a80;
}
QHeaderView::section {
    background-color: #2a2b33;
    color: #c9c9cf;
    padding: 4px;
    border: 1px solid #3a3b45;
}
QProgressBar {
    background-color: #33343d;
    border: 1px solid #4a4b56;
    border-radius: 4px;
    text-align: center;
    color: #e8e8ea;
}
QProgressBar::chunk {
    background-color: #3d5a80;
    border-radius: 4px;
}
QSplitter::handle {
    background-color: #3a3b45;
}
QToolTip {
    background-color: #2a2b33;
    color: #e8e8ea;
    border: 1px solid #4a4b56;
}
"""

# ==========================================
# 背景執行緒 1：獨立用於執行 OCV 偵測
# ==========================================
OCV_WAIT_TIMEOUT_S = 300      # OCV 量測正常約數秒；逾時代表指令被拒或保護跳脫
INSITU_WAIT_TIMEOUT_S = 600   # in situ 導線電阻校準最長約 2 分鐘，留 5 倍餘裕


class _PollingThread(QThread):
    """共用的 `SENS:*:AVAIlable?` 輪詢：原本的 while 迴圈沒有逾時也沒有取消旗標，
    指令被拒或保護事件發生時會永久空轉，對應的按鈕就永遠 disabled，關窗也停不下來。"""

    ERR_POLL_S = 5

    def __init__(self, inst):
        super().__init__()
        self.inst = inst
        self._cancelled = False
        self.issued = False  # 已送出 INIT／CAL，取消後才需要 ABORt

    def stop(self):
        self._cancelled = True

    def _wait_available(self, query, timeout_s, settle_s=10):
        """回傳 True=儀器回報完成；False=被 stop() 取消（呼叫端應直接結束，不發 signal）。
        逾時則丟 TimeoutError，由 run() 既有的 except 轉成 finished_signal(False, ...)。

        進入等待迴圈前先等 AVAI? 翻回 0，確認儀器已受理這次的指令。
        `INIT:TEST:OCV` / `CAL:WIRE:RES:INS` 都是 overlapped command，write() 送出後儀器未必
        已開始執行，直接輪詢會讀到上一輪殘留的 1，於是 FETC 取回的是上一輪的舊資料。
        手冊建議用 *OPC? 同步，但 *OPC? 會一路阻塞到操作完成（in situ 校準約 2 分鐘，遠超過
        inst.timeout=10 秒），而且阻塞期間無法取消，closeEvent 就收不掉這個執行緒。
        等 AVAI? 歸零期間維持可取消；settle_s 內沒讀到 0 則查錯並拋例外，禁止取回舊資料。
        此受理判斷未經真機驗證。"""
        settled = False
        settle_deadline = time.monotonic() + settle_s
        while not self._cancelled and time.monotonic() < settle_deadline:
            if int(self.inst.query(query)) == 0:
                settled = True
                break
            time.sleep(0.2)

        if self._cancelled:
            return False
        if not settled:  # 未經真機驗證：未見 0 時不可把殘留的 1 當作本輪完成。
            err = self.inst.query("SYST:ERR?").strip()
            if self._cancelled:
                return False
            try:
                error_code = int(err.split(',', 1)[0])
            except ValueError:
                raise RuntimeError(f"等待 {query} 歸零失敗，無法判讀 SYST:ERR?：{err}")
            if error_code != 0:
                raise RuntimeError(f"儀器拒絕指令（{query} 未歸零）：{err}")
            raise RuntimeError(
                f"等待 {query} 歸零逾時（{settle_s} 秒），SYST:ERR? 無錯誤（{err}）；"
                "儀器未受理指令或狀態不明，停止以避免讀取上一輪舊資料")

        next_error_poll = time.monotonic()
        deadline = next_error_poll + timeout_s
        while not self._cancelled:
            available = int(self.inst.query(query))
            if self._cancelled:
                return False
            if available == 1:
                return True
            if time.monotonic() >= next_error_poll:
                errors = _read_instrument_errors(self.inst)
                if self._cancelled:
                    return False
                if errors:
                    raise RuntimeError(f"等待 {query} 時發生儀器錯誤：" + "; ".join(errors))
                next_error_poll = time.monotonic() + self.ERR_POLL_S
            if time.monotonic() > deadline:
                raise TimeoutError(f"等待 {query} 逾時（{timeout_s} 秒），請檢查儀器狀態或保護事件")
            time.sleep(1)
        return False


class OcvThread(_PollingThread):
    finished_signal = pyqtSignal(bool, str, list, list)

    def __init__(self, inst, min_ocv):
        super().__init__(inst)
        self.min_ocv = min_ocv

    def run(self):
        try:
            _ensure_idle(self.inst, "OCV 前")
            license_reply = self.inst.query("SYST:LIC:CAT?")
            match = re.search(r"[+-]?\d+", license_reply)
            channel_count = int(match.group()) if match else 0
            if not 1 <= channel_count <= 32:
                raise ValueError(f"無法判讀授權通道數（須為 1–32）：{license_reply!r}")

            chanlist = f"(@1:{channel_count})"
            if self._cancelled:
                return
            self.issued = True
            self.inst.write(f"INIT:TEST:OCV 4.5, 0.5, 0.01, 1, {chanlist}")
            if not self._wait_available("SENS:OCV:AVAI?", OCV_WAIT_TIMEOUT_S):
                return

            ocv_reply = self.inst.query(f"FETC:VOLT:OCV? {chanlist}").strip()
            ocv_data = ocv_reply.split(',') if ocv_reply else []
            if len(ocv_data) != channel_count:
                raise ValueError(f"OCV 筆數不符：預期 {channel_count} 筆，收到 {len(ocv_data)} 筆")

            active_channels = []
            valid_ocvs = []
            
            for i, v_str in enumerate(ocv_data, 1):
                v = float(v_str)
                if not math.isfinite(v) or v > SENTINEL_THRESHOLD:
                    v = float('nan')
                if self.min_ocv <= v <= TEST_OVP_V:
                    active_channels.append(i)
                valid_ocvs.append(v)
            
            msg = "OCV偵測完成。" if active_channels else "無通道符合 OCV 電壓範圍。"
            self.finished_signal.emit(True, msg, active_channels, valid_ocvs)
            
        except Exception as e:
            self.finished_signal.emit(False, f"OCV執行錯誤: {str(e)}", [], [])

# ==========================================
# 背景執行緒 2：獨立用於執行 In Situ 校準 (僅針對選用通道)
# ==========================================
class InSituThread(_PollingThread):
    finished_signal = pyqtSignal(bool, str, list)

    def __init__(self, inst, active_channels, cal_level):
        super().__init__(inst)
        self.active_channels = active_channels
        self.cal_level = cal_level

    def run(self):
        try:
            if not self.active_channels:
                self.finished_signal.emit(False, "沒有需要校準的通道。", [])
                return
                
            active_str = ",".join(map(str, self.active_channels))
            
            _ensure_idle(self.inst, "In Situ 校準前")
            if self._cancelled:
                return
            self.inst.write(f"CONF:INS:CURR {self.cal_level}")
            errors = _read_instrument_errors(self.inst)
            if errors:
                raise RuntimeError("設定 In Situ 校準電流失敗：" + "; ".join(errors))
            if self._cancelled:
                return
            self.issued = True
            self.inst.write(f"CAL:WIRE:RES:INS (@{active_str})")
            if not self._wait_available("SENS:WIRE:RES:AVAI?", INSITU_WAIT_TIMEOUT_S):
                return

            res_data = self.inst.query(f"CAL:WIRE:RES:VAL? (@{active_str})").strip().split(',')
            # #10 未經真機驗證：全部通道通過驗證後才可存檔、回報成功。
            try:
                res_data = _validate_wire_res(res_data, self.active_channels, WIRE_RES_MAX_OHM)
            except ValueError as exc:
                try:
                    errors = _read_instrument_errors(self.inst)
                except Exception as read_exc:
                    raise RuntimeError(f"{exc}；讀取儀器錯誤失敗：{read_exc}") from exc
                if errors:
                    raise RuntimeError(f"{exc}；本輪儀器錯誤：" + "; ".join(errors)) from exc
                raise
            # #10 未經真機驗證：本輪有儀器錯誤不存檔；存檔錯誤不否定已驗證的工作值。
            errors = _read_instrument_errors(self.inst)
            if errors:
                raise RuntimeError("本輪儀器錯誤：" + "; ".join(errors))
            self.inst.write("CAL:WIRE:RES:SAVE 1")
            errors = _read_instrument_errors(self.inst)
            msg = ("校準完成，但存檔到記憶體 1 失敗：" + "; ".join(errors) if errors
                   else "In Situ 校準完成，並已存入記憶體 1。")
            self.finished_signal.emit(True, msg, res_data)
            
        except Exception as e:
            # #10 未經真機驗證：失敗後工作值可能已改寫，必須重新校準。
            self.finished_signal.emit(False, f"校準執行錯誤: {e}。{WIRE_RES_FAILURE_NOTE}", [])

# ==========================================
# 背景執行緒 3：用於定時從內部記憶體撈取測試資料
# ==========================================
# 儀器以 +9.91E37 表示「此筆無效」：外部感測器未接、通道觸發 OVP/UVP 保護、電池被拔除等。
# 直接收進繪圖資料會把 Y 軸 autorange 拉到 1e37，其他曲線全被壓平。
SENTINEL_THRESHOLD = 1e30
WIRE_RES_MAX_OHM = 5.0  # #10 未經真機驗證：手冊（BT2152B-prg.md 第 1019 行）導線電阻須在 0~5Ω
# #10 未經真機驗證：共用驗證失敗提示，避免誤以為未 SAVE 就未改寫工作值。
WIRE_RES_FAILURE_NOTE = "儀器揮發性導線電阻值可能已被本次校準改寫且未存檔，須重新校準成功後才能測試"


OPER_MEASURING = 1 << 4
IDLE_GRACE_S = 3  # 前一個操作剛結束時，Measuring 位可能晚一拍歸零
ERROR_DRAIN_LIMIT = 64  # 介面佇列上限 20 筆，之後還會接著讀出全域佇列


class _StartRejected(RuntimeError):
    """確定本程式沒有啟動任何量測；呼叫端只做本機清理，不得送 ABORt。"""


class _IdentityMismatch(RuntimeError):
    """重連後序號與原機不同；不得對這台儀器送任何會改變狀態的指令。"""


def _read_instrument_errors(inst, limit=10):
    """#10 未經真機驗證：最多讀 limit 次 SYST:ERR?，遇 0 停止並回傳非零錯誤原文。"""
    errors = []
    for _ in range(limit):
        err = inst.query("SYST:ERR?").strip()
        try:
            error_code = int(err.split(',', 1)[0])
        except ValueError:
            raise RuntimeError(f"無法判讀 SYST:ERR?：{err}") from None
        if error_code == 0:
            break
        errors.append(err)
    return errors


def _drain_errors(inst, where):
    """讀空 SYST:ERR? 並寫入日誌保留證據（不用 *CLS）；讀不空則拋例外。"""
    errors = _read_instrument_errors(inst, limit=ERROR_DRAIN_LIMIT)
    if errors:
        log.warning("%s 殘留儀器錯誤：%s", where, "; ".join(errors))
    if len(errors) >= ERROR_DRAIN_LIMIT:
        raise RuntimeError(f"{where}：錯誤佇列讀取 {ERROR_DRAIN_LIMIT} 筆仍未清空")
    return errors


def _is_measuring(inst):
    return bool(int(float(inst.query("STAT:OPER:COND?"))) & OPER_MEASURING)


def _wait_not_measuring(inst, timeout_s):
    deadline = time.monotonic() + timeout_s
    while _is_measuring(inst):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    return True


def _ensure_idle(inst, where):
    """任何 INIT／CAL 之前呼叫。回傳先前殘留的錯誤；儀器忙碌則拋 _StartRejected。"""
    residual = _drain_errors(inst, where)
    if not _wait_not_measuring(inst, IDLE_GRACE_S):
        raise _StartRejected(
            "儀器正在量測，可能是先前遺留或其他程式啟動的測試；本程式不會自動中止它。"
            "確認可停止後，請長按儀器前面板 Stop 1 秒再重試。")
    return residual


def _idn_serial(idn):
    return idn.split(",")[2].strip()


class VisaLink:
    """GUI 與擷取執行緒共用同一個物件，重新同步只替換內部 session。"""
    is_sim = False
    suspect = False

    def __init__(self, rm, address):
        self.rm, self.address = rm, address
        self.idn = ""
        self.rebuilt = False
        self.suspect = False
        self._raw = None
        self._open()

    @staticmethod
    def _read_idn(raw):
        for _ in range(3):
            idn = raw.query("*IDN?").strip()
            fields = idn.split(",")
            if len(fields) == 4 and fields[1].strip().startswith("BT21") and _idn_serial(idn):
                return idn
        raise RuntimeError(f"無法辨識 BT21 儀器，最後一次 *IDN? 回應：{idn}")

    def _open(self):
        raw = self.rm.open_resource(self.address)
        try:
            raw.timeout = 10000
            idn = self._read_idn(raw)
            if self.idn and _idn_serial(idn) != _idn_serial(self.idn):
                raise _IdentityMismatch(f"序號不符：原機 {self.idn}，現在 {idn}")
        except Exception:
            try:
                raw.close()
            except Exception:
                log.exception("關閉未通過識別的 VISA session 失敗")
            raise
        self._raw, self.idn = raw, idn
        self.suspect = False

    def resync(self):
        """用 *IDN? 確認新 session 同步；Device Clear 會中止量測，禁止使用。"""
        self.close()
        self._open()
        self.rebuilt = True
        _drain_errors(self, "重新同步後")

    def write(self, cmd):
        if self._raw is None:
            raise OSError("儀器連線已關閉")
        return self._raw.write(cmd)

    def query(self, cmd):
        if self._raw is None:
            raise OSError("儀器連線已關閉")
        try:
            return self._raw.query(cmd)
        except Exception:
            self.suspect = True
            raise

    def close(self):
        raw, self._raw = self._raw, None
        if raw is not None:
            try:
                raw.close()
            except Exception:
                log.exception("關閉 VISA session 失敗")


def _validate_wire_res(res_data, channels, max_ohm):
    """#10 未經真機驗證：回傳有效導線電阻；錯誤保留通道與原始值供排查。"""
    # 未經真機驗證：下限依原廠 MATLAB 範例（R>5||R<0.001 判異常），屬 GUI 驗收門檻。
    if len(res_data) != len(channels):
        raise ValueError(
            f"導線電阻筆數不符：通道 {list(channels)} 預期 {len(channels)} 筆，"
            f"收到 {len(res_data)} 筆，原始值={res_data!r}")
    values = []
    for ch, raw in zip(channels, res_data):
        context = f"通道 {ch} 導線電阻原始值={raw!r}"
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{context}：無法解析為數字") from None
        if not math.isfinite(value):
            raise ValueError(f"{context}：必須為有限值且 0.001 <= R <= {max_ohm} Ω")
        if value > SENTINEL_THRESHOLD:
            raise ValueError(f"{context}：無效值 sentinel")
        if value < 0.001:
            raise ValueError(f"{context}：低於 0.001Ω；0 為開機/CLEar 預設值，無法確認校準有效")
        if value > max_ohm:
            raise ValueError(
                f"{context}：儀器 range 可能非 5Ω 或接線/接觸不良；"
                f"請檢查通道 {ch} 後重新 OCV 偵測→校準；本 GUI 不支援 >5Ω")
        values.append(value)
    return values

# INIT:TEST:MATChed 的保護參數，目前未做成 GUI 選項（手冊範圍註記於後，日後接 UI 從這裡改）
TEST_OVP_V = 4.3        # 過電壓保護，手冊 0.5~4.5 V
TEST_UVP_V = 2.5        # 低電壓保護，手冊 0.5~4.5 V
TEST_RES_OHM = 1.0      # 放電電阻，BT2152A 0.1~10Ω / BT2152B 0.05~10Ω
TEST_CURR_A = 0.0001    # 匹配電流，手冊 ±10 mA
TEST_OCP_A = 0.01       # 過電流保護，手冊 ±10 mA


# 手冊：ASCII 格式的 FETC:*:LOG? 單次最多回傳 8192 個值，而實際回傳量 = 點數 × 通道數。
# 32 通道時只要一次要超過 256 點就會被截斷（例：VISA 卡住數分鐘後欠的點全部累積）。
MAX_ASCII_VALUES = 8192

# 連續這麼多輪都失敗就停止擷取並通知 UI。否則儀器斷線時 GUI 會一直顯示「測試進行中」，
# 進度條照跑，實際上 CSV 早就停止增長。
MAX_ERROR_STREAK = 5


def _nan_if_sentinel(val):
    return float('nan') if val > SENTINEL_THRESHOLD else val


def _expected_total_points(test_minutes, interval):
    """依送給儀器的分鐘數估算點數；首點是否為 t=0 仍待真機確認。"""
    return math.ceil(test_minutes * 60 / interval)


class FetchThread(QThread):
    V_ABS_MAX = 6.0
    I_ABS_MAX_A = 0.015
    TEMP_RANGE = (-100, 200)
    RESYNC_GIVEUP_S = 600
    RESYNC_RETRY_S = 10

    class _ResyncFailed(RuntimeError):
        """重建連線失敗，與一般擷取失敗分開計時。"""

    update_signal = pyqtSignal()
    completed_signal = pyqtSignal()  # #11 未經真機驗證：預期點數已全數寫入。
    error_signal = pyqtSignal(str)
    fatal_signal = pyqtSignal(str)
    temp_signal = pyqtSignal(float)
    recovered_signal = pyqtSignal()

    def __init__(self, inst, active_channels, interval, fetch_v, fetch_i, fetch_temp,
                 csv_writer, csv_file, data_lock, time_data, v_data, i_data, temp_data,
                 expected_total_points=None):
        super().__init__()
        self.inst = inst
        self.active_channels = active_channels
        self.interval = interval
        self.fetch_v = fetch_v
        self.fetch_i = fetch_i
        self.fetch_temp = fetch_temp
        self.csv_writer = csv_writer
        self.csv_file = csv_file
        self.data_lock = data_lock
        self.is_running = True
        self._stop_event = threading.Event()
        self.current_offset = 0
        self.expected_total_points = expected_total_points
        self._error_streak = 0
        self._temp_error_streak = 0
        self._needs_resync = False
        self._resync_since = None
        self._range_retry = set()  # 此 offset 已因超範圍而要求重讀的 log
        self._recovery_pending = False
        self._fatal_error = False
        self._csv_error = False
        self._fatal_notified = False  # GUI 已對 fatal 彈過提示（停止時據此決定是否補報）

        self.time_data = time_data
        self.v_data = v_data
        self.i_data = i_data
        self.temp_data = temp_data

    def _poll_sleep_seconds(self):
        # 依手冊 Time Interval Parameter 的 Data update rate 表格換算，
        # 避免在慢速測試（interval 較大）時仍每 2 秒無意義地輪詢儀器
        if self.interval <= 4: update_rate = 4
        elif self.interval <= 8: update_rate = 8
        elif self.interval <= 16: update_rate = 16
        elif self.interval <= 32: update_rate = 32
        elif self.interval <= 64: update_rate = 64
        elif self.interval <= 128: update_rate = 128
        else: update_rate = 256
        return min(10, max(1, update_rate / 2))

    def _max_points_per_batch(self):
        return max(1, MAX_ASCII_VALUES // max(1, len(self.active_channels)))

    def _warn(self, message):
        self._recovery_pending = True
        self.error_signal.emit(message)

    def _query(self, cmd):
        try:
            return self.inst.query(cmd)
        except Exception:
            # 逾時的回應可能留在 session，下一個查詢前必須先隔離。
            self._needs_resync = True
            raise

    def _points(self, kind):
        try:
            return int(self._query(f"FETC:{kind}:LOG:POIN?"))
        except ValueError:
            self._needs_resync = True
            raise

    def _validate_values(self, cmd, values, low, high):
        """在原始單位檢查，避免把遲到的電壓回應當成電流。"""
        invalid = 0
        for idx, value in enumerate(values):
            if low <= value <= high:
                continue
            # +inf 也大於 sentinel 門檻，須當成異常值重讀。
            if math.isfinite(value) and value > SENTINEL_THRESHOLD:
                values[idx] = _nan_if_sentinel(value)
                continue
            if cmd not in self._range_retry:
                self._range_retry.add(cmd)
                self._needs_resync = True
                raise ValueError(f"{cmd} offset={self.current_offset} 數值超範圍：{value}，將重新同步後重讀")
            values[idx] = float('nan')
            invalid += 1
        if invalid:
            self._warn(f"{cmd} offset={self.current_offset} 重讀仍有 {invalid} 筆超範圍，已補 NaN")
        else:
            self._range_retry.discard(cmd)
        return values

    def _fetch_log(self, cmd, points_to_read, expected):
        """撈一批 log 並驗證長度。長度不符就整批丟棄（丟例外），不寫入任何 deque、
        不推進 offset，下一輪重取。一旦讓半批寫進去，time_data 與 v_data[ch] 會永久
        錯開，之後每次 update_plot() 都丟 X and Y arrays must be the same shape。"""
        active_str = ",".join(map(str, self.active_channels))
        raw = self._query(f"{cmd} {points_to_read}, {self.current_offset}, (@{active_str})").strip().split(',')
        try:
            if len(raw) != expected:
                raise ValueError(f"{cmd} 回傳 {len(raw)} 筆，預期 {expected} 筆（回應可能被截斷）")
            values = [float(x) for x in raw]
        except ValueError:
            self._needs_resync = True
            raise
        limit = self.V_ABS_MAX if cmd == "FETC:VOLT:LOG?" else self.I_ABS_MAX_A
        return self._validate_values(cmd, values, -limit, limit)

    def _fetch_new_temperatures(self, points_to_read):
        """溫度與電壓／電流共用 offset，缺少的點不回填。"""
        cmd = "FETC:TEMP:LOG?"
        try:
            available = self._points("TEMP")
            temp_to_read = min(points_to_read, available - self.current_offset)
            values = []
            if temp_to_read > 0:
                raw = self._query(f"{cmd} {temp_to_read}, {self.current_offset}").strip()
                values = [float(v) for v in raw.split(',')] if raw else []
                if len(values) > temp_to_read:
                    raise ValueError(f"回傳 {len(values)} 筆，超過要求的 {temp_to_read} 筆")
        except _IdentityMismatch:
            raise
        except Exception as e:
            self._needs_resync = True
            return [], f"溫度擷取錯誤（本批補 NaN）：{e}"

        # 數值異常與查詢失敗分開處理，第一次超範圍要連同電壓／電流整批重讀。
        self._validate_values(cmd, values, *self.TEMP_RANGE)
        if len(values) < points_to_read:
            return values, f"溫度 log 落後（本批缺 {points_to_read - len(values)} 點，已補 NaN、不回填）"
        return values, None

    def _fetch_once(self, allow_comm_fatal=False):
        """撈一批資料並寫出。回傳 True 表示這輪有進度（可能還有欠的點，可立刻再撈下一批）。"""
        if self._csv_error or (self._fatal_error and not allow_comm_fatal):
            return False
        # #11 未經真機驗證：自停後 POIN? 行為未知；達上限後不再查詢或補抓。
        if (self.expected_total_points is not None
                and self.current_offset >= self.expected_total_points):
            return False
        if self._needs_resync:
            if self._resync_since is None:
                self._resync_since = time.monotonic()
            try:
                self.inst.resync()
            except _IdentityMismatch:
                raise
            except Exception as e:
                raise self._ResyncFailed(str(e)) from e
            self._needs_resync = False
            self._resync_since = None

        counts = []
        if self.fetch_v:
            counts.append(self._points("VOLT"))
        if self.fetch_i:
            counts.append(self._points("CURR"))
        remaining = min(counts) - self.current_offset
        if remaining < 0:
            raise ValueError("儀器 log 點數倒退，可能已重啟或清除資料")
        if self.expected_total_points is not None:
            remaining = min(remaining, self.expected_total_points - self.current_offset)
        if remaining <= 0:
            return False

        points_to_read = min(remaining, self._max_points_per_batch())
        expected = points_to_read * len(self.active_channels)

        # 電壓／電流 query 在寫入之前完成；溫度失敗則獨立警告並補 NaN。
        v_vals = self._fetch_log("FETC:VOLT:LOG?", points_to_read, expected) if self.fetch_v else []
        i_vals = [v * 1e6 for v in self._fetch_log("FETC:CURR:LOG?", points_to_read, expected)] if self.fetch_i else []
        temp_vals, temp_error = self._fetch_new_temperatures(points_to_read) if self.fetch_temp else ([], None)

        rows = []
        for pt_idx in range(points_to_read):
            # 依照擷取頻率計算時間(秒)
            t_s = (self.current_offset + pt_idx + 1) * self.interval
            row_data = [f"{t_s:.1f}"]

            for ch_idx, ch in enumerate(self.active_channels):
                flat_idx = ch_idx * points_to_read + pt_idx
                if self.fetch_v:
                    v = v_vals[flat_idx]
                    row_data.append("" if math.isnan(v) else f"{v:.6f}")
                if self.fetch_i:
                    i_val = i_vals[flat_idx]
                    row_data.append("" if math.isnan(i_val) else f"{i_val:.3f}")

            if self.fetch_temp:
                t_val = temp_vals[pt_idx] if pt_idx < len(temp_vals) else None
                row_data.append("" if t_val is None or math.isnan(t_val) else f"{t_val:.2f}")

            rows.append(row_data)

        try:
            for row_data in rows:
                self.csv_writer.writerow(row_data)
            self.csv_file.flush()
        except (OSError, ValueError) as e:
            # CSV 可能已寫入部分資料，不能重試同一批，否則 deque 與 CSV 都會重複。
            self._csv_error = True
            self._fatal(f"CSV 寫入失敗，已停止擷取，不再重試：{e}")
            return False

        # 整批寫入並 flush 成功後，才讓圖表看見這批資料。
        with self.data_lock:
            for pt_idx in range(points_to_read):
                self.time_data.append((self.current_offset + pt_idx + 1) * self.interval)
                for ch_idx, ch in enumerate(self.active_channels):
                    flat_idx = ch_idx * points_to_read + pt_idx
                    if self.fetch_v:
                        self.v_data[ch].append(v_vals[flat_idx])
                    if self.fetch_i:
                        self.i_data[ch].append(i_vals[flat_idx])
                if self.fetch_temp:
                    # 溫度不足補 NaN，維持各 deque 長度一致。
                    t_val = temp_vals[pt_idx] if pt_idx < len(temp_vals) else None
                    self.temp_data.append(float('nan') if t_val is None else t_val)

        self.current_offset += points_to_read
        if temp_error:
            self._temp_error_streak += 1
            if self._temp_error_streak == 1 or self._temp_error_streak % 100 == 0:
                self._warn(f"{temp_error}（連續 {self._temp_error_streak} 次）")
        else:
            self._temp_error_streak = 0
            if self._recovery_pending and not self._range_retry:
                self._recovery_pending = False
                self.recovered_signal.emit()
        self._range_retry.clear()
        if self.fetch_temp and temp_vals:
            self.temp_signal.emit(temp_vals[-1])

        self.update_signal.emit()
        return True

    def _fatal(self, message):
        self._fatal_error = True
        self.stop()
        self.fatal_signal.emit(message)

    def run(self):
        sleep_time = self._poll_sleep_seconds()

        while self.is_running:
            try:
                # 有進度就不睡，直接撈下一批，讓分批上限不會拖慢追平積欠點數的速度
                progressed = self._fetch_once()
                if self._fatal_error:
                    return
                self._error_streak = 0
                # #11 未經真機驗證：offset 只在 CSV flush 與 deque 寫入成功後推進。
                if (self.is_running and self.expected_total_points is not None
                        and self.current_offset >= self.expected_total_points):
                    self.stop()
                    self.completed_signal.emit()
                    return
            except _IdentityMismatch as e:
                self._fatal(f"儀器識別不符，已停止擷取：{e}")
                return
            except self._ResyncFailed as e:
                elapsed = time.monotonic() - self._resync_since
                if elapsed >= self.RESYNC_GIVEUP_S:
                    self._fatal(f"重新同步連續失敗 {elapsed:.0f} 秒，已停止擷取：{e}")
                    return
                self._warn(f"重新同步失敗（已經過 {elapsed:.0f} 秒），將重試：{e}")
                self._stop_event.wait(min(self.RESYNC_RETRY_S, self.RESYNC_GIVEUP_S - elapsed))
                continue
            except Exception as e:
                progressed = False
                self._error_streak += 1
                self._warn(f"擷取資料錯誤({self._error_streak}/{MAX_ERROR_STREAK}): {e}")
                if self._error_streak >= MAX_ERROR_STREAK:
                    self._fatal(f"連續 {MAX_ERROR_STREAK} 次擷取失敗，已停止擷取：{e}")
                    return

            if not progressed:
                self._stop_event.wait(sleep_time)

    def stop(self):
        self.is_running = False
        self._stop_event.set()

# ==========================================
# 模擬儀器：不需要真實 BT2152A/B 與 VISA 連線，供介面驗證/展示使用
# ==========================================
MOCK_TIME_SPEEDUP = 20  # 模擬時間加速倍率，展示時不用真的等滿使用者設定的間隔秒數


class MockInstrument:
    """
    模擬 BT2152A/B 儀器，實作與 pyvisa resource 相同的 write()/query()/close() 介面，
    讓 OcvThread/InSituThread/FetchThread 完全不用修改就能把 self.inst 直接換成這個物件。
    只涵蓋這支程式實際會送出的固定 SCPI 指令格式，不是通用 SCPI 模擬器。
    """

    is_sim = True
    suspect = False
    address = "模擬"
    idn = "Keysight Technologies,BT2152B,MOCK000001,A.01.51-60-04-10"

    def __init__(self):
        self.rebuilt = False
        self.suspect = False
        self.match_delay_s = 0.0
        self._errors = deque()
        self.timeout = 10000
        self._rng = random.Random()

        self._ocv_ready_at = None
        self._ocv_values = {}   # ch -> 模擬 OCV 電壓(V)

        self._wire_ready_at = None
        self._wire_values = {}  # ch -> 模擬導線電阻(Ω)

        self._test_start = None      # 測試開始的真實時間戳 (time.time())
        self._test_interval = 30.0   # 使用者設定的擷取間隔(秒)
        self._test_channels = []     # INIT:TEST:MATC 指定的通道清單

    # ---------- 對外介面 (與 pyvisa resource 相同) ----------
    def write(self, cmd):
        cmd = cmd.strip()
        if cmd.startswith("INIT") and self._test_start is not None:
            self._errors.append('-213,"INIT ignored"')
        elif cmd.startswith("INIT:TEST:OCV"):
            self._start_ocv()
        elif cmd.startswith("CAL:WIRE:RES:INS"):
            self._start_wire_cal(cmd)
        elif cmd.startswith("INIT:TEST:MATC"):
            self._start_test(cmd)
        elif cmd.startswith("ABORt"):
            self._test_start = None
            self._ocv_ready_at = self._wire_ready_at = None
        # CONF:INS:CURR、CAL:WIRE:RES:SAVE 等指令對模擬行為沒有影響，忽略即可

    def query(self, cmd):
        cmd = cmd.strip()

        if cmd == "*IDN?":
            return self.idn
        if cmd == "SYST:LIC:CAT?":
            return "032"
        if cmd == "STAT:OPER:COND?":
            now = time.time()
            status = 1 << 13 if self._errors else 0
            if self._test_start is not None or (self._ocv_ready_at is not None and now < self._ocv_ready_at):
                status |= OPER_MEASURING
            if self._wire_ready_at is not None and now < self._wire_ready_at:
                status |= 1
            return str(status)

        if cmd == "SENS:OCV:AVAI?":
            ready = self._ocv_ready_at is not None and time.time() >= self._ocv_ready_at
            return "1" if ready else "0"

        if cmd.startswith("FETC:VOLT:OCV?"):
            return ",".join(f"{self._ocv_values.get(ch, 0.0):.4f}" for ch in self._parse_chanlist(cmd))

        if cmd == "SENS:WIRE:RES:AVAI?":
            ready = self._wire_ready_at is not None and time.time() >= self._wire_ready_at
            return "1" if ready else "0"

        if cmd.startswith("CAL:WIRE:RES:VAL?"):
            chans = self._parse_chanlist(cmd)
            return ",".join(f"{self._wire_values.get(ch, 0.1):.4f}" for ch in chans)

        if cmd in ("FETC:VOLT:LOG:POIN?", "FETC:CURR:LOG:POIN?", "FETC:TEMP:LOG:POIN?"):
            return str(self._available_points())

        if cmd.startswith("FETC:VOLT:LOG?"):
            return self._log_values(cmd, kind='v')

        if cmd.startswith("FETC:CURR:LOG?"):
            return self._log_values(cmd, kind='i')

        if cmd.startswith("FETC:TEMP:LOG?"):
            return self._log_values(cmd, kind='t')

        if cmd in ("SYST:ERR?", "SYST:ERRor?"):
            return self._errors.popleft() if self._errors else '+0,"No error"'

        raise ValueError(f"未知的模擬查詢：{cmd}")

    def resync(self):
        self.rebuilt = True
        self.suspect = False

    def close(self):
        pass

    # ---------- 內部邏輯 ----------
    def _start_ocv(self):
        self._ocv_ready_at = time.time() + 1.5
        self._ocv_values = {}
        for ch in range(1, 33):
            if self._rng.random() < 0.85:
                self._ocv_values[ch] = round(self._rng.uniform(3.5, 3.95), 4)
            else:
                self._ocv_values[ch] = round(self._rng.uniform(0.0, 1.0), 4)

    def _start_wire_cal(self, cmd):
        chans = self._parse_chanlist(cmd)
        self._wire_ready_at = time.time() + 1.5
        self._wire_values = {ch: round(self._rng.uniform(0.05, 0.25), 4) for ch in chans}

    def _start_test(self, cmd):
        try:
            name, args = cmd.split(maxsplit=1)
            if name != "INIT:TEST:MATC":
                raise ValueError
            params = args.split(",", 7)
            values = [float(x) for x in params[:7]]
            if len(params) != 8 or not params[7].strip().startswith("(@"):
                raise ValueError
            channels = self._parse_chanlist(params[7])
            if not all(map(math.isfinite, values)) or values[4] <= 0 or not channels:
                raise ValueError
        except ValueError:
            self._errors.append('-102,"Syntax error"')
            return
        self._test_interval = values[4]
        self._test_channels = channels
        self._test_start = time.time()

    def _parse_chanlist(self, cmd):
        m = re.search(r"\(@(\d+(?::\d+)?(?:,\s*\d+(?::\d+)?)*)\)$", cmd)
        if not m:
            return []
        channels = []
        for item in m.group(1).split(","):
            first, _, last = item.partition(":")
            channels.extend(range(int(first), int(last or first) + 1))
        return channels

    def _available_points(self):
        if self._test_start is None:
            return 0
        elapsed_real = time.time() - self._test_start - self.match_delay_s
        elapsed_sim = elapsed_real * MOCK_TIME_SPEEDUP
        pts = int(elapsed_sim // self._test_interval)
        return max(0, min(pts, 259200))  # 手冊：每通道最多 259200 筆

    def _log_values(self, cmd, kind):
        m = re.search(r"\?\s*(\d+)\s*,\s*(\d+)", cmd)
        if not m:
            return ""
        n = int(m.group(1))
        offset = int(m.group(2))

        if kind == 't':
            return ",".join(f"{self._simulate_temp(offset + i):.3f}" for i in range(n))

        chans = self._parse_chanlist(cmd) or self._test_channels
        out = []
        for ch in chans:
            for i in range(n):
                idx = offset + i
                if kind == 'v':
                    out.append(self._simulate_voltage(ch, idx))
                else:
                    out.append(self._simulate_current(ch, idx))
        return ",".join(f"{v:.6f}" for v in out)

    def _simulate_voltage(self, ch, idx):
        base = self._ocv_values.get(ch, 3.7)
        return base + self._rng.gauss(0, 0.0002)

    def _simulate_current(self, ch, idx):
        t = idx * self._test_interval
        decay = 5e-6 * math.exp(-t / 3600.0)          # 隨時間緩慢衰減的自放電電流
        baseline = 1e-6 * (1 + 0.1 * (ch % 5))         # 各通道略有差異的穩態基準
        noise = self._rng.gauss(0, 2e-7)
        return decay + baseline + noise

    def _simulate_temp(self, idx):
        t = idx * self._test_interval
        return 24.0 + 0.5 * math.sin(t / 1800.0) + self._rng.gauss(0, 0.05)


# ==========================================
# 背景執行緒 4：搜尋可用的儀器資源 (VISA)
# ==========================================
class _IoTask(QThread):
    """在背景執行緒跑一段會碰 VISA 的函式（連線／INIT／補抓＋ABORt），避免卡住 GUI。
    done 以 (結果, 例外) 回報；例外物件原樣帶回，由主執行緒決定怎麼提示。"""
    done = pyqtSignal(object, object)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            result = self.fn()
        except Exception as e:
            self.done.emit(None, e)
            return
        self.done.emit(result, None)


class ResourceSearchThread(QThread):
    finished_signal = pyqtSignal(bool, str, list)

    def __init__(self, rm):
        super().__init__()
        self.rm = rm

    def run(self):
        try:
            resources = list(self.rm.list_resources())
            if resources:
                msg = f"找到 {len(resources)} 個儀器資源。"
            else:
                msg = "未找到任何儀器資源，請確認連線狀態，或手動輸入位址。"
            self.finished_signal.emit(True, msg, resources)
        except Exception as e:
            self.finished_signal.emit(False, f"搜尋儀器時發生錯誤: {str(e)}", [])

# ==========================================
# 主視窗 GUI 介面
# ==========================================
class BT2152App(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Keysight BT2152A/B 測試控制程式")
        self.resize(1300, 850)
        self.setStyleSheet(DARK_QSS)

        try:
            self.rm = pyvisa.ResourceManager()
        except Exception:
            self.rm = None
        self.inst = None
        self._cal_valid = False  # #10 未經真機驗證：僅本次連線校準成功後可測試。
        self._inst_unconfirmed = False  # ABORt 失敗後，完成回呼也不得解鎖操作。
        self.active_channels = []

        # 通道預設顏色自動分色，避免 32 通道全部同色難以辨識
        # minValue/sat 拉高避免在深色背景下部分色相（深藍/深綠）對比不足
        self.channel_colors = {
            i: pg.intColor(i - 1, hues=32, minValue=180, sat=220)
            for i in range(1, 33)
        }


        self.max_points = 1000
        self.time_data = deque(maxlen=self.max_points)
        self.v_data = {i: deque(maxlen=self.max_points) for i in range(1, 33)}
        self.i_data = {i: deque(maxlen=self.max_points) for i in range(1, 33)}
        self.temp_data = deque(maxlen=self.max_points)

        self.data_lock = threading.Lock() # 保護 FetchThread 寫入與主執行緒繪圖讀取之間的資料一致性
        self.lines_v = {}  # 通道 -> 電壓 Line2D，供增量更新繪圖
        self.lines_i = {}  # 通道 -> 電流 Line2D，供增量更新繪圖
        self._plotted_channels = set()
        self._plot_times = []  # 上次 update_plot 實際繪出的時間軸；hover 用它 (#5)
        self.line_temp = None  # 外部溫度 Line2D，供增量更新繪圖

        self.hover_line_a = None  # 圖A 游標對照線 (setup_ui 中建立)
        self.hover_line_b = None  # 圖B 游標對照線 (setup_ui 中建立)
        self.pinned_markers = []  # 已釘選的標記線: [{'time','color','line_a','line_b'}, ...]，最多 2 筆
        self.marker_info_item = None  # 圖A 右上角標記資訊文字方塊 (setup_ui 中建立)
        self.current_interval = 30  # 目前測試的擷取間隔（供標記面板判斷資料是否已捲出緩衝區）

        # 通道是否顯示於圖表 (僅影響繪圖，不影響資料記錄/CSV)，預設全部顯示
        self.channel_display = {i: True for i in range(1, 33)}

        # 記錄總時間 / 進度條
        self.test_start_time = None
        self.test_duration = None
        self.progress_timer = QTimer()
        self.progress_timer.timeout.connect(self._update_test_progress)

        self.csv_file = None
        self.csv_writer = None
        self._stopping = True  # 停止後維持，直到下一次開始測試。
        self._closing = False
        self._worker = None
        self._test_active = False
        self._target_dirty = False
        self._fetch_dead = None
        self._data_gap = None
        self._init_time = None
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self._on_close_timeout)
        # 背景 VISA 作業（_IoTask）進行中旗標；進行中 inst 由該作業獨占，GUI 一律不得碰。
        self._io_busy = False
        self._io_task = None
        self._io_cb = None
        self._force_close = False
        self.fetched_v = self.fetched_i = self.fetched_temp = False

        self.setup_ui()

    def setup_ui(self):
        from PyQt5.QtWidgets import QAbstractItemView

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        
        # --- 頂部設定區 ---
        settings_group = QGroupBox("測試與儲存設定")
        grid = QGridLayout()
        
        grid.addWidget(QLabel("I/O 位址:"), 0, 0)
        self.io_addr_input = QComboBox()
        self.io_addr_input.setEditable(True)
        self.io_addr_input.addItem("TCPIP0::169.254.4.61::inst0::INSTR")
        grid.addWidget(self.io_addr_input, 0, 1)
        
        grid.addWidget(QLabel("間隔時間(>=5秒):"), 0, 2)
        self.interval_input = QLineEdit("30")
        self.interval_input.setToolTip("原廠手冊建議擷取間隔為 30 秒，兼顧雜訊平滑與資料量，可依需求調整。")
        grid.addWidget(self.interval_input, 0, 3)

        self.chk_v = QCheckBox("擷取 電壓(V)")
        self.chk_v.setChecked(True)
        grid.addWidget(self.chk_v, 0, 4)
        self.chk_i = QCheckBox("擷取 電流(uA)")
        self.chk_i.setChecked(True)
        grid.addWidget(self.chk_i, 0, 5)

        self.chk_temp = QCheckBox("擷取 外部溫度(°C)")
        self.chk_temp.setChecked(False)
        self.chk_temp.setToolTip("需在儀器後方 TEMP 端子接上 10kΩ 熱敏電阻才有效。")
        grid.addWidget(self.chk_temp, 0, 6)

        grid.addWidget(QLabel("OCV最低電壓(V):"), 1, 0)
        self.min_ocv_input = QLineEdit("2.8")
        grid.addWidget(self.min_ocv_input, 1, 1)
        
        grid.addWidget(QLabel("In Situ校準檔位:"), 1, 2)
        self.cal_level_combo = QComboBox()
        self.cal_level_combo.addItems(["HIGH", "MED", "LOW"])
        self.cal_level_combo.setCurrentText("MED")
        grid.addWidget(self.cal_level_combo, 1, 3)
        
        self.btn_file = QPushButton("選擇儲存 CSV 路徑")
        self.btn_file.clicked.connect(self.choose_file)
        grid.addWidget(self.btn_file, 1, 4)
        
        self.filepath_input = QLineEdit()
        self.filepath_input.setReadOnly(True)
        grid.addWidget(self.filepath_input, 1, 5, 1, 2)

        self.chk_sim_mode = QCheckBox("模擬模式 (無需儀器，展示/測試用)")
        self.chk_sim_mode.setChecked(False)
        self.chk_sim_mode.setToolTip("使用內建的假儀器產生模擬資料，不需連接真實 BT2152A/B，方便介面展示或驗證。")
        grid.addWidget(self.chk_sim_mode, 2, 0, 1, 2)

        self.btn_search = QPushButton("搜尋儀器")
        self.btn_search.clicked.connect(self.search_instruments)
        grid.addWidget(self.btn_search, 2, 2)

        grid.addWidget(QLabel("總紀錄時間(HH:MM:SS，留空=不限制):"), 2, 3)
        self.duration_input = QLineEdit("")
        self.duration_input.setPlaceholderText("HH:MM:SS")
        self.duration_input.setToolTip("設定測試自動停止的總時間，格式為 HH:MM:SS(例如 01:30:00 代表 1 小時 30 分)，時間到會自動停止測試；留空代表不限制。")
        grid.addWidget(self.duration_input, 2, 4)

        self.lbl_identity = QLabel()
        grid.addWidget(self.lbl_identity, 3, 0, 1, 7)
        settings_group.setLayout(grid)
        main_layout.addWidget(settings_group)
        
        # --- 獨立操作按鈕區 ---
        btn_layout = QHBoxLayout()
        action_btn_style = """
            QPushButton {{
                background-color: {bg}; color: white; font-weight: bold;
                padding: 10px; border: none; border-radius: 6px;
            }}
            QPushButton:hover {{ background-color: {hover}; }}
            QPushButton:pressed {{ background-color: {pressed}; }}
            QPushButton:disabled {{ background-color: #33343d; color: #6a6b75; }}
        """

        self.btn_detect = QPushButton("1. OCV 偵測")
        self.btn_detect.setStyleSheet(action_btn_style.format(bg="#3b6ea5", hover="#4a7fba", pressed="#325d8c"))
        self.btn_detect.clicked.connect(self.start_ocv)

        self.btn_cal = QPushButton("2. In Situ 校準 (依OCV結果)")
        self.btn_cal.setStyleSheet(action_btn_style.format(bg="#b8863d", hover="#c99a51", pressed="#9c7133"))
        self.btn_cal.clicked.connect(self.start_in_situ)

        self.btn_start = QPushButton("3. 開始測試")
        self.btn_start.setStyleSheet(action_btn_style.format(bg="#3f9d5c", hover="#4db06e", pressed="#35854e"))
        self.btn_start.clicked.connect(self.start_test)

        self.btn_stop = QPushButton("中斷測試")
        self.btn_stop.setStyleSheet(action_btn_style.format(bg="#b23b3b", hover="#c74a4a", pressed="#973131"))
        self.btn_stop.clicked.connect(lambda checked=False: self.stop_test(
            manual=not self._inst_unconfirmed, allow_rebuild=self._inst_unconfirmed))
        
        btn_layout.addWidget(self.btn_detect)
        btn_layout.addWidget(self.btn_cal)
        btn_layout.addWidget(self.btn_start)
        btn_layout.addWidget(self.btn_stop)

        self.lbl_conn_status = QLabel()
        btn_layout.addWidget(self.lbl_conn_status)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("測試進度: %p%")
        self.progress_bar.setFixedWidth(180)
        btn_layout.addWidget(self.progress_bar)

        btn_layout.addStretch()

        main_layout.addLayout(btn_layout)
        
        # --- 底部視圖區 (Table + Plot)，改用 QSplitter 讓表格可收合/可拖曳調整寬度 ---
        bottom_layout = QSplitter(Qt.Horizontal)
        bottom_layout.setChildrenCollapsible(False)  # 避免手動拖曳分隔線把面板拖到 0 寬度而連按鈕都消失
        self.bottom_splitter = bottom_layout

        table_container = QWidget()
        table_container_layout = QVBoxLayout(table_container)
        table_container_layout.setContentsMargins(0, 0, 0, 0)

        table_header_layout = QHBoxLayout()
        self.lbl_table_header = QLabel("通道列表")
        table_header_layout.addWidget(self.lbl_table_header)
        self.btn_toggle_table = QPushButton("◀ 收合")
        self.btn_toggle_table.setToolTip("設定完通道後可收合此列表，讓圖表區域有更多顯示空間。")
        self.btn_toggle_table.clicked.connect(self.toggle_table_panel)
        table_header_layout.addWidget(self.btn_toggle_table)
        table_header_layout.addStretch()
        table_container_layout.addLayout(table_header_layout)

        display_toggle_layout = QHBoxLayout()
        display_toggle_layout.addWidget(QLabel("圖表顯示:"))
        self.btn_display_select_all = QPushButton("全選")
        self.btn_display_select_all.setToolTip("勾選全部通道，皆顯示於圖表上 (不影響資料記錄)。")
        self.btn_display_select_all.clicked.connect(lambda: self._set_all_channel_display(True))
        display_toggle_layout.addWidget(self.btn_display_select_all)
        self.btn_display_select_none = QPushButton("全不選")
        self.btn_display_select_none.setToolTip("取消全部通道顯示，再自行勾選要觀察的通道。")
        self.btn_display_select_none.clicked.connect(lambda: self._set_all_channel_display(False))
        display_toggle_layout.addWidget(self.btn_display_select_none)
        display_toggle_layout.addStretch()
        table_container_layout.addLayout(display_toggle_layout)

        self.table = QTableWidget(32, 6)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setHorizontalHeaderLabels(["CH", "狀態", "OCV(V)", "電阻(Ω)", "顏色", "顯示"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(self.change_color)

        self.table.setColumnWidth(0, 40)
        self.table.setColumnWidth(1, 40)
        self.table.setColumnWidth(2, 60)
        self.table.setColumnWidth(3, 70)
        self.table.setColumnWidth(4, 70)
        self.table.setColumnWidth(5, 45)

        for row in range(32):
            self.table.setItem(row, 0, QTableWidgetItem(str(row + 1)))
            self.table.setItem(row, 1, QTableWidgetItem("X"))
            self.table.setItem(row, 2, QTableWidgetItem("NA"))
            self.table.setItem(row, 3, QTableWidgetItem("NA"))
            color_item = QTableWidgetItem("雙擊修改")
            color_item.setBackground(self.channel_colors[row+1])
            self.table.setItem(row, 4, color_item)

            disp_item = QTableWidgetItem()
            disp_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            disp_item.setCheckState(Qt.Checked)
            disp_item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 5, disp_item)

        # 初始化完成後才接線，避免上面初始化過程中觸發不必要的 update_plot
        self.table.itemChanged.connect(self._on_table_item_changed)

        table_container_layout.addWidget(self.table)
        bottom_layout.addWidget(table_container)
        self._table_container = table_container
        self._table_expanded_width = 320

        # 右側繪圖區塊
        plot_container = QWidget()
        plot_wrapper = QVBoxLayout(plot_container)
        plot_wrapper.setContentsMargins(0, 0, 0, 0)

        # 圖表顯示設定區
        plot_ctrl_layout = QHBoxLayout()
        plot_ctrl_layout.addWidget(QLabel("圖表顯示設定:"))
        self.plot_chk_v = QCheckBox("顯示電壓曲線 (左Y軸)")
        self.plot_chk_v.setChecked(True)
        self.plot_chk_v.stateChanged.connect(lambda: self.update_plot(force_redraw=True))
        plot_ctrl_layout.addWidget(self.plot_chk_v)

        self.plot_chk_i = QCheckBox("顯示電流曲線 (右Y軸)")
        self.plot_chk_i.setChecked(True)
        self.plot_chk_i.stateChanged.connect(lambda: self.update_plot(force_redraw=True))
        plot_ctrl_layout.addWidget(self.plot_chk_i)

        self.plot_chk_temp = QCheckBox("顯示溫度曲線")
        self.plot_chk_temp.setChecked(True)
        self.plot_chk_temp.stateChanged.connect(lambda: self.update_plot(force_redraw=True))
        plot_ctrl_layout.addWidget(self.plot_chk_temp)

        self.btn_reset_zoom = QPushButton("重置縮放 (自動對齊)")
        self.btn_reset_zoom.clicked.connect(self.reset_zoom)
        plot_ctrl_layout.addWidget(self.btn_reset_zoom)

        self.btn_clear_markers = QPushButton("清除標記線")
        self.btn_clear_markers.clicked.connect(self._clear_all_markers)
        plot_ctrl_layout.addWidget(self.btn_clear_markers)

        self.lbl_temp_value = QLabel("外部溫度: N/A")
        plot_ctrl_layout.addWidget(self.lbl_temp_value)

        self.lbl_hover_info = QLabel("游標: -")
        plot_ctrl_layout.addWidget(self.lbl_hover_info)

        plot_ctrl_layout.addStretch()
        plot_wrapper.addLayout(plot_ctrl_layout)

        # 曲線樣式設定區 (電壓/電流各自可選實線/虛線與粗度)
        line_style_layout = QHBoxLayout()
        line_style_layout.addWidget(QLabel("電壓線樣式:"))
        self.combo_v_style = QComboBox()
        self.combo_v_style.addItems(["實線", "虛線"])
        self.combo_v_style.currentIndexChanged.connect(lambda: self.update_plot(force_redraw=True))
        line_style_layout.addWidget(self.combo_v_style)

        line_style_layout.addWidget(QLabel("粗度:"))
        self.spin_v_width = QSpinBox()
        self.spin_v_width.setRange(1, 6)
        self.spin_v_width.setValue(2)
        self.spin_v_width.valueChanged.connect(lambda: self.update_plot(force_redraw=True))
        line_style_layout.addWidget(self.spin_v_width)

        line_style_layout.addWidget(QLabel("電流線樣式:"))
        self.combo_i_style = QComboBox()
        self.combo_i_style.addItems(["虛線", "實線"])
        self.combo_i_style.currentIndexChanged.connect(lambda: self.update_plot(force_redraw=True))
        line_style_layout.addWidget(self.combo_i_style)

        line_style_layout.addWidget(QLabel("粗度:"))
        self.spin_i_width = QSpinBox()
        self.spin_i_width.setRange(1, 6)
        self.spin_i_width.setValue(1)
        self.spin_i_width.valueChanged.connect(lambda: self.update_plot(force_redraw=True))
        line_style_layout.addWidget(self.spin_i_width)

        line_style_layout.addStretch()
        plot_wrapper.addLayout(line_style_layout)

        # --- 圖表 A：電壓/電流 (雙 Y 軸，電流用疊加的第二個 ViewBox 實現) ---
        pg.setConfigOptions(antialias=True, background='#1e1f26', foreground='#c9c9cf')

        self.plot_a = pg.PlotWidget()
        self.plot_item_a = self.plot_a.getPlotItem()
        self.plot_item_a.setLabel('bottom', 'Time (s)')
        self.plot_item_a.setLabel('left', 'Voltage (V)')
        self.plot_item_a.showGrid(x=True, y=True, alpha=0.15)
        self.legend_a = self.plot_item_a.addLegend(offset=(10, 10))

        self.plot_item_a.showAxis('right')
        self.plot_item_a.getAxis('right').setLabel('Current (uA)')
        self.vb_current = pg.ViewBox()
        self.plot_item_a.scene().addItem(self.vb_current)
        self.plot_item_a.getAxis('right').linkToView(self.vb_current)
        self.vb_current.setXLink(self.plot_item_a)
        self.vb_current.setMouseEnabled(x=False, y=False)  # 只有主視圖(電壓)接收拖曳/框選，電流軸的 Y 持續自動 fit
        self.vb_current.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)

        def _sync_current_viewbox():
            self.vb_current.setGeometry(self.plot_item_a.vb.sceneBoundingRect())
            self.vb_current.linkedViewChanged(self.plot_item_a.vb, self.vb_current.XAxis)
        self.plot_item_a.vb.sigResized.connect(_sync_current_viewbox)
        _sync_current_viewbox()

        self.plot_item_a.vb.sigRangeChanged.connect(lambda *a: self._reposition_marker_info())

        plot_wrapper.addWidget(self.plot_a, 3)  # 電壓/電流圖佔較大比例

        # --- 圖表 B：外部溫度 (單一 Y 軸) ---
        self.plot_b = pg.PlotWidget()
        self.plot_item_b = self.plot_b.getPlotItem()
        self.plot_item_b.setLabel('bottom', 'Time (s)')
        self.plot_item_b.setLabel('left', 'Temperature (°C)')
        self.plot_item_b.showGrid(x=True, y=True, alpha=0.15)
        self.legend_b = self.plot_item_b.addLegend(offset=(10, 10))

        # X 軸同步：兩圖平移/縮放連動。改用 sigRangeChangedManually 手動雙向同步而非
        # setXLink()：(1) 圖A 顯示了右側電流軸、圖B 沒有，兩圖繪圖區寬度不同，
        # setXLink() 內部依幾何比例換算連動範圍時會跑掉 (經測試證實)；(2) sigXRangeChanged
        # 在 autorange 自動重算時也會觸發，若拿來同步會把「autorange 算出來的變化」
        # 誤判成使用者手動縮放，進而把另一張圖的 autorange 關掉。
        # sigRangeChangedManually 只在真正的滑鼠拖曳/滾輪縮放時才會觸發，不會被
        # setRange() 或 autorange 重算觸發，因此不需要額外的防遞迴 guard。
        def _sync_a_to_b(mask):
            r = self.plot_item_a.vb.viewRange()[0]
            self.plot_item_b.vb.setXRange(*r, padding=0)

        def _sync_b_to_a(mask):
            r = self.plot_item_b.vb.viewRange()[0]
            self.plot_item_a.vb.setXRange(*r, padding=0)

        self.plot_item_a.vb.sigRangeChangedManually.connect(_sync_a_to_b)
        self.plot_item_b.vb.sigRangeChangedManually.connect(_sync_b_to_a)

        plot_wrapper.addWidget(self.plot_b, 1)  # 溫度圖佔較小比例

        # 框選縮放：左鍵拖曳畫框即可縮放 (pyqtgraph 原生支援，跟滾輪縮放並存，不用額外接線)
        self.plot_item_a.vb.setMouseMode(pg.ViewBox.RectMode)
        self.plot_item_b.vb.setMouseMode(pg.ViewBox.RectMode)

        # 游標對照線 (初始隱藏)，懸停時兩圖同步顯示同一時間點；標記資訊文字方塊
        self._create_overlay_items()

        # 懸停游標對照線
        self._hover_proxy_a = pg.SignalProxy(self.plot_item_a.scene().sigMouseMoved, rateLimit=30,
                                              slot=lambda evt: self._on_hover(evt[0], self.plot_item_a))
        self._hover_proxy_b = pg.SignalProxy(self.plot_item_b.scene().sigMouseMoved, rateLimit=30,
                                              slot=lambda evt: self._on_hover(evt[0], self.plot_item_b))
        self.plot_a.leaveEvent = lambda ev: self._on_leave()
        self.plot_b.leaveEvent = lambda ev: self._on_leave()

        # 點擊釘選/移除標記線 (sigMouseClicked 原生區分點擊與拖曳，不需要自己算像素位移)
        self.plot_item_a.scene().sigMouseClicked.connect(lambda evt: self._on_plot_clicked(evt, self.plot_item_a))
        self.plot_item_b.scene().sigMouseClicked.connect(lambda evt: self._on_plot_clicked(evt, self.plot_item_b))

        bottom_layout.addWidget(plot_container)
        bottom_layout.setSizes([self._table_expanded_width, 980])
        main_layout.addWidget(bottom_layout)

        self._refresh_controls()
        self._refresh_status()
        self.chk_sim_mode.toggled.connect(self._on_target_changed)
        self.io_addr_input.currentTextChanged.connect(self._on_target_changed)

    def _on_target_changed(self, *_):
        if self.inst is None:
            return
        self._cal_valid = False
        self._target_dirty = True
        self._refresh_controls()
        self._refresh_status()

    def _cal_ok(self):
        return self._cal_valid and self.inst is not None and not self.inst.rebuilt

    def _refresh_controls(self):
        idle = not (self._closing or self._io_busy or self._worker is not None
                    or self._test_active or self._inst_unconfirmed)
        ready = idle and not self._target_dirty and bool(self.active_channels)
        self.btn_detect.setEnabled(idle)
        self.btn_cal.setEnabled(ready)
        self.btn_start.setEnabled(ready and self._cal_ok())
        self.btn_stop.setEnabled((self._test_active or self._inst_unconfirmed)
                                 and not self._io_busy and not self._closing)
        self.btn_search.setEnabled(idle and self.rm is not None)
        self.chk_sim_mode.setEnabled(idle)
        self.io_addr_input.setEnabled(idle)

    def _refresh_status(self):
        inst = self.inst
        if inst is None:
            self.lbl_identity.setText("未連線")
        else:
            mode = "模擬" if inst.is_sim else "真機"
            model = inst.idn.split(",")[1].strip()
            self.lbl_identity.setText(f"{mode}｜{inst.address}｜{model} SN {_idn_serial(inst.idn)}")

        yellow, red, green = "#d1a04a", "#d16a6a", "#4db06e"
        if self._closing:
            color, text = yellow, "關閉中，等待背景作業結束…"
        elif self._inst_unconfirmed:
            color, text = red, "儀器狀態未確認"
        elif self._fetch_dead:
            color, text = red, self._fetch_dead
        elif self._data_gap:
            color, text = yellow, self._data_gap
        elif self._io_busy:
            color, text = yellow, "儀器作業中…"
        elif self._target_dirty:
            color, text = yellow, "設定已變更，請重新 OCV 偵測"
        elif inst is None:
            color, text = "#9a9ba5", "未連線"
        elif self._test_active and self.test_start_time is None:
            color, text = yellow, "電芯匹配中（尚無資料點）"
        elif self._test_active:
            color, text = green, "測試記錄中"
        else:
            color, text = green, "已連線"
        self.lbl_conn_status.setText(f"● {text}")
        self.lbl_conn_status.setStyleSheet(f"color: {color}; font-weight: bold; padding-left: 10px;")

    def _create_overlay_items(self):
        """建立游標對照線 (hover_line_a/b) 與標記資訊文字方塊 (marker_info_item)，
        並加入圖A/圖B。setup_ui() 初始建立與 update_plot() 的 clear()-重建路徑共用。"""
        self.hover_line_a = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#8a8b95', width=1))
        self.hover_line_b = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen('#8a8b95', width=1))
        self.hover_line_a.setVisible(False)
        self.hover_line_b.setVisible(False)
        self.plot_item_a.addItem(self.hover_line_a, ignoreBounds=True)
        self.plot_item_b.addItem(self.hover_line_b, ignoreBounds=True)

        # 標記資訊文字方塊：釘選標記後，於圖表右上角顯示通道名/電壓/電流
        self.marker_info_item = pg.TextItem(anchor=(1, 0), color='#e8e8ea',
                                             fill=pg.mkBrush(42, 43, 51, 230),
                                             border=pg.mkPen('#4a4b56'))
        self.plot_item_a.addItem(self.marker_info_item, ignoreBounds=True)

    def reset_zoom(self):
        """
        重置縮放狀態為自動對齊。
        框選縮放 (RectMode 拖曳) 與滾輪縮放都是 pyqtgraph ViewBox 的原生行為，
        使用者一互動就會自動關閉該 ViewBox 的 autorange；這裡重新打開即可恢復自動對齊，
        不需要像 matplotlib 版那樣手動計算/還原 xlim、ylim。
        """
        self.plot_item_a.enableAutoRange()
        self.plot_item_b.enableAutoRange()
        self.vb_current.enableAutoRange()

    def choose_file(self):
        filename, _ = QFileDialog.getSaveFileName(self, "選擇儲存 CSV 路徑", "", "CSV Files (*.csv)")
        if filename:
            self.filepath_input.setText(filename)

    def _run_io(self, fn, on_done):
        """fn 在背景執行緒跑；on_done(result, exc) 回到主執行緒呼叫。fn 內不可碰 Qt widget。"""
        self._io_busy = True
        self._refresh_controls()
        self._refresh_status()
        self._io_cb = on_done
        self._io_task = _IoTask(fn)
        self._io_task.done.connect(self._on_io_done)  # 綁定方法 → 自動排進主執行緒
        self._io_task.start()

    def _on_io_done(self, result, exc):
        self._io_task.wait()  # done 是 run() 最後一行，等待只是回收執行緒
        self._io_busy = False
        cb, self._io_cb = self._io_cb, None
        cb(result, exc)
        self._refresh_controls()
        self._refresh_status()
        self._continue_close()

    CLOSE_TIMEOUT_MS = 30000  # 關窗等待背景作業的上限；逾時只處理無法取消的 _worker

    def _on_worker_done(self):
        worker, self._worker = self._worker, None
        if worker is not None and not worker.wait(2000):
            log.warning("背景執行緒結束後 2 秒仍未回收：%s", type(worker).__name__)
        if isinstance(worker, _PollingThread) and worker._cancelled and worker.issued:
            self._test_active = True
        self._refresh_controls()
        self._refresh_status()
        self._continue_close()

    def _continue_close(self):
        """關窗狀態機：由 closeEvent、_on_io_done、_on_worker_done 呼叫，每次都重新判斷目前狀態。"""
        if not self._closing or self._force_close:
            return
        if self._io_busy or self._worker is not None:
            return  # 作業完成時會再進來
        if self._inst_unconfirmed:
            self._ask_close_unconfirmed()
        elif self._test_active:
            self.stop_test(on_done=self._on_close_stopped)
        else:
            self._finish_close()

    def _ask_close_unconfirmed(self):
        """儀器狀態未確認時的三選一；對話框期間事件迴圈仍在跑，結束後重新檢查狀態。"""
        choice = self._ask_close_choice()
        if not self._closing or self._force_close:
            return
        if choice == "cancel":
            self._closing = False
            self._close_timer.stop()
            self._refresh_controls()
            self._refresh_status()
            return
        if self._io_busy or self._worker is not None:
            return  # 對話框期間已有作業啟動，完成時 _continue_close 會再判斷
        if choice == "retry":
            # 非手動：不補抓資料；allow_rebuild 讓 _abort_inst 重建 session 並核對序號。
            self.stop_test(manual=False, allow_rebuild=True, on_done=self._on_close_stopped)
        else:
            self._abandon_fetch_and_csv()
            self._finish_close()

    def _ask_close_choice(self):
        """回傳 "retry"、"force" 或 "cancel"。"""
        box = QMessageBox(QMessageBox.Warning, "儀器狀態未確認",
                          "無法確認儀器已停止，儀器可能仍在量測。\n"
                          "可重試中斷，或強制關閉（儀器不會被停止）。", parent=self)
        retry = box.addButton("重試中斷", QMessageBox.AcceptRole)
        force = box.addButton("強制關閉", QMessageBox.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec_()
        clicked = box.clickedButton()
        return "retry" if clicked is retry else "force" if clicked is force else "cancel"

    def _abandon_fetch_and_csv(self):
        """強制關閉：不再等儀器，只確保擷取執行緒與 CSV 已收掉。"""
        ft = getattr(self, 'fetch_thread', None)
        if ft is not None and ft.isRunning():
            ft.stop()
            if not ft.wait(3000):
                log.error("強制關閉：擷取執行緒未在 3 秒內結束，強制終止")
                ft.terminate()
                ft.wait(1000)
        self._close_csv_file(warn=False)

    def _finish_close(self):
        self._close_timer.stop()
        inst = self.inst
        if inst is not None:
            try:
                inst.close()
            except Exception:
                log.exception("關閉儀器連線失敗")
        self._force_close = True
        self.close()

    def _on_close_timeout(self):
        # 只處理仍未結束的 _worker（主要是無法取消的 VISA 搜尋）；_io_busy 各有自己的時限。
        if not self._closing or self._io_busy or self._worker is None:
            return
        self._closing = False
        self._refresh_controls()
        self._refresh_status()
        QMessageBox.information(self, "仍在等待背景作業", "背景作業尚未結束，已取消關閉；請稍後再試。")

    def _connect_blocking(self, want_sim, address):
        """背景執行緒：每輪 OCV 都關閉舊連線並建立新的 session。"""
        self._cal_valid = False
        old, self.inst = self.inst, None
        if old is not None:
            try:
                old.close()
            except Exception:
                log.exception("關閉舊連線失敗")
        if not want_sim and self.rm is None:
            raise RuntimeError("VISA 資源管理員無法初始化，請確認 VISA 後端；仍可使用模擬模式。")
        self.inst = MockInstrument() if want_sim else VisaLink(self.rm, address)
        return True

    def _on_connected(self, created, exc, min_v):
        self.active_channels = []
        if exc is not None:
            for row in range(32):
                self.table.setItem(row, 1, QTableWidgetItem("X"))
            log.error("連線失敗：%s", exc)
            if not self._closing:
                QMessageBox.critical(self, "連線錯誤", str(exc))
            return
        self._target_dirty = False
        if self._closing:
            return  # 關窗中不啟動 OCV；_on_io_done 之後會呼叫 _continue_close
        self._launch_ocv(min_v)

    def search_instruments(self):
        if (self._closing or self._io_busy or self._worker is not None
                or self._test_active or self._inst_unconfirmed or self.rm is None):
            return
        self.btn_search.setText("搜尋中...")
        t = ResourceSearchThread(self.rm)
        self._worker = t
        t.finished_signal.connect(self.on_search_finished)
        t.finished.connect(self._on_worker_done)
        self._refresh_controls()
        self._refresh_status()
        t.start()

    def on_search_finished(self, success, msg, resources):
        self.btn_search.setText("搜尋儀器")

        if success:
            current_text = self.io_addr_input.currentText()
            # 更新選單期間不可觸發 _on_target_changed；文字真的變了才算改位址。
            self.io_addr_input.blockSignals(True)
            try:
                self.io_addr_input.clear()
                if resources:
                    self.io_addr_input.addItems(resources)
                if current_text:
                    idx = self.io_addr_input.findText(current_text)
                    if idx >= 0:
                        self.io_addr_input.setCurrentIndex(idx)
                    else:
                        self.io_addr_input.insertItem(0, current_text)
                        self.io_addr_input.setCurrentIndex(0)
            finally:
                self.io_addr_input.blockSignals(False)
            if self.io_addr_input.currentText() != current_text:
                self._on_target_changed()
            if not self._closing:
                QMessageBox.information(self, "搜尋完成", msg)
        elif not self._closing:
            QMessageBox.warning(self, "搜尋失敗", msg)

    def change_color(self, row, col):
        if col == 4:
            ch = row + 1
            color = QColorDialog.getColor(self.channel_colors[ch], self, "選擇通道顏色")
            if color.isValid():
                self.channel_colors[ch] = color
                self.table.item(row, 4).setBackground(color)
                self.update_plot(force_redraw=True)

    def toggle_table_panel(self):
        """收合/展開左側通道列表，讓圖表區在設定完通道後可以有更多顯示空間。

        收合時保留一條窄 header（只放收合/展開按鈕），不能把 splitter 寬度設為 0，
        否則連按鈕本身都會被壓縮消失，導致無法點擊復原。
        """
        splitter = self.bottom_splitter
        collapsed_width = 90

        if self.table.isVisible():
            current_sizes = splitter.sizes()
            if current_sizes and current_sizes[0] > collapsed_width:
                self._table_expanded_width = current_sizes[0]
            self.table.setVisible(False)
            self.lbl_table_header.setVisible(False)
            self.btn_display_select_all.setVisible(False)
            self.btn_display_select_none.setVisible(False)
            total = sum(current_sizes) if current_sizes else 980
            splitter.setSizes([collapsed_width, max(1, total - collapsed_width)])
            self.btn_toggle_table.setText("▶")
        else:
            self.table.setVisible(True)
            self.lbl_table_header.setVisible(True)
            self.btn_display_select_all.setVisible(True)
            self.btn_display_select_none.setVisible(True)
            total = sum(splitter.sizes()) or (self._table_expanded_width + 980)
            splitter.setSizes([self._table_expanded_width, max(1, total - self._table_expanded_width)])
            self.btn_toggle_table.setText("◀ 收合")

    # --- 通道圖表顯示 (col 5)：只影響繪圖，不影響資料記錄/CSV ---
    def _on_table_item_changed(self, item):
        if item.column() != 5:
            return
        ch = item.row() + 1
        self.channel_display[ch] = (item.checkState() == Qt.Checked)
        self.update_plot(force_redraw=True)

    def _set_all_channel_display(self, checked):
        state = Qt.Checked if checked else Qt.Unchecked
        self.table.blockSignals(True)
        for row in range(32):
            item = self.table.item(row, 5)
            if item is not None:
                item.setCheckState(state)
            self.channel_display[row + 1] = checked
        self.table.blockSignals(False)
        self.update_plot(force_redraw=True)

    # --- 曲線樣式 (實線/虛線 + 粗度) ---
    def _pen_from(self, combo, spin, color):
        style = Qt.SolidLine if combo.currentText() == "實線" else Qt.DashLine
        return pg.mkPen(color, width=spin.value(), style=style)

    # --- 記錄總時間 / 進度條 ---
    def _update_test_progress(self):
        if self._stopping or self._closing or self._init_time is None:
            return
        now = time.monotonic()
        if self.test_start_time is None:
            elapsed = int(now - self._init_time)
            self.progress_bar.setFormat(f"匹配中 {elapsed // 60:02d}:{elapsed % 60:02d}")
            if elapsed >= self.FIRST_DATA_WARN_S and self._match_warning is None:
                self._match_warning = f"匹配已達 {elapsed} 秒，仍無資料點，請檢查儀器。"
                self._data_gap = self._match_warning
                log.warning(self._match_warning)
                self._refresh_status()
            return
        if not self.test_duration:
            return
        elapsed = now - self.test_start_time
        self.progress_bar.setValue(min(100, int(elapsed / self.test_duration * 100)))
        if elapsed < self.test_duration or not self.progress_timer.isActive():
            return
        # fatal 訊號可能尚在佇列中，或使用者仍在回答第一次詢問。
        if self._asking_abort or (self.fetch_thread._fatal_error and not self._fetch_dead):
            return
        self.progress_timer.stop()
        if self._fetch_dead:
            self._ask_fetch_abort("已達設定的總紀錄時間", self._fetch_dead)
        else:
            self._finish_test("已達設定的總紀錄時間")

    def on_temp_update(self, value):
        """更新外部熱敏電阻溫度即時顯示 (value 為 NaN 代表感測器未接)"""
        if value != value:  # NaN 判斷
            self.lbl_temp_value.setText("外部溫度: N/A")
        else:
            self.lbl_temp_value.setText(f"外部溫度: {value:.2f} °C")

    def _nearest_index(self, times, t, max_gap=None):
        """在 times 中找出最接近 t 的索引；若 max_gap 有指定且差距超過門檻，回傳 None（代表資料已不在目前緩衝區內）。"""
        if not times:
            return None
        idx = min(range(len(times)), key=lambda i: abs(times[i] - t))
        if max_gap is not None and abs(times[idx] - t) > max_gap:
            return None
        return idx

    # --- 游標對照線 (懸停即時跟隨) ---
    def _on_hover(self, scene_pos, plot_item):
        vb = plot_item.vb
        if not vb.sceneBoundingRect().contains(scene_pos):
            self._on_leave()
            return

        times = self._plot_times  # 與曲線 xData 同一份快照 (#5)
        if not times:
            return

        data_pos = vb.mapSceneToView(scene_pos)
        idx = self._nearest_index(times, data_pos.x())
        t = times[idx]

        self.hover_line_a.setPos(t)
        self.hover_line_a.setVisible(True)
        self.hover_line_b.setPos(t)
        self.hover_line_b.setVisible(True)

        nearest = self._find_nearest_line(scene_pos, plot_item, idx)
        if nearest is None:
            self.lbl_hover_info.setText(f"游標: t={t:.1f}s")
        else:
            label, y_val = nearest
            if y_val != y_val:  # NaN
                self.lbl_hover_info.setText(f"游標: t={t:.1f}s ｜ {label}: N/A")
            else:
                self.lbl_hover_info.setText(f"游標: t={t:.1f}s ｜ {label}: {y_val:.3f}")

    def _on_leave(self, event=None):
        if self.hover_line_a is not None:
            self.hover_line_a.setVisible(False)
        if self.hover_line_b is not None:
            self.hover_line_b.setVisible(False)
        self.lbl_hover_info.setText("游標: -")

    def _find_nearest_line(self, scene_pos, plot_item, idx):
        """找出游標在螢幕像素距離上最接近的資料線 (排除游標線/標記線本身)，回傳 (label, y_value)。"""
        candidates = []  # (viewbox, line, label)
        if plot_item is self.plot_item_a:
            for ch, line in self.lines_v.items():
                candidates.append((self.plot_item_a.vb, line, f"CH{ch} (V)"))
            for ch, line in self.lines_i.items():
                candidates.append((self.vb_current, line, f"CH{ch} (uA)"))
        elif self.line_temp is not None:
            candidates.append((self.plot_item_b.vb, self.line_temp, "External Temp (°C)"))

        best = None
        for vb, line, label in candidates:
            xdata = line.xData
            ydata = line.yData
            if xdata is None or idx >= len(xdata) or idx >= len(ydata):
                continue
            y_val = ydata[idx]
            if y_val != y_val:  # NaN
                continue
            scene_pt = vb.mapViewToScene(QPointF(float(xdata[idx]), float(y_val)))
            dist = (scene_pt.x() - scene_pos.x()) ** 2 + (scene_pt.y() - scene_pos.y()) ** 2
            if best is None or dist < best[0]:
                best = (dist, label, y_val)

        if best is None:
            return None
        return best[1], best[2]

    # --- 點擊釘選/移除標記線 ---
    # sigMouseClicked 由 pyqtgraph 原生區分點擊與拖曳，不用像 matplotlib 版那樣自己算像素位移
    def _on_plot_clicked(self, click_event, plot_item):
        if click_event.button() != Qt.LeftButton:
            return
        scene_pos = click_event.scenePos()
        vb = plot_item.vb
        if not vb.sceneBoundingRect().contains(scene_pos):
            return
        data_pos = vb.mapSceneToView(scene_pos)
        self._toggle_pin_marker(data_pos.x())

    def _toggle_pin_marker(self, x):
        with self.data_lock:
            times = list(self.time_data)
        idx = self._nearest_index(times, x)
        if idx is None:
            return
        t = times[idx]

        for m in self.pinned_markers:
            if m['time'] == t:
                self._remove_marker(m)
                self._render_marker_panel()
                return

        if len(self.pinned_markers) >= 2:
            QMessageBox.information(self, "標記已達上限", "最多同時釘選 2 條標記線，請先清除部分標記。")
            return

        used_colors = {m['color'] for m in self.pinned_markers}
        color = next((c for c in MARKER_COLORS if c not in used_colors),
                     MARKER_COLORS[len(self.pinned_markers) % len(MARKER_COLORS)])
        pen = pg.mkPen(color, width=1.2, style=Qt.DashLine)
        marker = {
            'time': t,
            'color': color,
            'line_a': pg.InfiniteLine(angle=90, movable=False, pen=pen, pos=t),
            'line_b': pg.InfiniteLine(angle=90, movable=False, pen=pen, pos=t),
        }
        self.plot_item_a.addItem(marker['line_a'], ignoreBounds=True)
        self.plot_item_b.addItem(marker['line_b'], ignoreBounds=True)
        self.pinned_markers.append(marker)
        self._render_marker_panel()

    def _remove_marker(self, marker):
        for plot_item, key in ((self.plot_item_a, 'line_a'), (self.plot_item_b, 'line_b')):
            line = marker.get(key)
            if line is not None:
                try:
                    plot_item.removeItem(line)
                except Exception:
                    pass
        if marker in self.pinned_markers:
            self.pinned_markers.remove(marker)

    def _clear_all_markers(self):
        for m in list(self.pinned_markers):
            self._remove_marker(m)
        self._render_marker_panel()

    def _reposition_marker_info(self):
        """讓標記資訊文字方塊固定顯示在圖A目前可視範圍的右上角 (隨縮放/平移跟著移動)。"""
        if self.marker_info_item is None:
            return
        (x0, x1), (y0, y1) = self.plot_item_a.vb.viewRange()
        self.marker_info_item.setPos(x1, y1)

    def _render_marker_panel(self):
        """依目前釘選的標記線 (最多2條)，於圖A右上角顯示該時間點「目前有顯示於圖表」通道的通道名/電壓/電流。"""
        if self.marker_info_item is None:
            return

        if not self.pinned_markers:
            self.marker_info_item.setHtml("")
            return

        with self.data_lock:
            times = list(self.time_data)
            v_snapshot = {ch: list(self.v_data[ch]) for ch in self.active_channels}
            i_snapshot = {ch: list(self.i_data[ch]) for ch in self.active_channels}

        target_channels = [ch for ch in self.active_channels if self.channel_display.get(ch, True)]
        max_gap = self.current_interval * 0.5
        blocks = []
        for m in self.pinned_markers:
            idx = self._nearest_index(times, m['time'], max_gap=max_gap)
            color = m['color']
            header = f"<b>t={m['time']:.1f}s</b>"

            if idx is None:
                blocks.append(f"<div style='color:{color}'>{header}<br>(資料已捲出緩衝區)</div>")
                continue

            rows = [header]
            for ch in target_channels:
                v_vals = v_snapshot.get(ch, [])
                i_vals = i_snapshot.get(ch, [])
                v_str = (f"{v_vals[idx]:.3f}V"
                         if idx < len(v_vals) and not math.isnan(v_vals[idx])
                         else "N/A")
                i_str = (f"{i_vals[idx]:.3f}uA"
                         if idx < len(i_vals) and not math.isnan(i_vals[idx])
                         else "N/A")
                rows.append(f"CH{ch}: V={v_str}, I={i_str}")
            blocks.append(f"<div style='color:{color}'>" + "<br>".join(rows) + "</div>")

        self.marker_info_item.setHtml("<div style='background-color:transparent'>" + "<br>".join(blocks) + "</div>")
        self._reposition_marker_info()

    # --- 1. OCV 偵測 ---
    def start_ocv(self):
        if (self._closing or self._io_busy or self._worker is not None
                or self._test_active or self._inst_unconfirmed):
            return
        try:
            min_v = float(self.min_ocv_input.text())
            if not (2.8 <= min_v <= 4.3): raise ValueError
        except:
            QMessageBox.warning(self, "警告", "OCV 最低電壓必須介於 2.8V 至 4.3V 之間")
            return
        self._cal_valid = False  # #10 未經真機驗證：重新偵測須重新校準。
        want_sim = self.chk_sim_mode.isChecked()
        address = self.io_addr_input.currentText()
        self._run_io(lambda: self._connect_blocking(want_sim, address),
                     lambda created, exc: self._on_connected(created, exc, min_v))

    def _launch_ocv(self, min_v):
        for row in range(32):
            self.table.setItem(row, 1, QTableWidgetItem("X"))
            self.table.setItem(row, 2, QTableWidgetItem("測量中.."))
            self.table.setItem(row, 3, QTableWidgetItem("NA"))

        t = OcvThread(self.inst, min_v)
        self._worker = t
        t.finished_signal.connect(self.on_ocv_finished)
        t.finished.connect(self._on_worker_done)
        self._refresh_controls()
        self._refresh_status()
        t.start()

    def on_ocv_finished(self, success, msg, active_chs, valid_ocvs):
        if success:
            self.active_channels = active_chs
            for row in range(32):
                ch = row + 1
                # 授權通道數可能少於 32 (SYST:LIC:CATalog? 回 004~032)，回傳筆數會比 32 短
                if row < len(valid_ocvs):
                    try:
                        v = float(valid_ocvs[row])
                    except (TypeError, ValueError):
                        text = "Error"
                    else:
                        if not math.isfinite(v) or v > SENTINEL_THRESHOLD:
                            text = "NA"  # NaN／sentinel：儀器沒有有效讀值
                        elif v > TEST_OVP_V:
                            text = f"{v:.3f} >{TEST_OVP_V:g}V 排除"
                        else:
                            text = f"{v:.3f}"
                else:
                    text = "NA"
                self.table.setItem(row, 2, QTableWidgetItem(text))
                if ch in active_chs:
                    self.table.setItem(row, 1, QTableWidgetItem("V"))
                else:
                    self.table.setItem(row, 1, QTableWidgetItem("X"))

            if self._closing:
                return
            if active_chs:
                QMessageBox.information(self, "完成", msg + f"\n已自動勾選 {len(active_chs)} 個通道。")
            else:
                QMessageBox.warning(self, "警告", msg)
        else:
            self.active_channels = []
            for row in range(32):
                item = self.table.item(row, 2)
                if item is not None and item.text() == "測量中..":
                    self.table.setItem(row, 2, QTableWidgetItem("NA"))
                self.table.setItem(row, 1, QTableWidgetItem("X"))
            if not self._closing:
                QMessageBox.warning(self, "執行失敗", msg)

    # --- 2. In Situ 校準 ---
    def start_in_situ(self):
        if (self._closing or self._io_busy or self._worker is not None
                or self._test_active or self._inst_unconfirmed or self._target_dirty
                or not self.active_channels or self.inst is None):
            return
        self._cal_valid = False  # #10 未經真機驗證：本輪成功前禁止測試。
        for ch in self.active_channels:
            self.table.setItem(ch-1, 3, QTableWidgetItem("校準中.."))

        t = InSituThread(self.inst, list(self.active_channels), self.cal_level_combo.currentText())
        self._worker = t
        t.finished_signal.connect(self.on_insitu_finished)
        t.finished.connect(self._on_worker_done)
        self._refresh_controls()
        self._refresh_status()
        t.start()

    def on_insitu_finished(self, success, msg, res_data):
        self._cal_valid = success  # #10 未經真機驗證：存檔警告仍保留有效工作值。
        if success:
            for res_idx, ch in enumerate(self.active_channels):
                # 儀器回傳筆數可能少於 active_channels（授權通道數不足或回應被截斷）
                if res_idx < len(res_data):
                    try:
                        text = f"{float(res_data[res_idx]):.3f}"
                    except (TypeError, ValueError):
                        text = "Error"
                else:
                    text = "NA"
                self.table.setItem(ch-1, 3, QTableWidgetItem(text))

            if self._closing:
                return
            if msg.startswith("校準完成，但存檔到記憶體 1 失敗："):
                QMessageBox.warning(self, "存檔失敗", msg)
            else:
                QMessageBox.information(self, "完成", msg)
        else:
            for ch in self.active_channels:
                self.table.setItem(ch-1, 3, QTableWidgetItem("Error"))
            if not self._closing:
                QMessageBox.warning(self, "執行失敗", msg)

    # --- 3. 開始測試 ---
    FIRST_DATA_WARN_S = 900
    BACKFILL_MAX_S = 30

    def start_test(self):
        def ready():
            return (not self._closing and not self._io_busy and self._worker is None
                    and not self._test_active and not self._inst_unconfirmed
                    and not self._target_dirty and self.active_channels and self._cal_ok())

        if not ready():
            if not (self._closing or self._io_busy or self._test_active):
                QMessageBox.warning(self, "警告", "請先完成 OCV 偵測並重新校準成功，確認儀器狀態後才能測試。")
            return
        filepath = self.filepath_input.text()
        if not filepath:
            QMessageBox.warning(self, "警告", "請先設定 CSV 檔案儲存路徑")
            return
        try:
            interval = int(self.interval_input.text())
            # 手冊 INIT:TEST:MATC 的 <tint> 範圍為 1~256 秒；超過會被儀器丟進 error queue，
            # write() 不會拋例外，結果是 GUI 顯示測試進行中卻永遠讀不到資料。
            if not (5 <= interval <= 256): raise ValueError
        except ValueError:
            QMessageBox.warning(self, "警告", "間隔時間必須為 5~256 的整數（手冊 <tint> 上限 256 秒）")
            return
            
        fetch_v, fetch_i = self.chk_v.isChecked(), self.chk_i.isChecked()
        fetch_temp = self.chk_temp.isChecked()
        if not (fetch_v or fetch_i):
            QMessageBox.warning(self, "警告", "請在設定區至少勾選擷取電壓或電流")
            return

        duration_text = self.duration_input.text().strip()
        if duration_text:
            try:
                parts = duration_text.split(":")
                if len(parts) != 3: raise ValueError
                h, m, s = (int(p) for p in parts)
                if h < 0 or not (0 <= m < 60) or not (0 <= s < 60): raise ValueError
                duration = h * 3600 + m * 60 + s
                if duration <= 0: raise ValueError
            except ValueError:
                QMessageBox.warning(self, "警告", "總紀錄時間格式須為 HH:MM:SS(例如 01:30:00)，或留空代表不限制")
                return
        else:
            duration = None

        # 手冊：<time> 單位為分鐘，最大測試時長 = tint × 24 小時。
        # 留空時使用儀器上限，並明確提示；超過上限的指定時長直接拒絕。
        max_test_minutes = interval * 24 * 60
        limit_text = f"{interval * 24}:00:00（{interval * 24} 小時）"
        if duration:
            if duration > max_test_minutes * 60:
                QMessageBox.warning(self, "超過儀器時長上限", f"目前間隔 {interval} 秒，測試時長上限為 {limit_text}。")
                return
            test_minutes = math.ceil(duration / 60)
        else:
            test_minutes = max_test_minutes

        # #11 未經真機驗證：<time> 為分鐘；自停後 POIN? 是否保留總點數待確認。
        expected_total_points = _expected_total_points(test_minutes, interval)
        if duration is None:
            QMessageBox.information(
                self, "儀器時長上限",
                f"未指定總時間；目前間隔 {interval} 秒，儀器最多記錄 {limit_text}。"
                f"預期取得 {expected_total_points} 點後自動停止；"
                "若儀器點數不足未自動停止，請手動中斷。")

            if not ready():
                return

        # 對話框會跑巢狀事件迴圈，覆寫檔案前再確認狀態。
        csv_file = None
        try:
            if os.path.isfile(filepath) and os.path.getsize(filepath) > 0:
                if QMessageBox.question(
                        self, "確認覆寫", f"CSV 檔案已有資料，是否覆寫？\n{filepath}",
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                    return
            if not ready():
                return
            csv_file = open(filepath, mode='w', newline='')
            writer = csv.writer(csv_file)
            header = ["Time(s)"]
            for ch in self.active_channels:
                if fetch_v: header.append(f"CH{ch}_V")
                if fetch_i: header.append(f"CH{ch}_uA")
            if fetch_temp:
                header.append("Temp_C")
            writer.writerow(header)
            csv_file.flush()
        except (OSError, ValueError, csv.Error) as e:
            if csv_file is not None:
                try:
                    csv_file.close()
                except (OSError, ValueError):
                    log.exception("表頭寫入失敗後無法關閉 CSV")
            title = "無法建立 CSV" if csv_file is None else "CSV 表頭寫入失敗"
            QMessageBox.critical(self, title, f"{filepath}\n{e}")
            return

        active_str = ",".join(map(str, self.active_channels))
        cmd = (f"INIT:TEST:MATC {test_minutes}, {TEST_OVP_V}, {TEST_UVP_V}, {TEST_RES_OHM}, "
               f"{interval}, {TEST_CURR_A}, {TEST_OCP_A}, (@{active_str})")
        inst = self.inst

        def job():
            try:
                _ensure_idle(inst, "INIT:TEST:MATC 前")
            except _StartRejected:
                raise
            except Exception as e:
                raise _StartRejected(f"送出 INIT 前的檢查失敗：{e}") from e
            inst.write(cmd)
            errors = _read_instrument_errors(inst)
            if not errors:
                return
            text = "儀器回報錯誤：" + "; ".join(errors)
            if any(int(e.split(",", 1)[0]) == -213 for e in errors):
                raise _StartRejected(text)  # 已有別的測試在跑，不可中止
            # 量測值被截斷也可能回 -222，不能單看錯誤碼判定未啟動。
            deadline = time.monotonic() + IDLE_GRACE_S
            while time.monotonic() < deadline:
                if _is_measuring(inst):
                    raise RuntimeError(text)
                time.sleep(0.25)
            raise _StartRejected(text)

        self.csv_file, self.csv_writer = csv_file, writer
        self.fetch_thread = None
        self.test_duration = duration
        self._test_active = True
        self._run_io(job, lambda r, e: self._on_test_started(
            e, interval, filepath, fetch_v, fetch_i, fetch_temp, expected_total_points))

    def _on_test_started(self, exc, interval, filepath, fetch_v, fetch_i, fetch_temp, expected_total_points):
        if isinstance(exc, _StartRejected):
            self._test_active = False
            message = str(exc)
            if not self._close_csv_file(warn=False):
                message += "\nCSV 關閉失敗，請檢查檔案。"
            self._refresh_controls()
            self._refresh_status()
            QMessageBox.critical(self, "啟動失敗", message)
            return
        if exc is not None:
            # INIT 可能已送達，先中斷，避免等待使用者關閉錯誤對話框時仍在量測。
            self.stop_test(on_done=lambda stopped, data_ok: QMessageBox.critical(self, "啟動失敗", str(exc)))
            return
        if self._closing:
            return  # 由 _on_io_done → _continue_close 中斷本輪測試

        self._init_time = time.monotonic()
        self.test_start_time = None
        self._match_warning = None
        self._asking_abort = False
        self._stopping = False
        self._fetch_dead = self._data_gap = None
        self.fetched_v, self.fetched_i, self.fetched_temp = fetch_v, fetch_i, fetch_temp
        with self.data_lock:
            self.time_data.clear()
            for i in range(1, 33):
                self.v_data[i].clear()
                self.i_data[i].clear()
            self.temp_data.clear()

        self.lbl_temp_value.setText("外部溫度: N/A")
        self.current_interval = interval

        # 新測試開始，清除上一次測試留下的標記線 (時間點在新資料中已無意義)
        self._clear_all_markers()
        if self.hover_line_a is not None:
            self.hover_line_a.setVisible(False)
        if self.hover_line_b is not None:
            self.hover_line_b.setVisible(False)
        self.lbl_hover_info.setText("游標: -")

        self.reset_zoom()  # 開始測試時預設自動對齊

        self.update_plot(force_redraw=True)
        self.fetch_thread = FetchThread(
            self.inst, self.active_channels, interval,
            self.fetched_v, self.fetched_i, fetch_temp,
            self.csv_writer, self.csv_file, self.data_lock,
            self.time_data, self.v_data, self.i_data, self.temp_data,
            expected_total_points=expected_total_points
        )
        self.fetch_thread.update_signal.connect(self._on_fetch_update)
        self.fetch_thread.recovered_signal.connect(self.on_fetch_recovered)
        self.fetch_thread.error_signal.connect(self.on_fetch_error)
        self.fetch_thread.fatal_signal.connect(self.on_fetch_fatal)
        self.fetch_thread.completed_signal.connect(self.on_fetch_completed)
        self.fetch_thread.temp_signal.connect(self.on_temp_update)
        self.fetch_thread.start()
        log.info("測試開始 通道數=%d csv=%s", len(self.active_channels), filepath)

        self.progress_bar.setValue(0)
        self.progress_timer.start(1000)
        self._update_test_progress()

    def _schedule_plot(self):
        # 合併短時間內連續的更新訊號 (補抓/收尾時會連發)，每 ~100ms 最多重繪一次
        if not getattr(self, '_plot_pending', False):
            self._plot_pending = True
            QTimer.singleShot(100, self._run_scheduled_plot)

    def _run_scheduled_plot(self):
        self._plot_pending = False
        self.update_plot(force_redraw=False)

    def update_plot(self, force_redraw=False):
        """
        繪圖更新分為兩種路徑（同時更新圖A「電壓/電流」與圖B「溫度」兩張圖）：
        - 結構性重建 (force_redraw=True，或啟用通道集合改變，或溫度曲線顯示與否對不上)：
          clear 後完整重繪，含 legend，並重新建立游標線/標記線 (clear() 會把它們一併清掉)。
        - 一般資料更新：只用 setData 更新既有 PlotDataItem，不用重建整張圖。

        跟 matplotlib 版不同的是：pyqtgraph 的 ViewBox 會依自己的 autorange 狀態
        自動決定要不要跟著新資料重新縮放（使用者一手動縮放，autorange 就會被
        pyqtgraph 自動關閉），所以這裡完全不需要手動判斷/還原縮放視野。
        """
        show_v = self.plot_chk_v.isChecked() and self.fetched_v
        show_i = self.plot_chk_i.isChecked() and self.fetched_i
        show_temp = self.plot_chk_temp.isChecked() and self.fetched_temp

        # 只繪製「已啟用 且 使用者勾選要顯示於圖表」的通道；不影響資料記錄/CSV (仍以 active_channels 為準)
        target_channels = [ch for ch in self.active_channels if self.channel_display.get(ch, True)]

        temp_line_mismatch = show_temp != (self.line_temp is not None)

        with self.data_lock:
            time_snapshot = list(self.time_data)
            v_snapshot = {ch: list(self.v_data[ch]) for ch in target_channels}
            i_snapshot = {ch: list(self.i_data[ch]) for ch in target_channels}
            temp_snapshot = list(self.temp_data)

        # OCV 偵測後 active_channels 可能多出沒有資料的通道，長度與時間軸不符者不繪製
        n = len(time_snapshot)
        target_channels = [ch for ch in target_channels
                           if (not self.fetched_v or len(v_snapshot[ch]) == n)
                           and (not self.fetched_i or len(i_snapshot[ch]) == n)]
        self._plot_times = time_snapshot
        need_full_rebuild = (force_redraw or temp_line_mismatch
                             or self._plotted_channels != set(target_channels))

        if need_full_rebuild:
            self.plot_item_a.clear()
            self.vb_current.clear()
            self.plot_item_b.clear()
            self.legend_a.clear()
            self.legend_b.clear()
            self.lines_v = {}
            self.lines_i = {}
            self.line_temp = None

            for ch in target_channels:
                color = self.channel_colors[ch]

                if show_v:
                    line = self.plot_item_a.plot(time_snapshot, v_snapshot[ch],
                                                  pen=self._pen_from(self.combo_v_style, self.spin_v_width, color),
                                                  name=f"CH{ch} (V)")
                    self.lines_v[ch] = line

                if show_i:
                    pen = self._pen_from(self.combo_i_style, self.spin_i_width, color)
                    line = pg.PlotDataItem(time_snapshot, i_snapshot[ch], pen=pen)
                    self.vb_current.addItem(line)
                    self.legend_a.addItem(line, f"CH{ch} (uA)")
                    self.lines_i[ch] = line

            if show_temp:
                line = self.plot_item_b.plot(time_snapshot, temp_snapshot,
                                              pen=pg.mkPen('#e8e8ea', width=1.5), name="External Temp (°C)")
                self.line_temp = line

            # clear() 會把游標線/標記線/標記資訊文字方塊一併清掉，這裡重新建立
            self._create_overlay_items()

            for m in self.pinned_markers:
                pen = pg.mkPen(m['color'], width=1.2, style=Qt.DashLine)
                m['line_a'] = pg.InfiniteLine(angle=90, movable=False, pen=pen, pos=m['time'])
                m['line_b'] = pg.InfiniteLine(angle=90, movable=False, pen=pen, pos=m['time'])
                self.plot_item_a.addItem(m['line_a'], ignoreBounds=True)
                self.plot_item_b.addItem(m['line_b'], ignoreBounds=True)

            self._render_marker_panel()
            self._plotted_channels = set(target_channels)
        else:
            # 增量更新：只更新既有線條的資料
            for ch in target_channels:
                if show_v and ch in self.lines_v:
                    self.lines_v[ch].setData(time_snapshot, v_snapshot[ch])
                if show_i and ch in self.lines_i:
                    self.lines_i[ch].setData(time_snapshot, i_snapshot[ch])
            if show_temp and self.line_temp is not None:
                self.line_temp.setData(time_snapshot, temp_snapshot)
            if self.pinned_markers:
                self._render_marker_panel()

    def _close_csv_file(self, warn=True):
        csv_file = self.csv_file
        self.csv_file = None
        self.csv_writer = None
        if csv_file is not None:
            try:
                csv_file.close()
            except (OSError, ValueError) as e:
                log.exception("CSV 關閉失敗")
                if warn:
                    QMessageBox.warning(self, "CSV 關閉失敗", f"資料可能未完整儲存：\n{e}")
                return False
        return True

    def _on_fetch_update(self):
        # 第一批可能已累積多點，仍以收到訊號時為準，不回推起算時間。
        if self._test_active and not self._stopping and self.test_start_time is None:
            self.test_start_time = time.monotonic()
            if self._data_gap == self._match_warning:
                self._data_gap = None
            self.progress_bar.setFormat("測試進度: %p%" if self.test_duration else "記錄中")
            self._refresh_status()
        self._schedule_plot()

    def on_fetch_error(self, msg):
        if self._stopping or not self._test_active:
            return
        self._data_gap = msg
        self._refresh_status()

    def on_fetch_recovered(self):
        self._data_gap = None
        self._refresh_status()

    def _finish_test(self, reason):
        ft = self.fetch_thread

        def report(stopped, data_ok):
            if not stopped:
                return  # _on_stopped 已提示中斷失敗
            if data_ok:
                QMessageBox.information(
                    self, "測試完成", f"{reason}，測試自動停止。\n"
                    f"已記錄 {ft.current_offset}／預期 {ft.expected_total_points} 點")
            else:
                QMessageBox.warning(self, "資料警告", "儀器已停止，但資料可能不完整。")

        self.stop_test(on_done=report)

    def on_fetch_completed(self):
        if self._closing or self._stopping or not self._test_active or self._fetch_dead:
            return
        self._finish_test("儀器已達記錄上限")

    def _ask_fetch_abort(self, title, msg):
        ft = self.fetch_thread
        self._asking_abort = True
        try:
            answer = QMessageBox.question(
                self, title, msg + "\n儀器可能仍在量測，是否立即中斷？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        finally:
            self._asking_abort = False
        if (answer == QMessageBox.Yes and self._test_active and not self._stopping
                and not self._closing and self.fetch_thread is ft):
            self.stop_test(manual=True)

    def on_fetch_fatal(self, msg):
        if self._closing or self._stopping or not self._test_active or self._fetch_dead:
            return
        ft = self.fetch_thread
        ft._fatal_notified = True
        ft.stop()
        self._fetch_dead = f"擷取中斷（最後成功點 {ft.current_offset * ft.interval} 秒）"
        log.error("%s：%s", self._fetch_dead, msg)
        if self.test_start_time is None:
            self.test_start_time = time.monotonic()
        self.progress_bar.setFormat("擷取中斷 %p%" if self.test_duration else "擷取中斷")
        self._refresh_status()
        self._ask_fetch_abort("擷取中斷", msg)

    def stop_test(self, manual=False, on_done=None, allow_rebuild=False):
        """非同步停止；on_done(stopped, data_ok) 分別回報停止結果與資料完整性。"""
        if self._io_busy or (self._closing and on_done is None):
            return
        should_abort = self._test_active or self._inst_unconfirmed
        log.info("停止測試 manual=%s unconfirmed=%s", manual, self._inst_unconfirmed)
        self._stopping = True
        self.progress_timer.stop()
        ft = getattr(self, 'fetch_thread', None)
        if ft is not None:
            ft.stop()
        csv_file = self.csv_file
        notes = []  # 背景執行緒不能彈窗，警告收集後由 _on_stopped 顯示

        def job():
            if ft is not None and not ft.wait(60000):
                raise TimeoutError("等候擷取執行緒結束逾時，未送出 ABORt。")
            # 僅本輪檔案可補抓。重試中斷必須先核對序號，不再補抓。
            if (not allow_rebuild and ft is not None and csv_file is not None
                    and ft.csv_file is csv_file):
                if ft._csv_error:
                    notes.append(("CSV 寫入失敗", "停止前最後一批資料寫入 CSV 失敗，檔案可能不完整。"))
                elif ft._fatal_error and not manual:
                    notes.append(("停止補抓略過", "擷取通訊失敗，最後一段資料可能未擷取。"))
                else:
                    # 只有明確手動停止可越過通訊 fatal。補抓失敗仍要中斷儀器。
                    deadline = time.monotonic() + self.BACKFILL_MAX_S
                    try:
                        while True:
                            progressed = ft._fetch_once(allow_comm_fatal=manual)
                            if ft._csv_error:
                                raise OSError("CSV 寫入失敗，補抓資料可能未完整儲存。")
                            if time.monotonic() >= deadline:
                                notes.append(("停止補抓未完成", f"補抓已達 {self.BACKFILL_MAX_S} 秒，可能仍有未擷取資料。"))
                                break
                            if not progressed:
                                break
                    except Exception as e:
                        notes.append(("停止補抓失敗", f"最後資料可能未完整擷取：\n{e}"))
            if should_abort:
                return self._abort_inst(allow_rebuild)

        def finished(errors, exc):
            def report(stopped, data_ok):
                # 先完成本機清理。Measuring 已歸零的佇列錯誤另行顯示，不影響資料完整性。
                if errors:
                    text = "ABORt 後儀器錯誤：" + "; ".join(errors)
                    log.warning(text)
                    QMessageBox.warning(self, "儀器已停止", text)
                if on_done:
                    on_done(stopped, data_ok)

            self._on_stopped(exc, notes, report)

        self._run_io(job, finished)

    def _abort_inst(self, allow_rebuild):
        """背景執行緒：送 ABORt，確認 Measuring 歸零後再讀錯誤佇列。"""
        inst = self.inst
        ft = getattr(self, "fetch_thread", None)
        if allow_rebuild:
            self._cal_valid = False
            inst.resync()
            if ft is not None:
                ft._needs_resync = False
        inst.write("ABORt")
        if not allow_rebuild and (inst.suspect or (ft is not None and ft._needs_resync)):
            inst.resync()
            if ft is not None:
                ft._needs_resync = False
        if not _wait_not_measuring(inst, 5):
            raise TimeoutError("ABORt 後 5 秒儀器仍在量測。")
        return _read_instrument_errors(inst)

    def _on_stopped(self, exc, notes, on_done):
        self._inst_unconfirmed = exc is not None
        if exc is None:
            self._test_active = False
            self._fetch_dead = self._data_gap = None
            self._init_time = self.test_start_time = None
            self.progress_bar.setFormat("測試進度: %p%")
        # wait 逾時時擷取執行緒仍可能寫檔，留待重試確認結束後再關。
        ft = getattr(self, 'fetch_thread', None)
        closed = (ft is None or not ft.isRunning()) and self._close_csv_file()
        for title, text in notes:
            QMessageBox.warning(self, title, text)
        if exc is not None:
            log.error("中斷失敗，儀器狀態未確認", exc_info=exc)
            QMessageBox.warning(self, "中斷失敗", f"儀器狀態未確認，請重按「中斷測試」重試或手動處理儀器：\n{exc}")
        if on_done:
            on_done(exc is None, closed and not notes)

    def closeEvent(self, event):
        if self._force_close:
            event.accept()
            return
        event.ignore()  # 關窗是非同步的：由 _continue_close 在作業收乾淨後呼叫 close()
        if self._closing:
            return
        worker = self._worker
        cancel_worker = isinstance(worker, _PollingThread) and worker.isRunning()
        if cancel_worker or self._test_active:
            if QMessageBox.question(
                    self, "確認關閉", "儀器作業或測試仍在進行中，是否中斷並關閉？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            # 對話框跑過巢狀事件迴圈，期間狀態可能已變；下面全部重新判斷。
            if self._closing or self._force_close:
                return
            worker = self._worker
            cancel_worker = isinstance(worker, _PollingThread) and worker.isRunning()
        self._closing = True
        self._close_timer.start(self.CLOSE_TIMEOUT_MS)
        if cancel_worker:
            # 取消 OCV／校準；是否需要 ABORt 交由 _on_worker_done 依 worker.issued 判斷。
            worker.stop()
        self._refresh_controls()
        self._refresh_status()
        self._continue_close()
        if self._force_close:
            event.accept()  # 巢狀 close() 在 closeEvent 內無效，直接由本事件接受

    def _on_close_stopped(self, stopped, data_ok):
        if not self._closing or self._force_close:
            return
        if stopped:
            self._continue_close()
        else:
            self._ask_close_unconfirmed()

def _mock_gui(**kw):
    """明確設定狀態，避免 Mock 自動產生的 truthy 欄位讓守門測試假通過。"""
    from unittest.mock import Mock

    gui = Mock()
    gui._closing = gui._test_active = gui._target_dirty = False
    gui._worker = gui._fetch_dead = gui._data_gap = gui._init_time = None
    gui._close_timer = QTimer()
    gui._close_timer.setSingleShot(True)
    gui._close_timer.timeout.connect(gui._on_close_timeout)
    gui._cal_valid = gui._inst_unconfirmed = gui._io_busy = gui._force_close = False
    gui._stopping = True
    gui.test_start_time = gui.inst = gui.fetch_thread = gui.csv_file = None
    gui.active_channels = []
    gui._cal_ok.side_effect = lambda: BT2152App._cal_ok(gui)
    for key, value in kw.items():
        setattr(gui, key, value)
    return gui


def _selftest_contract():
    from itertools import product
    from unittest import TestCase
    from unittest.mock import Mock, call, patch

    check = TestCase()
    idn = "Keysight Technologies,BT2152B, ABC123 ,A.01"
    no_error = '+0,"No error"'
    error = '-200,"Execution error"'
    rm = Mock()
    first, second, wrong, invalid, timeout = sessions = [Mock() for _ in range(5)]
    rm.open_resource.side_effect = sessions
    first.query.side_effect = ["1,2,3", idn]
    second.query.side_effect = [idn.replace(" ABC123 ", "ABC123"), no_error, "gui", "fetch"]
    wrong.query.return_value = idn.replace("ABC123", "OTHER")
    invalid.query.side_effect = ["0", "K,OTHER,123,F", "K,BT2152B, ,F"]
    timeout.query.side_effect = TimeoutError()
    link = VisaLink(rm, "test-address")
    assert not link.is_sim and not link.rebuilt and link.address == "test-address"
    assert first.timeout == 10000 and _idn_serial(link.idn) == "ABC123"
    assert first.query.call_args_list == [call("*IDN?")] * 2
    gui, fetch = Mock(inst=link), Mock(inst=link)
    fetch.inst.resync()
    first.close.assert_called_once_with()
    assert gui.inst.rebuilt and second.timeout == 10000
    assert gui.inst.query("A?") == "gui" and fetch.inst.query("B?") == "fetch"
    assert second.query.call_args_list == [call("*IDN?"), call("SYST:ERR?"), call("A?"), call("B?")]
    with patch.object(log, "exception") as logged:
        second.close.side_effect = OSError("close")
        with check.assertRaises(_IdentityMismatch):
            link.resync()
        logged.assert_called_once()
    wrong.query.assert_called_once_with("*IDN?")
    link.close()
    with check.assertRaisesRegex(OSError, "儀器連線已關閉"):
        link.write("ABORt")
    with check.assertRaisesRegex(OSError, "儀器連線已關閉"):
        link.query("*IDN?")
    assert not link.suspect
    with check.assertRaises(RuntimeError):
        link.resync()
    assert invalid.query.call_count == 3
    with check.assertRaises(TimeoutError):
        link.resync()
    timeout.query.assert_called_once_with("*IDN?")
    for raw in sessions:
        raw.close.assert_called_once_with()
        raw.write.assert_not_called()
        raw.clear.assert_not_called()

    # VisaLink.suspect 生命週期：查詢例外設旗標並原樣重拋、黏著、失敗重開保留、成功重開清除、讀錯逾時再標、clear 零次。
    s_rm = Mock()
    s1, s_wrong, s_tmo, s_ok, s_drain = s_sessions = [Mock() for _ in range(5)]
    s_rm.open_resource.side_effect = s_sessions
    avai_err = TimeoutError("AVAI timeout")
    s1.query.side_effect = [idn, avai_err, no_error]
    s_wrong.query.return_value = idn.replace("ABC123", "OTHER")
    s_tmo.query.side_effect = TimeoutError("IDN timeout")
    s_ok.query.side_effect = [idn, no_error]
    s_drain.query.side_effect = [idn, TimeoutError("drain timeout")]
    slink = VisaLink(s_rm, "suspect-addr")
    assert not slink.suspect and not VisaLink.suspect
    try:
        slink.query("SENS:OCV:AVAI?")
    except TimeoutError as exc:
        assert exc is avai_err
    else:
        raise AssertionError("AVAI? 例外未原樣重拋")
    assert slink.suspect and not VisaLink.suspect
    assert slink.query("SYST:ERR?") == no_error and slink.suspect
    slink.write("ABORt")
    assert slink.suspect
    slink.close()
    assert slink.suspect
    with check.assertRaises(_IdentityMismatch):
        slink.resync()
    assert slink.suspect
    with check.assertRaises(TimeoutError):
        slink.resync()
    assert slink.suspect
    slink.resync()
    assert not slink.suspect and not VisaLink.suspect
    with check.assertRaises(TimeoutError):
        slink.resync()
    assert slink.suspect
    slink.close()
    for raw in s_sessions:
        raw.close.assert_called_once_with()
        raw.clear.assert_not_called()
    for raw in (s_wrong, s_tmo, s_ok, s_drain):
        raw.write.assert_not_called()

    inst = Mock()
    inst.query.side_effect = [no_error] + [error] * 25 + [no_error]
    with patch.object(log, "warning") as warning:
        assert _drain_errors(inst, "空") == []
        warning.assert_not_called()
        assert _drain_errors(inst, "殘留") == [error] * 25
        warning.assert_called_once()
        inst.query.side_effect = None
        inst.query.return_value = error
        inst.query.reset_mock()
        with check.assertRaisesRegex(RuntimeError, "仍未清空"):
            _drain_errors(inst, "持續錯誤")
        assert inst.query.call_count == ERROR_DRAIN_LIMIT

    # 用虛擬時鐘驗證寬限期，不需真的等待儀器。
    for stays_busy in (False, True):
        now = 0.0

        def advance(seconds):
            nonlocal now
            now += seconds

        def query(cmd):
            if cmd == "SYST:ERR?":
                return no_error
            assert cmd == "STAT:OPER:COND?"
            return "+1.60E1" if stays_busy or now < 0.75 else "0"

        inst.query.side_effect = query
        with patch.object(time, "monotonic", lambda: now), patch.object(time, "sleep", advance):
            if stays_busy:
                with check.assertRaises(_StartRejected):
                    _ensure_idle(inst, "忙碌")
                assert now == IDLE_GRACE_S
            else:
                assert _ensure_idle(inst, "轉閒置") == [] and now == 0.75
    inst.write.assert_not_called()

    sim = MockInstrument()
    assert sim.is_sim and sim.address == "模擬" and not sim.rebuilt and not sim.suspect and not MockInstrument.suspect
    assert sim.query("*IDN?") == sim.idn == "Keysight Technologies,BT2152B,MOCK000001,A.01.51-60-04-10"
    assert sim.query("SYST:LIC:CAT?") == "032"
    with check.assertRaises(ValueError):
        sim.query("STAT:OPER:UNKNOWN?")
    assert not sim.suspect
    with patch.object(time, "time", return_value=10.0) as clock:
        sim.write("INIT:TEST:OCV 4.5, 0.5, 0.01, 1, (@1:8,10)")
        assert _is_measuring(sim)
        clock.return_value += 2
        assert not _is_measuring(sim)
        assert sim._parse_chanlist("(@1:8,10)") == list(range(1, 9)) + [10]
        assert len(sim.query("FETC:VOLT:OCV? (@1:8,10)").split(",")) == 9
        sim.write("CAL:WIRE:RES:INS (@1:8,10)")
        assert sim.query("STAT:OPER:COND?") == "1"
        clock.return_value += 2
        assert sim.query("STAT:OPER:COND?") == "0"
        sim.match_delay_s = 2.0
        sim.write("INIT:TEST:MATC invalid")
        sim.write("INIT:TEST:MATC 60, 4.3, 2.5, 1.0, 5, 1e-4, 0.01, (@1:8,10)")
        sim.write("INIT:TEST:OCV 4.5, 0.5, 0.01, 1, (@1:32)")
        assert int(sim.query("STAT:OPER:COND?")) == OPER_MEASURING | (1 << 13)
        assert _read_instrument_errors(sim) == ['-102,"Syntax error"', '-213,"INIT ignored"']
        assert int(sim.query("STAT:OPER:COND?")) == OPER_MEASURING
        clock.return_value += 1
        assert sim.query("FETC:CURR:LOG:POIN?") == "0"
        clock.return_value += 2
        assert sim.query("FETC:CURR:LOG:POIN?") == sim.query("FETC:VOLT:LOG:POIN?") != "0"
        sim.write("ABORt")
        assert not _is_measuring(sim)
    sim.suspect = True
    assert sim.suspect and not MockInstrument.suspect
    sim.resync()
    assert sim.rebuilt and not sim.suspect

    gui = _mock_gui(inst=sim, active_channels=[1])
    controls = (gui.btn_detect, gui.btn_cal, gui.btn_start, gui.btn_stop,
                gui.btn_search, gui.chk_sim_mode, gui.io_addr_input)
    for flags in product((False, True), repeat=8):
        closing, busy, worker, active, uncertain, dirty, valid, rebuilt = flags
        gui._closing, gui._io_busy = closing, busy
        gui._worker = object() if worker else None
        gui._test_active, gui._inst_unconfirmed = active, uncertain
        gui._target_dirty, gui._cal_valid, sim.rebuilt = dirty, valid, rebuilt
        BT2152App._refresh_controls(gui)
        idle = not any(flags[:5])
        ready = idle and not dirty
        stop = (active or uncertain) and not (busy or closing)
        expected = (idle, ready, ready and valid and not rebuilt, stop, idle, idle, idle)
        for widget, enabled in zip(controls, expected):
            widget.setEnabled.assert_called_once_with(enabled)
            widget.setEnabled.reset_mock()
    gui = _mock_gui(rm=None, _cal_valid=True)
    assert not gui._cal_ok()
    BT2152App._refresh_controls(gui)
    for widget in (gui.btn_cal, gui.btn_start, gui.btn_search):
        widget.setEnabled.assert_called_once_with(False)
    print("_selftest_contract 全部通過")


def _selftest_wire_res():
    """#10 未經真機驗證：假儀器確認驗值、error queue 與存檔。"""

    channels = [2, 7]
    no_error = '+0,"No error"'

    class _StubInst(MockInstrument):
        def __init__(self, response, errors=()):
            super().__init__()
            self.response = response
            self.writes = []
            self.available = iter(["0", "1"])
            self.errors = iter(errors)
            self.error_reads = []

        def write(self, cmd):
            self.writes.append(cmd)
            super().write(cmd)

        def query(self, cmd):
            if cmd == "SENS:WIRE:RES:AVAI?":
                return next(self.available)
            if cmd.startswith("CAL:WIRE:RES:VAL?") and self.response is not None:
                return self.response
            if cmd == "SYST:ERR?":
                err = next(self.errors, super().query(cmd))
                self.error_reads.append(err)
                if isinstance(err, Exception):
                    raise err
                return err
            return super().query(cmd)

    def calibrate(inst):
        thread = InSituThread(inst, channels, "MED")
        results = []
        thread.finished_signal.connect(lambda *args: results.append(args))
        thread.run()
        assert len(results) == 1, results
        return results[0]

    # 未經真機驗證：每案帶期望值；None 表示檢查 MockInstrument 的產值範圍。
    cases = [(None, True, None, None), ("0.05,5.0", True, [0.05, 5.0], None),
             ("+5.000000E-02, +1.000000E-01\n", True, [0.05, 0.1], None),
             ("0.05,0.001", True, [0.05, 0.001], None),
             ("0.05", False, [], "筆數不符"),
             ("0.05,0.1,0.2", False, [], "筆數不符")]
    for raw in ("9.91E37", "0", "-0.1", "0.000999", "5.01", "garbage", "nan", "inf", "+inf", "-inf", ""):
        cases.append((f"0.05,{raw}", False, [], raw))

    for response, expected, expected_values, detail in cases:
        inst = _StubInst(response)
        success, msg, values = calibrate(inst)
        assert success is expected, msg
        assert inst.writes.count("CAL:WIRE:RES:SAVE 1") == int(expected), inst.writes
        if expected:
            if expected_values is None:  # 保留 MockInstrument 的校準產值與回傳格式。
                assert len(values) == len(channels) and all(0.05 <= v <= 0.25 for v in values), values
            else:
                assert values == expected_values, values
            assert inst.error_reads == [no_error] * 4, inst.error_reads
        else:
            assert values == expected_values and detail in msg and "原始值" in msg, msg
            assert WIRE_RES_FAILURE_NOTE in msg, msg
            assert (str(channels) if detail == "筆數不符" else "通道 7") in msg, msg
            if detail in ("0", "-0.1", "0.000999"):
                assert "0 為開機/CLEar 預設值，無法確認校準有效" in msg, msg
            if detail == "5.01":
                assert "請檢查通道 7 後重新 OCV 偵測→校準；本 GUI 不支援 >5Ω" in msg, msg
            if detail == "+inf":
                assert "必須為有限值" in msg and "sentinel" not in msg, msg
            if detail == "9.91E37":
                assert "無效值 sentinel" in msg and "必須為有限值" not in msg, msg
            assert inst.error_reads == [no_error] * 3, inst.error_reads

    # 未經真機驗證：數值合法但本輪有錯不 SAVE；SAVE 後有錯仍成功並警告。
    error = '-222,"Data out of range"'
    error2 = '-200,"Execution error"'
    for errors, expected, saves, detail in (
            ([error, error2, '0,"No error"'], False, 0, "本輪儀器錯誤"),
            (['0,"No error"', error, '0,"No error"'], True, 1, "校準完成，但存檔到記憶體 1 失敗："),
            (["garbage"], False, 0, "無法判讀 SYST:ERR?"),
            (['0,"No error"', "garbage"], False, 1, "無法判讀 SYST:ERR?"),
            (['0,"No error"', OSError("通訊失敗")], False, 1, "通訊失敗")):
        inst = _StubInst("0.05,0.1", [no_error, no_error, *errors])
        success, msg, values = calibrate(inst)
        assert success is expected and detail in msg, msg
        assert values == ([0.05, 0.1] if expected else []), values
        assert inst.writes.count("CAL:WIRE:RES:SAVE 1") == saves, inst.writes
        assert len(inst.error_reads) == len(errors) + 2, inst.error_reads
        if error in errors:
            assert error in msg, msg
        if error2 in errors:
            assert error2 in msg, msg

    inst = _StubInst("0.05,0.1", [no_error, error, no_error])
    success, msg, values = calibrate(inst)
    assert not success and not values and error in msg, msg
    assert inst.writes == ["CONF:INS:CURR MED"], inst.writes

    for errors, detail in (([error, no_error], error), ([OSError("通訊失敗")], "通訊失敗")):
        inst = _StubInst("0.05,5.01", [no_error, no_error, *errors])
        success, msg, values = calibrate(inst)
        assert not success and not values, msg
        assert all(part in msg for part in ("通道 7", "原始值='5.01'", detail)), msg
        assert "CAL:WIRE:RES:SAVE 1" not in inst.writes, inst.writes

    # 未經真機驗證：錯誤讀取有上限。
    inst = _StubInst("0.05,0.1", [error] * 11)
    assert _read_instrument_errors(inst) == [error] * 10
    assert len(inst.error_reads) == 10
    print("_selftest_wire_res 全部通過")


def _selftest_start_stop():
    from unittest.mock import Mock, patch

    channels = [2, 7]
    for active in ([], channels):
        for cal_valid in (False, True):
            for unconfirmed in (False, True):
                gui = _mock_gui(inst=MockInstrument(), active_channels=active, _cal_valid=cal_valid,
                                _inst_unconfirmed=unconfirmed, _test_active=True)
                gui._close_csv_file.return_value = True
                done = Mock()
                BT2152App._on_stopped(gui, None, [], done)
                done.assert_called_once_with(True, True)
                assert not gui._test_active and not gui._inst_unconfirmed
                BT2152App._refresh_controls(gui)
                gui.btn_start.setEnabled.assert_called_once_with(bool(active) and cal_valid)
                gui._inst_unconfirmed = unconfirmed
                if not (active and cal_valid and not unconfirmed):
                    with patch.object(QMessageBox, "warning") as warning, patch.object(QMessageBox, "question") as question:
                        BT2152App.start_test(gui)
                    warning.assert_called_once()
                    assert "重新校準成功" in warning.call_args.args[2], warning.call_args
                    question.assert_not_called()
                    gui.filepath_input.text.assert_not_called()

    gui = _mock_gui(inst=MockInstrument(), _test_active=True)
    done = Mock()
    with patch.object(QMessageBox, "warning"):
        BT2152App._on_stopped(gui, None, [("警告", "資料不完整")], done)
    done.assert_called_once_with(True, False)

    # 同步跑真正的 job 與回呼，僅略過執行緒排程；記錄每一筆 write。
    def make_gui():
        inst = MockInstrument()
        inst.write = Mock(wraps=inst.write)
        gui = _mock_gui(inst=inst, _cal_valid=True, active_channels=channels,
                        data_lock=threading.Lock(), time_data=deque([42]), pinned_markers=[42],
                        fetched_v=False, fetched_i=True, fetched_temp=False)
        gui.filepath_input.text.return_value = "selftest.csv"
        gui.interval_input.text.return_value = "5"
        gui.duration_input.text.return_value = "00:00:30"
        gui.chk_v.isChecked.return_value = True
        gui.chk_i.isChecked.return_value = gui.chk_temp.isChecked.return_value = False
        gui.v_data = {ch: deque([3.7]) for ch in range(1, 33)}
        gui.i_data = {ch: deque([0]) for ch in range(1, 33)}
        gui._clear_all_markers.side_effect = gui.pinned_markers.clear
        gui.FIRST_DATA_WARN_S = BT2152App.FIRST_DATA_WARN_S
        gui.BACKFILL_MAX_S = BT2152App.BACKFILL_MAX_S
        gui.progress_timer = QTimer()
        for name in ("start_test", "_on_test_started", "_on_fetch_update", "_update_test_progress",
                     "_close_csv_file", "on_fetch_error", "on_fetch_recovered", "on_fetch_fatal",
                     "_ask_fetch_abort", "on_fetch_completed", "_finish_test", "stop_test",
                     "_on_stopped", "_abort_inst", "_refresh_status", "_refresh_controls"):
            setattr(gui, name, getattr(BT2152App, name).__get__(gui))

        def run_io(fn, cb):
            try:
                result = fn()
            except Exception as exc:
                cb(None, exc)
            else:
                cb(result, None)
            gui._refresh_controls()
            gui._refresh_status()

        gui._run_io.side_effect = run_io
        return gui

    def writes(gui):
        return [c.args[0] for c in gui.inst.write.call_args_list]

    def check_preserved(gui):
        assert list(gui.time_data) == gui.pinned_markers == [42]
        assert list(gui.v_data[2]) == [3.7] and not gui.fetched_v and gui.fetched_i
        gui.update_plot.assert_not_called()
        gui._clear_all_markers.assert_not_called()
        assert gui.csv_file is None and not gui._test_active

    def advance(seconds):
        clock.return_value += seconds

    with (patch.object(time, "monotonic", return_value=100.0) as clock,
          patch.object(time, "sleep", side_effect=advance),
          patch.object(FetchThread, "start") as launch,
          patch.object(os.path, "isfile", return_value=False) as exists,
          patch("builtins.open") as create,
          patch.object(QMessageBox, "warning") as warn,
          patch.object(QMessageBox, "critical") as critical,
          patch.object(QMessageBox, "information") as info,
          patch.object(QMessageBox, "question", return_value=QMessageBox.No) as ask,
          patch.object(log, "warning") as logged,
          patch.object(log, "error"), patch.object(log, "exception")):
        for field in ("_closing", "_io_busy", "_worker", "_test_active", "_target_dirty"):
            gui = make_gui()
            setattr(gui, field, True)
            gui.start_test()
            gui.filepath_input.text.assert_not_called()
        gui = make_gui()
        exists.return_value = True
        with patch.object(os.path, "getsize", return_value=1):
            ask.side_effect = lambda *_: setattr(gui, "_closing", True) or QMessageBox.Yes
            gui.start_test()
            ask.side_effect = None
        exists.return_value = False
        assert gui._closing and not writes(gui)
        gui = make_gui()
        gui.duration_input.text.return_value = ""
        info.side_effect = lambda *_: setattr(gui, "_target_dirty", True)
        gui.start_test()
        info.side_effect = None
        info.reset_mock()
        assert gui._target_dirty and not writes(gui)
        create.assert_not_called()

        for step in ("open", "write", "flush"):
            gui = make_gui()
            f = create.return_value = Mock()
            target = create if step == "open" else getattr(f, step)
            target.side_effect = OSError(step)
            critical.reset_mock()
            gui.start_test()
            target.side_effect = None
            critical.assert_called_once()
            check_preserved(gui)
            gui.btn_start.setEnabled.assert_not_called()
            assert not writes(gui)
            if step != "open":
                f.close.assert_called_once_with()

        # INIT 前檢查失敗不送任何指令；-213 即使 Measuring=1 也不可中斷。
        for error in ("busy", "precheck", -213, -221, -222):
            gui = make_gui()
            f = create.return_value = Mock()
            if error == "busy":
                gui.inst._test_start = 1
            elif error == "precheck":
                gui.inst.query = Mock(side_effect=TimeoutError())
            else:
                def reject(cmd):
                    gui.inst._errors.append(f'{error},"rejected"')
                    if error == -213:
                        gui.inst._test_start = 1
                gui.inst.write.side_effect = reject
            gui.start_test()
            check_preserved(gui)
            f.close.assert_called_once_with()
            assert not gui._inst_unconfirmed
            gui.btn_start.setEnabled.assert_called_with(True)
            sent = writes(gui)
            if isinstance(error, int):
                assert len(sent) == 1 and sent[0].startswith("INIT:TEST:MATC")
            else:
                assert not sent
        launch.assert_not_called()

        # -222 但確實啟動，或送出後通訊失敗，均需嘗試 ABORt。
        for fault in ("measuring", "write", "read", "read+abort"):
            gui = make_gui()
            inst = gui.inst

            def fail_start(cmd):
                if cmd == "ABORt" and fault == "read+abort":
                    raise OSError("abort")
                MockInstrument.write(inst, cmd)
                if cmd.startswith("INIT"):
                    if fault == "write":
                        raise TimeoutError("write")
                    if fault == "measuring":
                        inst._errors.append('-222,"clipped"')
                    else:
                        inst.query = Mock(side_effect=[TimeoutError("read"), "0", '0,"ok"'])

            inst.write.side_effect = fail_start
            gui.start_test()
            sent = writes(gui)
            assert len(sent) == 2 and sent[0].startswith("INIT:") and sent[1] == "ABORt"
            assert gui._inst_unconfirmed == gui._test_active == (fault == "read+abort")
            assert gui.csv_file is None

        # 殘留錯誤記原文、無 *CLS；匹配 60 秒不計入設定的 30 秒。
        gui = make_gui()
        residual = '-200,"residual"'
        gui.inst._errors.append(residual)
        logged.reset_mock()
        gui.start_test()
        ft = gui.fetch_thread
        ft._fetch_once = Mock(return_value=False)
        assert len(writes(gui)) == 1 and writes(gui)[0].startswith("INIT:")
        assert residual in logged.call_args.args
        assert not gui.pinned_markers and not gui.time_data and gui.fetched_v
        assert gui.progress_timer.isActive() and gui._init_time == clock()
        advance(60)
        gui._update_test_progress()
        gui.progress_bar.setFormat.assert_called_with("匹配中 01:00")
        assert gui.test_start_time is None and len(writes(gui)) == 1
        ft.current_offset = 3
        ft.update_signal.emit()
        assert gui.test_start_time == clock()
        ft.error_signal.emit("暫時斷線")
        assert gui._data_gap and "#d1a04a" in gui.lbl_conn_status.setStyleSheet.call_args.args[0]
        ft.recovered_signal.emit()
        assert gui._data_gap is None and "#4db06e" in gui.lbl_conn_status.setStyleSheet.call_args.args[0]
        advance(29)
        ft.update_signal.emit()
        gui._update_test_progress()
        assert len(writes(gui)) == 1
        advance(1)
        gui._update_test_progress()
        assert writes(gui)[1:] == ["ABORt"] and not gui._test_active
        assert gui._init_time is gui.test_start_time is None
        info.assert_called_once()
        assert info.call_args.args[1] == "測試完成" and "已記錄 3／預期 12 點" in info.call_args.args[2]

        gui = make_gui()
        gui.duration_input.text.return_value = ""
        gui.start_test()
        assert gui.progress_timer.isActive()
        logged.reset_mock()
        advance(900)
        gui._update_test_progress()
        gui._update_test_progress()
        logged.assert_called_once()
        assert gui._data_gap and len(writes(gui)) == 1
        gui.fetch_thread.update_signal.emit()
        assert gui._data_gap is None
        gui.stop_test()

        # 確認停止與資料完整性分開：只有兩者成功才顯示測試完成。
        for fault in ("timeout", "close", "csv", "stuck", "parse", "comm", "queue", None):
            gui = make_gui()
            f = create.return_value = Mock()
            gui.start_test()
            ft = gui.fetch_thread
            ft._fetch_once = Mock(return_value=False)
            if fault == "timeout":
                ft._fetch_once.side_effect = lambda **kw: advance(10) or True
            elif fault == "close":
                f.close.side_effect = OSError("close")
            elif fault == "csv":
                ft._csv_error = ft._fatal_error = True
            elif fault == "stuck":
                gui.inst.write.side_effect = lambda cmd: None
            elif fault in ("parse", "comm"):
                gui.inst.query = Mock(side_effect=["0", "bad" if fault == "parse" else OSError()])
            elif fault == "queue":
                gui.inst._errors.append('-200,"sensor"')
            info.reset_mock()
            warn.reset_mock()
            logged.reset_mock()
            before = clock()
            ft.completed_signal.emit()
            assert writes(gui)[1:] == ["ABORt"]
            if fault in ("stuck", "parse", "comm"):
                assert gui._inst_unconfirmed and warn.call_args.args[1] == "中斷失敗"
                gui.btn_start.setEnabled.assert_called_with(False)
                gui.btn_stop.setEnabled.assert_called_with(True)
                if fault == "stuck":
                    assert clock() - before == 5
            else:
                assert not gui._inst_unconfirmed and not gui._test_active
            if fault == "timeout":
                assert clock() - before == 30 and ft._fetch_once.call_count == 3
            if fault in ("timeout", "close", "csv"):
                assert "儀器已停止，但資料可能不完整" in warn.call_args.args[2]
            if fault == "queue":
                assert "sensor" in warn.call_args.args[2] and "sensor" in logged.call_args.args[0]
            if fault in ("queue", None):
                info.assert_called_once()
                assert info.call_args.args[1] == "測試完成"
            else:
                info.assert_not_called()

        # 等待逾時不能搶 session 或關檔；重試先核身，序號不同不送 ABORt。
        gui = make_gui()
        gui.start_test()
        ft = gui.fetch_thread
        ft.wait = Mock(return_value=False)
        ft.isRunning = Mock(return_value=True)
        ft._fetch_once = Mock()
        gui.stop_test(manual=True)
        ft.wait.assert_called_once_with(60000)
        assert gui._inst_unconfirmed and len(writes(gui)) == 1 and gui.csv_file is ft.csv_file
        ft.wait.return_value = True
        ft.isRunning.return_value = False
        gui.inst.resync = Mock(side_effect=_IdentityMismatch("序號不符"))
        gui.stop_test(allow_rebuild=True)
        gui.inst.resync.assert_called_once_with()
        assert gui._inst_unconfirmed and not gui._cal_valid and len(writes(gui)) == 1
        gui.inst.resync.side_effect = None
        gui.stop_test(allow_rebuild=True)
        assert not gui._inst_unconfirmed and writes(gui)[1:] == ["ABORt"]
        ft._fetch_once.assert_not_called()
        gui.stop_test()
        assert writes(gui)[1:] == ["ABORt"]

        # 補抓或擷取逾時後 _needs_resync=True 時，_abort_inst(allow_rebuild=False) 須先 resync 再確認 Measuring。
        for ft_flag, inst_flag in ((True, False), (True, True)):
            gui = make_gui()
            gui.start_test()
            ft = gui.fetch_thread
            ft._fatal_error = True
            ft._needs_resync = ft_flag
            gui.inst.suspect = inst_flag
            seq = []
            orig_write, orig_query, orig_resync = gui.inst.write, gui.inst.query, gui.inst.resync
            gui.inst.write = Mock(side_effect=lambda cmd: (seq.append(("W", cmd)), orig_write(cmd))[-1])
            gui.inst.query = lambda cmd: (seq.append(("Q", cmd)), orig_query(cmd))[-1]
            gui.inst.resync = Mock(side_effect=lambda: (seq.append(("R", "resync")), orig_resync())[-1])
            gui.stop_test()
            assert not ft._needs_resync and not gui.inst.suspect and not gui._inst_unconfirmed
            assert gui.inst.resync.call_count == 1
            assert seq.index(("W", "ABORt")) < seq.index(("R", "resync")) < seq.index(("Q", "STAT:OPER:COND?")), seq
        gui = make_gui()
        gui.start_test()
        ft = gui.fetch_thread
        ft._fatal_error = True
        ft._needs_resync = True
        gui.inst.resync = Mock(side_effect=OSError("重同步失敗"))
        gui.stop_test()
        assert gui._inst_unconfirmed and gui._test_active

        # 無 fetch_thread 時（如 OCV／校準中斷），inst.suspect 單獨為真須走 ABORt → resync → STAT；
        # 重建失敗不可查 STAT 並維持未確認；乾淨 session 則零次重建。
        gui = make_gui()
        gui._test_active = True
        gui.fetch_thread = None
        gui.inst.suspect = True
        seq = []
        orig_write, orig_query, orig_resync = gui.inst.write, gui.inst.query, gui.inst.resync
        gui.inst.write = Mock(side_effect=lambda cmd: (seq.append(("W", cmd)), orig_write(cmd))[-1])
        gui.inst.query = lambda cmd: (seq.append(("Q", cmd)), orig_query(cmd))[-1]
        gui.inst.resync = Mock(side_effect=lambda: (seq.append(("R", "resync")), orig_resync())[-1])
        gui.stop_test()
        assert not gui.inst.suspect and not gui._inst_unconfirmed and not gui._test_active
        assert gui.inst.resync.call_count == 1
        assert seq.index(("W", "ABORt")) < seq.index(("R", "resync")) < seq.index(("Q", "STAT:OPER:COND?")), seq

        gui = make_gui()
        gui._test_active = True
        gui.fetch_thread = None
        gui.inst.suspect = True
        seq = []
        orig_write, orig_query = gui.inst.write, gui.inst.query
        gui.inst.write = Mock(side_effect=lambda cmd: (seq.append(("W", cmd)), orig_write(cmd))[-1])
        gui.inst.query = lambda cmd: (seq.append(("Q", cmd)), orig_query(cmd))[-1]

        def fail_resync():
            seq.append(("R", "resync"))
            raise OSError("重同步失敗")

        gui.inst.resync = Mock(side_effect=fail_resync)
        gui.stop_test()
        assert gui._inst_unconfirmed and gui._test_active and gui.inst.suspect
        assert ("W", "ABORt") in seq and ("R", "resync") in seq
        assert not any(k == "Q" and cmd == "STAT:OPER:COND?" for k, cmd in seq), seq

        for with_ft in (False, True):
            gui = make_gui()
            if with_ft:
                gui.start_test()
                gui.fetch_thread._fetch_once = Mock(return_value=False)
            else:
                gui._test_active = True
                gui.fetch_thread = None
            gui.inst.resync = Mock()
            gui.stop_test()
            gui.inst.resync.assert_not_called()
            assert not gui._inst_unconfirmed and not gui._test_active

        # fatal 前有／無資料皆保留期限；拒絕中斷後，期限只問一次。
        for offset in (0, 4):
            gui = make_gui()
            gui.start_test()
            ft = gui.fetch_thread
            ft.current_offset = offset
            if offset:
                ft.update_signal.emit()
                advance(5)
            ask.reset_mock()
            info.reset_mock()
            ft._fatal_error = True
            ft.fatal_signal.emit("通訊失敗")
            assert f"{offset * 5} 秒" in gui._fetch_dead and gui.progress_timer.isActive()
            assert ask.call_count == 1 and ask.call_args.args[-1] == QMessageBox.No
            advance(25 if offset else 30)
            gui._update_test_progress()
            gui._update_test_progress()
            assert ask.call_count == 2 and "總紀錄時間" in ask.call_args.args[1]
            assert len(writes(gui)) == 1 and gui._test_active
            info.assert_not_called()
            gui.stop_test()
            assert gui._fetch_dead is None

        gui = make_gui()
        gui.start_test()
        ft = gui.fetch_thread
        ft._fetch_once = Mock(return_value=False)
        ask.return_value = QMessageBox.Yes
        ft._fatal_error = True
        ft.fatal_signal.emit("通訊失敗")
        ft._fetch_once.assert_called_once_with(allow_comm_fatal=True)
        assert writes(gui)[1:] == ["ABORt"]

        gui = make_gui()
        gui.inst.write.side_effect = lambda cmd: setattr(gui, "_closing", True)
        gui.start_test()
        assert gui._test_active and gui.fetch_thread is None
        gui.stop_test()
        assert len(writes(gui)) == 1
        gui.stop_test(on_done=Mock())
        assert writes(gui)[1:] == ["ABORt"]

    for stopping, active in ((True, True), (True, False), (False, False)):
        gui = _mock_gui(_stopping=stopping, _test_active=active)
        BT2152App.on_fetch_completed(gui)
        gui._finish_test.assert_not_called()
    print("_selftest_start_stop 全部通過")


def _selftest_lifecycle():
    from unittest.mock import Mock, patch

    for channels in ([], [2, 7]):
        for unconfirmed in (False, True):
            for success, msg in ((False, "校準失敗"), (True, "完成"),
                                 (True, "校準完成，但存檔到記憶體 1 失敗：失敗")):
                gui = _mock_gui(inst=MockInstrument(), active_channels=channels,
                                _cal_valid=True, _inst_unconfirmed=unconfirmed)
                with patch.object(QMessageBox, "information") as info, patch.object(QMessageBox, "warning") as warning:
                    BT2152App.on_insitu_finished(gui, success, msg, [0.05, 0.1] if success else [])
                if msg.startswith("校準完成，但"):
                    warning.assert_called_once_with(gui, "存檔失敗", msg)
                    info.assert_not_called()
                assert gui._cal_valid is success
                BT2152App._refresh_controls(gui)
                gui.btn_start.setEnabled.assert_called_once_with(bool(channels) and success and not unconfirmed)

    # OCV 輸入無效時保留既有校準與測試按鈕狀態。
    for min_v in ("garbage", "2.7", "4.4"):
        gui = _mock_gui(_cal_valid=True)
        gui.min_ocv_input.text.return_value = min_v
        with patch.object(QMessageBox, "warning"):
            BT2152App.start_ocv(gui)
        assert gui._cal_valid is True
        gui.btn_start.setEnabled.assert_not_called()
        gui._run_io.assert_not_called()

    # 即使位址相同，每次 OCV 也須關閉原連線，重建失敗不可沿用校準。
    for fail in (False, True):
        old = Mock(address="test-address")
        gui = _mock_gui(inst=old, _cal_valid=True)
        gui.rm.open_resource.side_effect = OSError("連線失敗") if fail else None
        gui.rm.open_resource.return_value.query.return_value = MockInstrument.idn
        try:
            BT2152App._connect_blocking(gui, False, "test-address")
        except OSError:
            assert fail and gui.inst is None
        else:
            assert not fail and isinstance(gui.inst, VisaLink)
        old.close.assert_called_once_with()
        assert gui._cal_valid is False

    _selftest_lifecycle_gui()
    print("_selftest_lifecycle 全部通過")


def _selftest_lifecycle_gui():
    """T6：用真視窗＋MockInstrument 走完整連線／OCV／校準／關窗流程（stop_test 與開始測試的守門屬 T5，不在此驗）。"""
    import tempfile
    from unittest.mock import Mock, patch

    sent, closed = [], []
    orig_write, orig_close = MockInstrument.write, MockInstrument.close
    MockInstrument.write = lambda self, c: (sent.append(c), orig_write(self, c))[1]
    MockInstrument.close = lambda self: (closed.append(1), orig_close(self))[1]
    shown = []

    def popup(kind):
        return lambda *a, **k: shown.append((kind, a[1] if len(a) > 1 else "")) or QMessageBox.Yes

    def pump(cond, sec, what):
        end = time.time() + sec
        while not cond():
            QApplication.processEvents()
            time.sleep(0.01)
            assert time.time() < end, f"TIMEOUT {what}: {shown}"

    def new_app():
        app = BT2152App()
        app.show()
        app.chk_sim_mode.setChecked(True)
        return app

    def ready_app(cal=True):
        app = new_app()
        app.start_ocv()
        pump(lambda: app._worker is None and not app._io_busy and app.active_channels, 20, "OCV")
        if cal:
            app.start_in_situ()
            pump(lambda: app._worker is None and app._cal_valid, 20, "校準")
        return app

    def finish(app):
        app._closing = False
        app._force_close = True
        app.close()

    patches = [patch.object(QMessageBox, n, staticmethod(popup(n)))
               for n in ("information", "warning", "critical", "question")]
    for p_ in patches:
        p_.start()
    try:
        # (1) 結果 slot：顯示規則、失敗收尾、關窗中不彈窗。
        app = new_app()
        values = [3.7, float("nan"), 4.352, 2.5, 9.91e37]
        app.on_ocv_finished(True, "OCV偵測完成。", [1], values)
        texts = [app.table.item(r, 2).text() for r in range(6)]
        assert texts == ["3.700", "NA", "4.352 >4.3V 排除", "2.500", "NA", "NA"], texts
        assert app.active_channels == [1] and app.table.item(0, 1).text() == "V"
        assert app.table.item(2, 1).text() == "X" and shown[-1][0] == "information"
        app._launch_ocv = Mock()
        shown.clear()
        app.on_ocv_finished(False, "失敗", [], [])
        assert app.active_channels == [] and shown[-1][0] == "warning"
        assert all(app.table.item(r, 1).text() == "X" for r in range(32))
        for r in range(32):
            app.table.setItem(r, 2, QTableWidgetItem("測量中.."))
        app.on_ocv_finished(False, "失敗", [], [])
        assert all(app.table.item(r, 2).text() == "NA" for r in range(32))
        shown.clear()
        app._closing = True
        app.on_ocv_finished(True, "完成", [1], [3.7])
        app.on_ocv_finished(False, "失敗", [], [])
        app.active_channels = [1]
        app.on_insitu_finished(True, "完成", [0.1])
        app.on_insitu_finished(False, "失敗", [])
        app.on_search_finished(True, "ok", ["A"])
        app.on_search_finished(False, "bad", [])
        app._on_connected(True, OSError("x"), 3.0)
        assert shown == [], shown
        app._closing = False
        app._target_dirty = True
        app._on_connected(True, None, 3.0)
        assert not app._target_dirty and app._launch_ocv.call_count == 1
        app._target_dirty = True
        app._closing = True
        app._on_connected(True, None, 3.0)
        assert not app._target_dirty and app._launch_ocv.call_count == 1  # 關窗中不啟動 OCV
        app._closing = False
        app._on_connected(True, OSError("連線失敗"), 3.0)
        assert shown[-1][0] == "critical" and app.active_channels == []
        assert all(app.table.item(r, 1).text() == "X" for r in range(32))
        finish(app)

        # (2) 入口守門：關窗中搜尋／OCV／校準都不得啟動任何作業。
        app = ready_app()
        sent.clear()
        for flag, value in (("_closing", True), ("_io_busy", True), ("_worker", object()),
                            ("_test_active", True), ("_inst_unconfirmed", True), ("_target_dirty", True)):
            setattr(app, flag, value)
            with patch.object(app, "_run_io") as run_io, patch.object(app, "_refresh_controls"):
                if flag != "_target_dirty":  # 重新 OCV 正是清除 dirty 的途徑，不擋
                    app.start_ocv()
                    app.search_instruments()
                app.start_in_situ()
                run_io.assert_not_called()
            assert app._worker is (value if flag == "_worker" else None) and sent == [], flag
            setattr(app, flag, None if flag == "_worker" else False)
        app.active_channels = []
        app.start_in_situ()  # 通道為空
        assert app._worker is None and sent == []
        finish(app)

        # (3) 位址／模式改變立即使校準與開始失效；搜尋結果位址不變則維持有效。
        app = ready_app()
        assert app.btn_start.isEnabled() and not app._target_dirty
        addr = app.io_addr_input.currentText()
        app.on_search_finished(True, "找到", [addr, "TCPIP0::other::inst0::INSTR"])
        app.on_search_finished(True, "找到", [])
        app.on_search_finished(True, "找到", ["TCPIP0::other::inst0::INSTR"])
        assert app.io_addr_input.currentText() == addr and not app._target_dirty
        assert app._cal_valid and app.btn_start.isEnabled() and app.btn_cal.isEnabled()
        app.io_addr_input.setEditText(addr + "x")
        assert app._target_dirty and not app._cal_valid
        assert not app.btn_cal.isEnabled() and not app.btn_start.isEnabled()
        finish(app)
        app = ready_app()
        app.chk_sim_mode.setChecked(False)
        assert app._target_dirty and not app.btn_cal.isEnabled() and not app.btn_start.isEnabled()
        app.chk_sim_mode.setChecked(True)  # 改了再改回來仍算失效
        assert app._target_dirty and not app.btn_start.isEnabled()
        sent.clear()
        app.start_in_situ()  # 入口也要擋，不只靠按鈕
        assert app._worker is None and sent == []
        finish(app)

        # (4) 閒置關窗：不送 ABORt、只需一次 close()、連線關閉一次。
        app = ready_app()
        sent.clear(); closed.clear()
        assert app.close() is True and app._force_close and not app.isVisible()
        assert sent.count("ABORt") == 0 and len(closed) == 1 and app._worker is None
        assert not app._close_timer.isActive()

        # (5) 連線中關窗：等連線完成、不啟動 OCV、不送 ABORt。
        app = new_app()
        sent.clear()
        app.start_ocv()
        assert app._io_busy
        assert app.close() is False and app._closing
        pump(lambda: app._force_close, 10, "連線中關窗")
        assert sent.count("ABORt") == 0 and "INIT:TEST:OCV 4.5, 0.5, 0.01, 1, (@1:32)" not in sent
        assert app._worker is None and not app.isVisible()

        # (6) OCV／校準中關窗：已送出 INIT／CAL 後取消輪詢、送 ABORt 一次；守門階段關窗不送 ABORt。
        for kind in ("OCV", "校準"):
            app = ready_app(cal=False) if kind == "校準" else new_app()
            if kind == "OCV":
                app.start_ocv()
                pump(lambda: app._worker is not None, 10, "OCV 執行緒")
            else:
                app.start_in_situ()
                assert isinstance(app._worker, InSituThread)
            thread = app._worker
            pump(lambda: thread.issued, 10, f"{kind} 已送出指令")
            sent.clear()
            t0 = time.time()
            assert app.close() is False and app._closing
            assert not app.btn_stop.isEnabled() and not app.btn_start.isEnabled()
            pump(lambda: app._force_close, 15, f"{kind} 中關窗")
            assert time.time() - t0 < 12, time.time() - t0
            assert sent.count("ABORt") == 1 and not thread.isRunning()
            assert app._worker is None and not app._io_busy

        # 他機忙碌守門：不送 ABORt、不詢問、不觸發 _abort_inst。
        for kind in ("OCV", "校準"):
            app = ready_app(cal=False)
            app._ask_close_choice = Mock(return_value="cancel")
            sent.clear()
            try:
                with (patch(f"{__name__}._is_measuring", return_value=True),
                      patch.object(app, "_abort_inst", side_effect=OSError("非預期中斷")) as abort_mock):
                    if kind == "OCV":
                        app.start_ocv()
                        pump(lambda: app._worker is not None, 10, "OCV 守門執行緒")
                    else:
                        app.start_in_situ()
                    thread = app._worker
                    assert isinstance(thread, _PollingThread) and not thread.issued
                    assert app.close() is False and app._closing
                    pump(lambda: app._force_close or app._ask_close_choice.called, 15, f"{kind} 守門中關窗")
                app._ask_close_choice.assert_not_called()
                abort_mock.assert_not_called()
                assert app._force_close and not app.isVisible()
                assert sent == [] and not thread.isRunning()
                assert app._worker is None and not app._io_busy
            finally:
                if app._worker is not None or app._io_busy:
                    pump(lambda: app._worker is None and not app._io_busy, 5, f"{kind} 守門清理")
                if not app._force_close:
                    finish(app)

        # 空閒、送出前取消：OCV 卡在 SYST:LIC:CAT?、校準卡在守門 STAT:OPER:COND?、校準 CONF 後 SYST:ERR?。
        for phase in ("ocv_lic", "cal_gate", "cal_conf"):
            app = ready_app(cal=False)
            app._ask_close_choice = Mock(return_value="cancel")
            sent.clear()
            entered, release = threading.Event(), threading.Event()
            orig_q = app.inst.query
            paused = [False]

            def gated_query(cmd, _phase=phase, _orig=orig_q, _entered=entered, _release=release, _paused=paused):
                hit = ((_phase == "ocv_lic" and cmd == "SYST:LIC:CAT?")
                       or (_phase == "cal_gate" and cmd == "STAT:OPER:COND?")
                       or (_phase == "cal_conf" and cmd == "SYST:ERR?"
                           and any(c.startswith("CONF:INS:CURR") for c in sent)))
                if hit and not _paused[0]:
                    _paused[0] = True
                    _entered.set()
                    _release.wait(10)
                return _orig(cmd)

            app.inst.query = gated_query
            try:
                if phase == "ocv_lic":
                    app._launch_ocv(3.0)
                else:
                    app.start_in_situ()
                thread = app._worker
                assert isinstance(thread, _PollingThread)
                pump(entered.is_set, 10, f"送出前取消 {phase} 進入")
                assert app.close() is False and app._closing
                release.set()
                pump(lambda: app._force_close or app._ask_close_choice.called, 15, f"送出前取消 {phase} 關窗")
                app._ask_close_choice.assert_not_called()
                assert app._force_close and not app.isVisible()
                assert not thread.issued and not thread.isRunning()
                assert app._worker is None and not app._io_busy
                if phase == "cal_conf":
                    assert len(sent) == 1 and sent[0].startswith("CONF:INS:CURR"), sent
                else:
                    assert sent == [], sent
            finally:
                release.set()
                if app._worker is not None or app._io_busy:
                    pump(lambda: app._worker is None and not app._io_busy, 5, f"送出前取消 {phase} 清理")
                if not app._force_close:
                    finish(app)

        # R1：已送出 INIT／CAL 後關窗逾時，回收後保留中斷權且零自動 ABORt，手動中斷恰一次並解鎖。
        for kind in ("OCV", "校準"):
            app = ready_app(cal=False)
            sent.clear()
            entered, release = threading.Event(), threading.Event()
            avai_cmd = "SENS:OCV:AVAI?" if kind == "OCV" else "SENS:WIRE:RES:AVAI?"
            orig_q = app.inst.query
            paused = [False]

            def hold_avai(cmd, _avai=avai_cmd, _orig=orig_q, _entered=entered, _release=release, _paused=paused):
                if cmd == _avai and not _paused[0]:
                    _paused[0] = True
                    _entered.set()
                    _release.wait(10)
                return _orig(cmd)

            app.inst.query = hold_avai
            try:
                if kind == "OCV":
                    app._launch_ocv(3.0)
                else:
                    app.start_in_situ()
                thread = app._worker
                assert isinstance(thread, _PollingThread)
                pump(entered.is_set, 10, f"{kind} R1 進入 AVAI?")
                assert thread.issued
                sent.clear()
                app.CLOSE_TIMEOUT_MS = 300
                shown.clear()
                assert app.close() is False and app._closing and app._close_timer.isActive()
                pump(lambda: not app._closing, 5, f"{kind} R1 關窗逾時")
                assert app._worker is thread and thread.isRunning()
                assert not app._force_close and app.isVisible() and shown[-1][0] == "information"
                assert not app.btn_stop.isEnabled() and not app.btn_detect.isEnabled() and sent == []
                release.set()
                pump(lambda: app._worker is None, 10, f"{kind} R1 回收 worker")
                assert not app._closing and not app._force_close and app.isVisible()
                assert app._test_active and not app._inst_unconfirmed and not app._io_busy
                assert app.btn_stop.isEnabled()
                assert not app.btn_detect.isEnabled() and not app.btn_cal.isEnabled()
                assert not app.btn_start.isEnabled() and not app.btn_search.isEnabled()
                assert not app.chk_sim_mode.isEnabled() and not app.io_addr_input.isEnabled()
                assert sent == [], sent
                app.btn_stop.click()
                assert app._io_busy
                pump(lambda: not app._io_busy, 10, f"{kind} R1 手動中斷")
                assert sent == ["ABORt"], sent
                assert not app._test_active and not app._inst_unconfirmed
                assert app.btn_detect.isEnabled() and not app.btn_stop.isEnabled()
                if kind == "校準":
                    assert app.btn_cal.isEnabled()
            finally:
                release.set()
                if app._worker is not None or app._io_busy:
                    pump(lambda: app._worker is None and not app._io_busy, 5, f"{kind} R1 清理")
                if not app._force_close:
                    finish(app)

        # (7) 測試中關窗：停止一次、所有執行緒結束；INIT 進行中關窗也會停止剛啟動的測試。
        for during_init in (False, True):
            app = ready_app()
            app.filepath_input.setText(os.path.join(tempfile.mkdtemp(), "o.csv"))
            app.interval_input.setText("5")
            app.start_test()
            if during_init:
                assert app._io_busy
            else:
                pump(lambda: len(app.time_data) > 0, 20, "首筆資料")
            sent.clear()
            assert app.close() is False and app._closing
            pump(lambda: app._force_close, 25, "測試中關窗")
            assert sent.count("ABORt") == 1, sent
            ft = getattr(app, "fetch_thread", None)
            assert ft is None or not ft.isRunning()
            assert app._worker is None and not app._io_busy and not app.isVisible()

        # (8) 狀態未確認：三個選項各一案；重試不可補抓、不手動。
        for choice in ("retry", "force", "cancel", "retry-fail"):
            app = ready_app(cal=False)
            app.inst = MockInstrument()
            app._test_active = app._inst_unconfirmed = True
            app._refresh_controls()
            choices = iter(["retry", "cancel"] if choice == "retry-fail" else [choice])
            asked = []
            app._ask_close_choice = lambda: asked.append(1) or next(choices)
            sent.clear(); closed.clear()
            with patch.object(FetchThread, "_fetch_once") as fetch_once, \
                    patch.object(app, "stop_test", wraps=app.stop_test) as stop:
                if choice == "retry-fail":
                    app.inst.write = Mock(side_effect=OSError("ABORt 失敗"))
                    app.inst.resync = Mock()
                app.close()
                if choice in ("retry", "force"):
                    pump(lambda: app._force_close, 10, choice)
                else:
                    pump(lambda: not app._closing and not app._io_busy, 10, choice)
                fetch_once.assert_not_called()
            assert len(asked) == (2 if choice == "retry-fail" else 1), asked
            if choice == "retry":
                stop.assert_called_once_with(manual=False, allow_rebuild=True, on_done=app._on_close_stopped)
                assert sent.count("ABORt") == 1 and not app._inst_unconfirmed and len(closed) == 1
            elif choice == "force":
                stop.assert_not_called()
                assert sent.count("ABORt") == 0 and len(closed) == 1
            else:
                assert not app._force_close and not app._closing and not app._close_timer.isActive()
                assert app._inst_unconfirmed and app.btn_stop.isEnabled() and len(closed) == 0
                if choice == "cancel":
                    stop.assert_not_called()
                else:
                    stop.assert_called_once_with(manual=False, allow_rebuild=True, on_done=app._on_close_stopped)
            finish(app)

        # (9) 搜尋卡住：逾時後取消關閉並提示，之後可再關閉。
        app = new_app()
        gate = threading.Event()
        app.rm = Mock()
        app.rm.list_resources.side_effect = lambda: gate.wait(20) and []
        app.CLOSE_TIMEOUT_MS = 300
        app.search_instruments()
        assert isinstance(app._worker, ResourceSearchThread) and not app.btn_search.isEnabled()
        shown.clear()
        assert app.close() is False and app._closing and app._close_timer.isActive()
        pump(lambda: not app._closing, 5, "搜尋逾時")
        assert shown[-1][0] == "information" and not app._force_close and app.isVisible()
        gate.set()
        pump(lambda: app._worker is None, 5, "搜尋結束")
        assert app.btn_detect.isEnabled() and app.btn_search.text() == "搜尋儀器"
        assert app.close() is True and app._force_close
    finally:
        for p_ in patches:
            p_.stop()
        MockInstrument.write, MockInstrument.close = orig_write, orig_close


def _selftest_markers():
    window = BT2152App()
    try:
        window.show()
        window.current_interval = 5.0
        window.active_channels = [1, 2]
        window.channel_display = {1: True, 2: True}
        window.time_data.extend([5.0, 10.0, 15.0])
        window.v_data[1].extend([3.5, float('nan'), 3.8])
        window.i_data[1].extend([10.0, 12.345, float('nan')])
        window.v_data[2].extend([3.6, 3.7, float('nan')])
        window.i_data[2].extend([11.0, float('nan'), float('nan')])

        # 釘 A、B -> 刪 A -> 再釘 C：B 與 C 顏色不得相同
        window._toggle_pin_marker(5.0)
        window._toggle_pin_marker(10.0)
        assert len(window.pinned_markers) == 2
        color_a, color_b = window.pinned_markers[0]['color'], window.pinned_markers[1]['color']
        assert color_a != color_b

        window._toggle_pin_marker(5.0)  # 刪 A
        assert len(window.pinned_markers) == 1
        assert window.pinned_markers[0]['time'] == 10.0

        window._toggle_pin_marker(15.0)  # 釘 C
        assert len(window.pinned_markers) == 2
        colors = {m['time']: m['color'] for m in window.pinned_markers}
        assert colors[10.0] == color_b
        assert colors[15.0] != color_b
        assert colors[15.0] == MARKER_COLORS[0]

        # NaN 顯示 N/A（不帶單位），且面板 HTML 不含 nan
        html = window.marker_info_item.textItem.toHtml()
        plain = window.marker_info_item.textItem.toPlainText()
        assert "nan" not in html.lower(), f"HTML 不得含 nan：{html}"
        assert "CH1: V=N/A, I=12.345uA" in plain, plain
        assert "CH2: V=3.700V, I=N/A" in plain, plain
        assert "CH1: V=3.800V, I=N/A" in plain, plain
        assert "CH2: V=N/A, I=N/A" in plain, plain
    finally:
        window._force_close = True
        window.close()
    print("_selftest_markers 全部通過")


def _selftest_wait_available():
    """#9 的假儀器自檢；AVAI? 受理判斷未經真機驗證。"""
    from unittest.mock import Mock, patch

    query = "SENS:OCV:AVAI?"
    no_error = '+0,"No error"'

    class _StubInst:
        def __init__(self, values, error='+0,"No error"', cancel_at=None, cancel_on_err=False):
            self.cancel_on_err = cancel_on_err
            self.values = iter(values)
            self.error = error
            self.cancel_at = cancel_at
            self.polls = 0
            self.commands = []
            self.thread = None

        def query(self, cmd):
            self.commands.append(cmd)
            if cmd == "SYST:ERR?":
                if self.cancel_on_err:
                    self.thread.stop()
                return self.error
            assert cmd == query, cmd
            self.polls += 1
            if self.polls == self.cancel_at:
                self.thread.stop()
            return next(self.values, "1")

    def make_thread(inst):
        inst.thread = _PollingThread(inst)
        return inst.thread

    # 殘留的 1 必須先歸零，再等本輪完成。
    inst = _StubInst(["1", "1", "0", "1"])
    assert make_thread(inst)._wait_available(query, 1, settle_s=1) is True
    assert inst.polls == 4 and "SYST:ERR?" not in inst.commands

    # 永遠為 1：不論 error queue 是否有錯，都必須拋例外。
    for error, message in (('+0,"No error"', "儀器未受理指令或狀態不明"),
                           ('-200,"Execution error"', "儀器拒絕指令")):
        inst = _StubInst([], error=error)
        try:
            make_thread(inst)._wait_available(query, 1, settle_s=0.01)
        except RuntimeError as exc:
            assert message in str(exc) and error in str(exc), str(exc)
        else:
            raise AssertionError("AVAI? 永遠為 1 時不得成功")
        assert inst.commands[-1] == "SYST:ERR?"
        assert inst.commands.count("SYST:ERR?") == 1

    # settle 與完成輪詢期間取消，均回 False，且不查錯。
    for values, cancel_at in ((["1"], 1), (["0", "1"], 2)):
        inst = _StubInst(values, cancel_at=cancel_at)
        assert make_thread(inst)._wait_available(query, 1, settle_s=0.1) is False
        assert "SYST:ERR?" not in inst.commands

    # SYST:ERR? 格式認不得：拋例外。
    inst = _StubInst([], error="garbage")
    try:
        make_thread(inst)._wait_available(query, 1, settle_s=0.01)
    except RuntimeError as exc:
        assert "無法判讀" in str(exc), str(exc)
    else:
        raise AssertionError("SYST:ERR? 無法判讀時不得成功")

    # 查錯期間被取消：回 False，不拋例外。
    inst = _StubInst([], error='-200,"x"', cancel_on_err=True)
    assert make_thread(inst)._wait_available(query, 1, settle_s=0.01) is False

    inst = _StubInst(["0", "0"], cancel_on_err=True)
    assert make_thread(inst)._wait_available(query, 1) is False
    assert inst.commands == [query, query, "SYST:ERR?"], inst.commands

    # 主迴圈第一次未完成就查錯，之後每五秒查一次。
    now = 0
    error_poll_times = []
    inst = _StubInst(["0"] * 12 + ["1"])
    original_query = inst.query

    def timed_query(cmd):
        if cmd == "SYST:ERR?":
            error_poll_times.append(now)
        return original_query(cmd)

    def advance_clock(seconds):
        nonlocal now
        now += seconds

    inst.query = timed_query
    with patch.object(time, "monotonic", side_effect=lambda: now), \
            patch.object(time, "sleep", side_effect=advance_clock):
        assert make_thread(inst)._wait_available(query, 20) is True
    assert error_poll_times == [0, 5, 10], error_poll_times
    assert inst.commands[:3] == [query, query, "SYST:ERR?"], inst.commands

    def run_worker(thread):
        results = []
        thread.finished_signal.connect(lambda *args: results.append(args))
        thread.run()
        assert len(results) == 1, results
        return results[0]

    for count, license_reply in ((4, "004"), (16, '"016"'), (32, "+32")):
        chanlist = f"(@1:{count})"
        fetch_query = f"FETC:VOLT:OCV? {chanlist}"
        samples = ["4.300", "4.301", "9.91E37", "inf"] + ["2.0"] * (count - 4)
        for response in (samples, samples[:-1]):
            replies = {
                "SYST:ERR?": no_error,
                "STAT:OPER:COND?": "0",
                "SYST:LIC:CAT?": license_reply,
                fetch_query: ",".join(response),
            }
            available = iter(("0", "1"))
            inst = Mock()
            inst.query.side_effect = lambda cmd: next(available) if cmd == query else replies[cmd]
            success, msg, active, values = run_worker(OcvThread(inst, 2.5))
            inst.write.assert_called_once_with(f"INIT:TEST:OCV 4.5, 0.5, 0.01, 1, {chanlist}")
            inst.query.assert_called_with(fetch_query)
            if len(response) == count:
                assert success and active == [1] and len(values) == count, msg
                assert values[:2] == [4.300, 4.301], values
                assert all(math.isnan(value) for value in values[2:4]), values
            else:
                assert not success and "OCV 筆數不符" in msg and not active and not values, msg

    for license_reply in ("no license", "000", "+33", "-4"):
        replies = {"SYST:ERR?": no_error, "STAT:OPER:COND?": "0", "SYST:LIC:CAT?": license_reply}
        inst = Mock()
        inst.query.side_effect = replies.__getitem__
        success, msg, active, values = run_worker(OcvThread(inst, 2.5))
        assert not success and repr(license_reply) in msg and not active and not values, msg
        inst.write.assert_not_called()

    # 兩種作業都必須在忙碌時拒絕啟動，且在 AVAI? 恆為 0 時迅速報出拒絕原因。
    rejection = '-200,"Execution error"'
    for worker, args, available_query, start_command in (
            (OcvThread, (2.5,), query, "INIT:TEST:OCV 4.5, 0.5, 0.01, 1, (@1:4)"),
            (InSituThread, ([1], "MED"), "SENS:WIRE:RES:AVAI?", "CAL:WIRE:RES:INS (@1)")):
        inst = Mock()
        replies = {"SYST:ERR?": no_error, "STAT:OPER:COND?": str(OPER_MEASURING)}
        inst.query.side_effect = replies.__getitem__
        success, msg, *_ = run_worker(worker(inst, *args))
        assert not success and "儀器正在量測" in msg, msg
        inst.write.assert_not_called()

        inst = Mock()
        errors = deque()
        replies = {"STAT:OPER:COND?": "0", "SYST:LIC:CAT?": "004", available_query: "0"}

        def query_after_start(cmd):
            if cmd == "SYST:ERR?":
                return errors.popleft() if errors else no_error
            return replies[cmd]

        def reject_start(cmd):
            if cmd == start_command:
                errors.append(rejection)

        inst.query.side_effect = query_after_start
        inst.write.side_effect = reject_start
        start = time.monotonic()
        success, msg, *_ = run_worker(worker(inst, *args))
        assert not success and rejection in msg and time.monotonic() - start < 10, msg
        assert inst.write.call_args.args == (start_command,), inst.write.call_args

    print("_selftest_wait_available 全部通過")


def _selftest_fetch_completed():
    """保留既有 --selftest 入口，完成訊號斷言已併入啟停測試。"""
    _selftest_contract()
    _selftest_start_stop()
    _selftest_lifecycle()
    _selftest_markers()


def _selftest_fetch_alignment():
    """FetchThread 取樣管線的不變式檢查，執行方式：

        python3 BT2152_v3_pyqtgraph.py --selftest

    不變式：len(time_data) == len(v_data[ch]) == len(i_data[ch]) == len(temp_data)。
    一旦破壞，update_plot() 會永久丟 "X and Y arrays must be the same shape"，且無法恢復。
    """
    from io import StringIO
    from unittest import TestCase
    from unittest.mock import patch

    check = TestCase()
    assert _expected_total_points(5 * 24 * 60, 5) == 86400
    assert _expected_total_points(1, 7) == 9

    def make_thread(inst, channels, fetch_temp=True, expected_total_points=None, fetch_v=True, fetch_i=True):
        sink = StringIO()
        time_data, temp_data = deque(), deque()
        v_data = {i: deque() for i in range(1, 33)}
        i_data = {i: deque() for i in range(1, 33)}
        t = FetchThread(inst, channels, 5, fetch_v, fetch_i, fetch_temp,
                        csv.writer(sink), sink, threading.Lock(),
                        time_data, v_data, i_data, temp_data,
                        expected_total_points=expected_total_points)
        return t

    def check_invariant(t, expected_len):
        assert len(t.time_data) == expected_len, (len(t.time_data), expected_len)
        for ch in t.active_channels:
            assert len(t.v_data[ch]) == expected_len, (ch, len(t.v_data[ch]))
            assert len(t.i_data[ch]) == expected_len, (ch, len(t.i_data[ch]))
        if t.fetch_temp:
            assert len(t.temp_data) == expected_len, (len(t.temp_data), expected_len)

    class _TruncatingInst:
        """電壓 log 故意少回幾筆，模擬回應超過 8192 值上限而被截斷。"""
        def query(self, cmd):
            cmd = cmd.strip()
            if cmd in ("FETC:VOLT:LOG:POIN?", "FETC:CURR:LOG:POIN?"):
                return "3"
            if cmd.startswith("FETC:VOLT:LOG?"):
                return "3.7,3.7,3.7,3.7"          # 2 通道 × 3 點應為 6 筆，只回 4 筆
            if cmd.startswith("FETC:CURR:LOG?"):
                return ",".join(["1e-6"] * 6)
            if cmd == "FETC:TEMP:LOG:POIN?":
                return "3"
            if cmd.startswith("FETC:TEMP:LOG?"):
                return "25.0,25.0,25.0"
            return "0"

    # (1) 回應被截斷：整批丟棄，deque 與 offset 都不得被動到
    t = make_thread(_TruncatingInst(), [1, 2])
    try:
        t._fetch_once()
    except ValueError as e:
        assert "截斷" in str(e), e
    else:
        raise AssertionError("回應被截斷卻沒有拋例外")
    check_invariant(t, 0)
    assert t.current_offset == 0, t.current_offset
    assert t._needs_resync and not t.csv_file.getvalue()

    class _LaggingTempInst(_TruncatingInst):
        """溫度 log 落後電壓 log，是真機才會出現、模擬模式測不到的情境。"""
        def query(self, cmd):
            cmd = cmd.strip()
            if cmd.startswith("FETC:VOLT:LOG?"):
                return ",".join(["3.7"] * 6)      # 這次長度正確
            if cmd == "FETC:TEMP:LOG:POIN?":
                return "1"                        # 電壓有 3 點，溫度只有 1 點
            if cmd.startswith("FETC:TEMP:LOG?"):
                return "25.0"
            return super().query(cmd)

    # (2) 溫度落後：不足的點補 NaN，長度仍須一致
    t = make_thread(_LaggingTempInst(), [1, 2])
    lag_errors = []
    t.error_signal.connect(lag_errors.append)
    assert t._fetch_once() is True
    assert len(lag_errors) == 1 and "落後" in lag_errors[0], lag_errors
    t._fetch_once()                       # 已無新點，不得再發警告
    assert len(lag_errors) == 1, lag_errors
    check_invariant(t, 3)
    assert t.temp_data[0] == 25.0
    assert math.isnan(t.temp_data[1]) and math.isnan(t.temp_data[2])
    assert t.current_offset == 3

    # #11 未經真機驗證：假儀器 3 點已寫入後自行結束；None 仍等待新資料。
    for total in (3, None):
        t = make_thread(_LaggingTempInst(), [1, 2], expected_total_points=total)
        completed, fatals = [], []
        t.completed_signal.connect(lambda: completed.append(t.current_offset))
        t.fatal_signal.connect(fatals.append)
        t.start()
        try:
            if total is None:
                assert not t.wait(100), "未指定上限時不得自行結束"
            else:
                assert t.wait(2000), "達預期點數後應自行結束"
        finally:
            t.stop()
            assert t.wait(2000), "selftest 執行緒未結束"
        QApplication.processEvents()
        check_invariant(t, 3)
        assert t.current_offset == 3 and not fatals and not t._fatal_error
        assert completed == ([3] if total == 3 else []), completed

    # 每輪只新增 1 點：完成訊號須在 offset 恰等於 expected 時發出一次。
    # 同步 run 讓 slot 當下記錄 offset，避免 queued signal 掩蓋提早完成。
    class _IncrementingInst:
        def __init__(self):
            self.points = 0
            self.offsets = []

        def query(self, cmd):
            if cmd == "FETC:VOLT:LOG:POIN?":
                assert not completed, completed
                self.offsets.append(t.current_offset)
                self.points += 1
                assert self.points <= 3, "達預期點數後不得繼續查詢"
                return str(self.points)
            if cmd == "FETC:CURR:LOG:POIN?":
                return str(self.points)
            if cmd.startswith("FETC:VOLT:LOG?"):
                return "3.7,3.7"  # 2 通道 × 1 點
            if cmd.startswith("FETC:CURR:LOG?"):
                return "1e-6,1e-6"
            raise AssertionError(cmd)

    inst = _IncrementingInst()
    t = make_thread(inst, [1, 2], fetch_temp=False, expected_total_points=3)
    completed, fatals = [], []
    t.completed_signal.connect(lambda: completed.append(t.current_offset))
    t.fatal_signal.connect(fatals.append)
    t.run()
    assert completed == [3], completed  # expected-1 變異會在 offset=2 發出而失敗。
    assert inst.offsets == [0, 1, 2], inst.offsets
    assert t.current_offset == 3 and not t.is_running and not fatals
    check_invariant(t, 3)

    # 即使 POIN? 超出預期，上限仍為 3；達上限後連停止補抓也不得再 query。
    class _OverLimitInst(_LaggingTempInst):
        def query(self, cmd):
            if cmd in ("FETC:VOLT:LOG:POIN?", "FETC:CURR:LOG:POIN?"):
                return "8"
            return super().query(cmd)

    t = make_thread(_OverLimitInst(), [1, 2], expected_total_points=3)
    assert t._fetch_once() is True
    check_invariant(t, 3)
    class _NoQueryAfterLimit:
        def query(self, cmd):
            raise AssertionError("達預期點數後不得再查詢")
    t.inst = _NoQueryAfterLimit()
    t._needs_resync = True
    assert t._fetch_once() is False
    assert t.current_offset == 3

    # (3) 分批上限：一次請求的值不得超過 8192
    requested = []

    class _BigBacklogInst(_TruncatingInst):
        def query(self, cmd):
            cmd = cmd.strip()
            if cmd in ("FETC:VOLT:LOG:POIN?", "FETC:CURR:LOG:POIN?"):
                return "100000"                   # 大量積欠點數
            if cmd.startswith("FETC:VOLT:LOG?") or cmd.startswith("FETC:CURR:LOG?"):
                n = int(cmd.split()[1].rstrip(","))
                requested.append(n)
                value = "3.7" if "VOLT" in cmd else "1e-6"
                return ",".join([value] * (n * 32))
            if cmd == "FETC:TEMP:LOG:POIN?":
                return "0"
            return super().query(cmd)

    t = make_thread(_BigBacklogInst(), list(range(1, 33)))
    assert t._fetch_once() is True
    assert requested and all(n * 32 <= MAX_ASCII_VALUES for n in requested), requested
    assert requested[0] == MAX_ASCII_VALUES // 32, requested[0]
    check_invariant(t, requested[0])

    # (4) 模擬儀器正常路徑
    mock = MockInstrument()
    mock.write("INIT:TEST:MATC 60, 4.3, 2.5, 1.0, 5, 0.0001, 0.01, (@1,2)")
    time.sleep(5.0 / MOCK_TIME_SPEEDUP + 0.3)
    t = make_thread(mock, [1, 2])
    assert t._fetch_once() is True
    check_invariant(t, t.current_offset)
    assert t.current_offset > 0

    # (5) CSV 在部分寫入或 flush 時失敗：立即 fatal，不得再次查詢／寫入同批。
    class _FailingSink:
        def __init__(self, exc_type, fail_flush):
            self.calls = 0
            self.exc_type = exc_type
            self.fail_flush = fail_flush

        def writerow(self, row):
            self.calls += 1
            if not self.fail_flush and self.calls == 2:
                raise self.exc_type("selftest CSV 寫入失敗")

        def flush(self):
            if self.fail_flush:
                raise self.exc_type("selftest CSV flush 失敗")

    for exc_type in (OSError, ValueError):
        for fail_flush in (False, True):
            t = make_thread(_LaggingTempInst(), [1, 2], expected_total_points=3)
            sink = _FailingSink(exc_type, fail_flush)
            t.csv_writer = t.csv_file = sink
            fatals, errors, completed = [], [], []
            t.fatal_signal.connect(fatals.append)
            t.error_signal.connect(errors.append)
            t.completed_signal.connect(lambda: completed.append(True))
            t.run()
            assert len(fatals) == 1 and "CSV" in fatals[0], fatals
            assert not errors and not completed, (errors, completed)
            assert t._fatal_error and t._csv_error and not t.is_running
            check_invariant(t, 0)
            assert t.current_offset == 0
            calls = sink.calls
            class _NoQueryInst:
                def query(self, cmd):
                    raise AssertionError("CSV fatal 後不得重抓")
            t.inst = _NoQueryInst()
            t._needs_resync = True
            assert t._fetch_once() is False
            assert t._fetch_once(allow_comm_fatal=True) is False
            assert sink.calls == calls
            check_invariant(t, 0)

    # (6) 溫度點數／資料查詢失敗只警告，電壓／電流繼續且不觸發 fatal。
    class _FailingTempInst(_LaggingTempInst):
        def __init__(self, fail_points):
            self.fail_points = fail_points

        def query(self, cmd):
            failing_cmd = "FETC:TEMP:LOG:POIN?" if self.fail_points else "FETC:TEMP:LOG?"
            if cmd.startswith(failing_cmd):
                raise OSError("selftest 溫度查詢失敗")
            return super().query(cmd)

    for fail_points in (True, False):
        t = make_thread(_FailingTempInst(fail_points), [1, 2])
        errors, fatals = [], []
        t.error_signal.connect(errors.append)
        t.fatal_signal.connect(fatals.append)
        assert t._fetch_once() is True
        check_invariant(t, 3)
        assert all(math.isnan(v) for v in t.temp_data)
        assert len(errors) == 1 and not fatals
        assert t._temp_error_streak == 1 and t._error_streak == 0
        assert t.current_offset == 3 and not t._fatal_error
        assert t._needs_resync

    class _LogInst:
        """單通道，逾時後所有查詢都會拿到遲到回應，直到重建 session。"""
        def __init__(self, points=3):
            self.points = dict.fromkeys(("VOLT", "CURR", "TEMP"), points)
            self.replies = {}
            self.late = None
            self.calls = []

        def resync(self):
            self.calls.append("resync")
            self.late = None

        def query(self, cmd):
            self.calls.append(cmd)
            if self.late is not None:
                return self.late
            kind = cmd.split(":")[1]
            if cmd.endswith(":POIN?"):
                return str(self.points[kind])
            count, offset = map(int, cmd.split("?")[1].split(",")[:2])
            pattern = {"VOLT": "3.{:06d}", "CURR": "{}e-6", "TEMP": "{}.25"}[kind]
            data = ",".join(pattern.format(i) for i in range(offset + 1, offset + count + 1))
            reply = self.replies.get(kind, data)
            if isinstance(reply, Exception):
                self.late = data
                raise reply
            return reply

    def csv_rows(t):
        return list(csv.reader(StringIO(t.csv_file.getvalue())))

    # (7) 非零 offset 電壓逾時：正常輪詢及手動停止補抓均先重建，再原位重讀。
    for manual in (False, True):
        inst = _LogInst(1)
        t = make_thread(inst, [1])
        assert t._fetch_once()
        first_csv = t.csv_file.getvalue()
        inst.points.update(VOLT=3, CURR=3, TEMP=3)
        inst.replies["VOLT"] = TimeoutError("電壓逾時")
        with check.assertRaises(TimeoutError):
            t._fetch_once()
        check_invariant(t, 1)
        assert t._needs_resync and t.current_offset == 1 and t.csv_file.getvalue() == first_csv
        assert inst.late == "3.000002,3.000003"
        assert inst.calls[-1] == "FETC:VOLT:LOG? 2, 1, (@1)"
        inst.replies.clear()
        inst.calls.clear()
        if manual:
            t._fatal_error = True
            t.stop()
            assert not t._fetch_once() and not inst.calls
        assert t._fetch_once(allow_comm_fatal=manual)
        assert inst.calls[:4] == ["resync", "FETC:VOLT:LOG:POIN?", "FETC:CURR:LOG:POIN?",
                                  "FETC:VOLT:LOG? 2, 1, (@1)"], inst.calls
        assert t.current_offset == 3 and not t._needs_resync and t._fatal_error == manual
        assert list(t.time_data) == [5, 10, 15]
        assert list(t.v_data[1]) == [3.000001, 3.000002, 3.000003]
        assert list(t.i_data[1]) == [1, 2, 3] and list(t.temp_data) == [1.25, 2.25, 3.25]
        assert csv_rows(t) == [["5.0", "3.000001", "1.000", "1.25"],
                               ["10.0", "3.000002", "2.000", "2.25"],
                               ["15.0", "3.000003", "3.000", "3.25"]]

    # (8) 僅查勾選的 log，兩者取小值；任一倒退均不能視為「尚無新點」。
    for fetch_v, fetch_i, nv, ni, expected in ((True, False, 3, 0, 3), (False, True, 0, 2, 2),
                                               (True, True, 3, 2, 2), (True, True, 1, 3, 1)):
        inst = _LogInst()
        inst.points.update(VOLT=nv, CURR=ni)
        t = make_thread(inst, [1], fetch_temp=False, fetch_v=fetch_v, fetch_i=fetch_i)
        assert t._fetch_once() and t.current_offset == expected
        assert len(t.v_data[1]) == (expected if fetch_v else 0)
        assert len(t.i_data[1]) == (expected if fetch_i else 0)
        assert all(("VOLT" in cmd and fetch_v) or ("CURR" in cmd and fetch_i) for cmd in inst.calls)
        inst.points["VOLT" if nv == expected else "CURR"] = expected - 1
        with check.assertRaisesRegex(ValueError, "儀器 log 點數倒退"):
            t._fetch_once()
        assert t.current_offset == expected and len(csv_rows(t)) == expected

    # (9) 電流回應混入電壓或無法解析：不可提交，重讀正常才寫入。
    for reply in ("1e-6,3.7,3e-6", "1e-6,?,3e-6"):
        inst = _LogInst()
        inst.replies["CURR"] = reply
        t = make_thread(inst, [1])
        with check.assertRaises(ValueError):
            t._fetch_once()
        check_invariant(t, 0)
        assert t.current_offset == 0 and t._needs_resync and not csv_rows(t)
        inst.replies.clear()
        assert t._fetch_once() and inst.calls.count("resync") == 1
        assert list(t.i_data[1]) == [1, 2, 3]

    # 重讀仍異常只捨棄該值。正負邊界有效，非有限值（尤其 +inf）不可當作 sentinel。
    for kind, reply, col, limits in (("VOLT", "-6,6.1,6", 1, (-6, 6)),
                                     ("CURR", "-.015,-.016,.015", 2, (-15000, 15000)),
                                     ("TEMP", "-100,201,200", 3, (-100, 200)),
                                     ("VOLT", "3,nan,4", 1, (3, 4)),
                                     ("TEMP", "23,inf,24", 3, (23, 24))):
        inst = _LogInst()
        inst.replies[kind] = reply
        t = make_thread(inst, [1])
        errors, recovered = [], []
        t.error_signal.connect(errors.append)
        t.recovered_signal.connect(lambda: recovered.append(t.current_offset))
        with check.assertRaisesRegex(ValueError, "超範圍"):
            t._fetch_once()
        check_invariant(t, 0)
        assert t.current_offset == 0 and t._needs_resync and not csv_rows(t)
        assert t._fetch_once() and inst.calls.count("resync") == 1
        check_invariant(t, 3)
        data = (t.v_data[1], t.i_data[1], t.temp_data)[col - 1]
        assert (data[0], data[2]) == limits and math.isnan(data[1])
        assert csv_rows(t)[1][col] == "" and sum(row.count("") for row in csv_rows(t)) == 1
        assert len(errors) == 1 and "NaN" in errors[0] and not recovered
        inst.replies.clear()
        inst.points.update(VOLT=4, CURR=4, TEMP=4)
        assert t._fetch_once() and recovered == [4] and not t._fatal_error

    inst = _LogInst(1)
    inst.replies = dict.fromkeys(inst.points, "9.91E37")
    t = make_thread(inst, [1])
    assert t._fetch_once() and not t._needs_resync
    assert all(math.isnan(d[0]) for d in (t.v_data[1], t.i_data[1], t.temp_data))
    assert csv_rows(t) == [["5.0", "", "", ""]]

    # (10) 溫度實際回應不足、多筆或逾時。後兩種不能再使用原 session。
    for reply, short in (("25,26", True), ("25,26,27,28", False), (TimeoutError(), False)):
        inst = _LogInst()
        inst.replies["TEMP"] = reply
        t = make_thread(inst, [1])
        errors, recovered = [], []
        t.error_signal.connect(errors.append)
        t.recovered_signal.connect(lambda: recovered.append(t.current_offset))
        assert t._fetch_once() and t.current_offset == 3 and len(errors) == 1
        check_invariant(t, 3)
        assert list(t.v_data[1]) == [3.000001, 3.000002, 3.000003] and list(t.i_data[1]) == [1, 2, 3]
        assert [r[-1] for r in csv_rows(t)] == (["25.00", "26.00", ""] if short else [""] * 3)
        if short:
            assert list(t.temp_data)[:2] == [25, 26] and "落後" in errors[0]
        assert all(math.isnan(x) for x in list(t.temp_data)[2 if short else 0:])
        assert t._needs_resync == (not short)
        inst.calls.clear()
        assert not t._fetch_once() and not recovered
        assert (inst.calls[0] == "resync") == (not short)

    inst = _LogInst()
    inst.replies["TEMP"] = TimeoutError("溫度逾時")
    t = make_thread(inst, [1])
    warnings, recovered = [], []
    t.error_signal.connect(lambda _: warnings.append(t.current_offset))
    t.recovered_signal.connect(lambda: recovered.append(t.current_offset))
    for n in range(1, 253):
        if n == 251:
            inst.replies["TEMP"] = "25.25"
        inst.points.update(VOLT=n, CURR=n, TEMP=n)
        assert t._fetch_once()
    check_invariant(t, 252)
    assert warnings == [1, 100, 200] and recovered == [251], (warnings, recovered)
    assert inst.calls.count("resync") == 250 and t._temp_error_streak == 0

    # (11) 每次重建都成功，但查詢仍持續失敗，須受原本的連續錯誤上限約束。
    inst = _LogInst()
    inst.replies["VOLT"] = TimeoutError()
    t = make_thread(inst, [1])
    fatals = []
    t.fatal_signal.connect(fatals.append)
    with patch.object(t._stop_event, "wait", return_value=False):
        t.run()
    assert t._error_streak == MAX_ERROR_STREAK and len(fatals) == 1
    assert inst.calls.count("resync") == MAX_ERROR_STREAK - 1 and not csv_rows(t)

    # (12) 用虛擬時鐘跑真正的 run 迴圈，重建連線不消耗一般查詢的連續失敗額度。
    for outage in (60, 610, "序號不符"):
        inst = _LogInst(12)
        inst.replies["VOLT"] = TimeoutError()
        t = make_thread(inst, [1], expected_total_points=12)
        fatals, recovered, attempts = [], [], []
        t.fatal_signal.connect(fatals.append)
        t.recovered_signal.connect(lambda: recovered.append(t.current_offset))
        now = 0
        original_resync = inst.resync

        def advance(seconds):
            nonlocal now
            now += seconds
            assert now < 700, "重同步未依時限停止"

        def reconnect():
            attempts.append(now)
            if outage == "序號不符":
                raise _IdentityMismatch(outage)
            if now - attempts[0] < outage:
                raise OSError("斷線")
            inst.replies.clear()
            original_resync()

        with patch.object(time, "monotonic", lambda: now), patch.object(t._stop_event, "wait", advance), \
                patch.object(inst, "resync", reconnect):
            t.run()
        elapsed = [a - attempts[0] for a in attempts]
        if outage == 60:
            assert elapsed == list(range(0, 61, 10)) and recovered == [12] and not fatals
            check_invariant(t, 12)
            assert [float(row[0]) for row in csv_rows(t)] == list(range(5, 61, 5))
        else:
            assert t._fatal_error and len(fatals) == 1 and not recovered and t._error_streak == 1
            assert t._needs_resync and t.current_offset == 0 and not csv_rows(t)
            if outage == "序號不符":
                assert elapsed == [0] and "序號不符" in fatals[0]
            else:
                assert elapsed == list(range(0, 601, 10)) and "600" in fatals[0]

    print("_selftest_fetch_alignment 全部通過")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _app = QApplication(sys.argv)     # QThread 物件需要 QApplication
        _selftest_wire_res()
        _selftest_wait_available()
        _selftest_fetch_completed()
        _selftest_fetch_alignment()
        sys.exit(0)

    _setup_logging()
    app = QApplication(sys.argv)
    window = BT2152App()
    window.show()
    sys.exit(app.exec_())
