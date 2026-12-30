# BT2152-GUI Handoff

## 這是什麼

Keysight BT2152A/B 電池阻抗/漏電流測試儀控制程式（PyQt5 + pyvisa）。流程：OCV 偵測 → In Situ 校準 → 開始長時間記錄測試，即時繪圖 + 寫 CSV。

已有 git。三支獨立檔案（非 import 關係），複製疊代出來的三個階段：

| 檔案 | 繪圖引擎 | 狀態 |
|---|---|---|
| `BT2152.py` | matplotlib | 最初版本 |
| `BT2152_v2.py` | matplotlib | v1 + 可收合通道列表 + 英文化 |
| `BT2152_v3_pyqtgraph.py` | pyqtgraph | **主力開發版，只改這支**，除非明確要求同步 v1/v2 |

參考：`BT2152B-GUIDE.pdf`（原廠 SCPI 指令手冊）、`SCPI參考字典.md`（手冊的指令摘要，標了哪些是 v3 實際有用到的）。

其他檔案：`probe_bt2152.py`（唯讀連線探測，見「驗證方式」第 4 層）、`優化任務清單.md`（code review 發現清單與修正記錄）。

## 執行

雙擊 `啟動BT2152.command`（cd 到專案目錄 → `conda activate base` → 跑 v3）。base env 已有 PyQt5/pyqtgraph/pyvisa/numpy，沒另建 env。

或手動：`python3 BT2152_v3_pyqtgraph.py`，勾「模擬模式」用 `MockInstrument` 假資料跑，不需接真儀器。

## v3 架構

> **Phase 0 架構更新（以下新行為均未經真機驗證）**：

- **唯一真機 session 包裝 `VisaLink`**（未經真機驗證）：`BT2152App.inst` 與 `FetchThread` 共用同一個 `VisaLink` 實例，避免任一方重建連線後另一方持有失效 handle。底層 `_raw.query(cmd)` 拋例外即設實例旗標 `suspect=True` 並原樣重拋（已關閉檢查在 `try` 外不設旗標；後續查詢、寫入或關閉皆不清，僅於 `_open()` 通過 `*IDN?` 與序號核對並指派新 session 後清除；開啟失敗保留，重建後讀錯佇列逾時仍會再標）。逾時或斷線時呼叫 `resync()` 關閉舊 session、重開新 session、以 `*IDN?` 確認同步並核對序號（`_idn_serial()`）；序號不符拋 `_IdentityMismatch` 且不對新機送任何寫入指令；重建後設 `rebuilt=True` 使導線校準失效，並以 `_drain_errors()` 讀空錯誤佇列。**嚴禁呼叫 `raw.clear()`**（手冊 L1682–1693：Device Clear 會中止進行中的量測）與 `*CLS`（僅清介面佇列、會抹掉診斷證據）。`MockInstrument` 提供同介面（`is_sim=True`、`address="模擬"`、`idn`、`rebuilt`、`suspect`、`resync()` 同步清 `suspect`），全檔以 `inst.is_sim` 判斷模擬模式。
- **共用 SCPI 守門 helper**（未經真機驗證）：`_drain_errors()`（上限 64 筆，涵蓋 20 筆介面佇列＋全域佇列，寫入日誌）、`_is_measuring()`（`STAT:OPER:COND?` bit 4）、`_wait_not_measuring()`、`_ensure_idle()`（所有 `INIT`/`CAL` 前呼叫，儀器忙碌時拋 `_StartRejected`，不自動中止非本程式啟動的測試）。
- **單一按鈕／狀態列推導 `_refresh_controls()` 與 `_refresh_status()`**（未經真機驗證）：
  - `btn_detect`、`btn_cal`、`btn_start`、`btn_stop`、`btn_search`、`chk_sim_mode`、`io_addr_input` 七個元件的啟用狀態僅由 `_refresh_controls()` 依 `_closing`、`_io_busy`、`_worker`、`_test_active`、`_inst_unconfirmed`、`_target_dirty`、`_cal_ok()`（`_cal_valid and inst is not None and not inst.rebuilt`）與 `active_channels` 統一推導。
  - `lbl_conn_status` 僅由 `_refresh_status()` 依固定優先序推導（`_closing` > `_inst_unconfirmed` > `_fetch_dead` > `_data_gap` > `_io_busy` > `_target_dirty` > 未連線 > 匹配中 > 測試記錄中 > 已連線）。
  - 新增常駐識別標籤 `lbl_identity`，直接取自 `self.inst`（`真機｜位址｜型號 SN 序號`／`模擬｜…`／`未連線`），不取自輸入框。連線後變更模式或位址即觸發 `_on_target_changed()` 設 `_target_dirty=True` 並撤銷校準，改回原值亦不自動恢復。
- **關窗狀態機 `closeEvent()` → `_continue_close()`**（未經真機驗證）：非同步關窗，由 `closeEvent`、`_on_io_done`、`_on_worker_done` 共同推進；不留無參數阻塞 `wait()`。
  - 設 `_closing=True` 並啟動 30 秒 `_close_timer`（`_on_close_timeout` 處理尚未結束的 `_worker`，如 VISA 搜尋或逾時未退出的輪詢執行緒；逾時只取消關窗，worker 未退前仍鎖住入口，回收後非量測作業恢復可操作，已送出 `INIT`/`CAL` 者保留中斷權待手動中斷或再次確認關窗）。
  - 閒置關窗直接 `_finish_close()`（`inst.close()`＋`_force_close=True`），**不送 `ABORt`**。
  - OCV／校準中關窗：確認後停止 `_PollingThread`，僅於已送出 `INIT`/`CAL`（`worker.issued` 為真）且已取消時於 `_on_worker_done` 設 `_test_active=True`——正常關窗由 `_continue_close()` 自動走 `stop_test()` 送 `ABORt` 確認停機，若 30 秒逾時已取消關窗則留待手動中斷（不自動送 `ABORt`）；守門階段或送出前取消關窗不送 `ABORt`。
  - 測試中關窗：走 `stop_test(on_done=_on_close_stopped)`。
  - `_inst_unconfirmed` 時顯示三選一對話框（重試中斷／強制關閉／取消）；重試中斷以 `stop_test(manual=False, allow_rebuild=True, on_done=_on_close_stopped)` 執行（不補抓資料，先 `resync()` 核對序號再 `ABORt`）。
- **Thread**：
  - `_PollingThread`（`OcvThread` 與 `InSituThread` 基底，未經真機驗證）：啟動前跑 `_ensure_idle()`；`_wait_available()` 輪詢期間每 5 秒讀 `SYST:ERR?` 快速失敗。`OcvThread` 先查 `SYST:LIC:CAT?` 決定通道數（1–32），入選條件 `min_ocv <= v <= TEST_OVP_V`（4.3 V），sentinel／非有限值轉 `NaN`；`InSituThread` 送 `CONF:INS:CURR` 後立即讀錯，`_validate_wire_res` 失敗時附加 `SYST:ERR?`。
  - `FetchThread`（未經真機驗證）：輪詢間隔見 `_poll_sleep_seconds`；所有查詢經 `_query()`，任一例外設 `_needs_resync=True`，下一輪（含停止補抓）先 `inst.resync()` 再以原 `current_offset` 重讀；支援只勾電壓／只勾電流／雙勾取小值；點數倒退拋例外；數值範圍檢查（`|V|<=6V`、`|I|<=15mA`、`T in [-100,200]`），首次超範圍整批拒收重同步，重同步後同 offset 仍超範圍則該點寫 NaN 並警告；溫度短批補 NaN、多筆整批作廢並重同步、查詢例外不中斷電壓電流提交；重同步失敗每 10 秒重試、連續 600 秒才 fatal，`_IdentityMismatch` 立即 fatal；恢復正常後發 `recovered_signal`；CSV 電壓改 `.6f`。
  - `_IoTask`（`_run_io` 背景執行連線／`INIT`／停止）與 `ResourceSearchThread`（與 OCV／校準共用 `self._worker` 與 `_on_worker_done` 回收，未經真機驗證）。
- **主視窗** `BT2152App`：`setup_ui()` 建 UI（表格設 `NoEditTriggers` 不影響勾選與雙擊改色），`update_plot()` 是繪圖核心（結構性重建 vs 增量 setData 兩條路徑）。
- **啟停與計時**（未經真機驗證）：`start_test()` 先開 CSV 並寫表頭成功才設 `_test_active=True` 與送 `INIT:TEST:MATC`，失敗不動舊圖表與標記線、不送 `ABORt`；`INIT` 回 `-213` 或非量測錯誤僅本機清理；總紀錄時間由收到第一筆資料起算（匹配期間顯示「匹配中 mm:ss」，超 900 秒警告不自停）；`stop_test(manual, on_done, allow_rebuild)` 補抓總時限 30 秒，普通停止（`allow_rebuild=False`）於 `_abort_inst` 先送 `ABORt`，若 `inst.suspect` 或 `fetch_thread._needs_resync` 任一為真則先 `inst.resync()`（清兩旗）再確認 Measuring 歸零並讀錯，`on_done(stopped, data_ok)` 區分「測試完成」與「儀器已停止但資料可能不完整」；擷取 fatal 後保留計時期限但不自動 `ABORt`。
- `self.data_lock` 保護 `time_data/v_data/i_data/temp_data`（`deque(maxlen=1000)`）跨執行緒存取。
- 圖A(電壓/電流) 與圖B(溫度) X軸用 `sigRangeChangedManually` 手動同步，不用 `setXLink()`（兩圖繪圖區寬度不同，幾何換算會跑掉）。

## 功能清單（v3限定）

1. 總紀錄時間 + 自動停止：`self.duration_input`（`HH:MM:SS`），`start_test()` 解析存 `self.test_duration`，格式錯誤跳警告。`QTimer` 1秒tick更新進度條，時間到自動 `stop_test()`。以真實經過秒數為準，跟 `MOCK_TIME_SPEEDUP` 無關。
2. 通道「顯示於圖表」勾選欄（表格第6欄）+ 全選/全不選按鈕。`self.channel_display: dict[int, bool]`。只影響繪圖，不影響 CSV（CSV仍依 `active_channels` 全寫）。
3. 電壓/電流線條樣式（實線/虛線、寬度1-6px）下拉+spinbox，`_pen_from(combo, spin, color)` 產生 pen。
4. 標記線資訊改用 `pg.TextItem`（`self.marker_info_item`）錨在圖A右上角，跟隨縮放/平移（`_reposition_marker_info()`）。只列已啟用且勾選顯示的通道。
5. 標記線上限 3→2（`MARKER_COLORS` 2色）；新釘標記取第一個未被佔用的顏色避免碰撞，NaN 值顯示 `N/A` 不帶單位（Phase 0，未經真機驗證）。

> `plot_item_a.clear()`（結構性重建）會清掉 marker_info_item / 游標線 / 標記線，重建分支要重新建立，邏輯已抽成 `self._create_overlay_items()`（setup_ui 初始建立與重建分支共用）。加新疊加物件優先放進這個方法。

## Dark Mode

寫死深色主題，無亮/暗切換（YAGNI，目前用不到）。`DARK_QSS` 套在 `__init__`；四個動作按鈕用 inline QSS 模板保留語意色；pyqtgraph 背景/格線/游標線/marker顏色都跟著改；`channel_colors` 用 `pg.intColor(hues=32, minValue=180, sat=220)` 拉高亮度避免深色背景下看不清；表格斑馬紋。

若要做可切換亮/暗：需另維護一套淺色 QSS + pyqtgraph 設定，且切換時要重繪，目前沒預留機制。

## Bug fix：左側通道列表收合後找不到、無法復原

**根因**：`toggle_table_panel()` 收合時把 splitter 左側寬度設 0，但收合按鈕本身就在被壓縮到 0 的那個面板裡，跟著消失。

**修法**：收合時改設非0保留寬度，隱藏「通道列表」標籤與全選/全不選按鈕，只留收合/展開按鈕可見；`bottom_layout.setChildrenCollapsible(False)` 同時擋掉手動拖曳分隔線拖到0的同類問題。

v1/v2 沒有這個收合功能，不受影響、未同步修。

## 已知限制

- `FetchThread` 輪詢最快 4 秒（UI interval 最小值 5 秒換算）。Phase 0 起總紀錄時間於收到首筆資料後才開始倒數（匹配期間不計入，未經真機驗證）。
- 標記資訊 overlay 沒有滾動/裁切，同時顯示通道太多（如30+）文字方塊會很長蓋住圖表。因應：引導使用者取消勾選不需要的通道。
- v1/v2 沒有 v3 新增的任何功能、精簡、Dark Mode、收合bugfix 與 Phase 0 重構，三檔案功能集不同步。
- 以下 SCPI 功能有意不做（YAGNI，等有實際需求再接）：`CONF:TEST:WIRE:RESistance` 未送，range 推測為預設 5Ω，待真機以 `CONF:TEST:WIRE:RES?` 確認，>5Ω 的場合無法切到 10/20Ω；`STATus:ALARm:*` 與 `OUTPut:PROTection:CLEar` 未使用，OVP/UVP/OCP 保護事件依手冊第 1234 行**只能送 `OUTPut:PROTection:CLEar` 清除，前面板無法清除**（本 GUI 尚未提供清除入口）；`INIT:TEST:MATC` 的保護參數只抽成常數，沒有 GUI 入口。

## 驗證方式

無正式測試套件，不引入 pytest。四層，由快到慢：

**1. 語法**

```bash
/opt/anaconda3/bin/python3 -m py_compile BT2152_v3_pyqtgraph.py probe_bt2152.py
```

**2. 內建自我檢查（留在專案內，唯一常駐的測試，共 7 組，離線假儀器驗證、未經真機驗證）**

```bash
QT_QPA_PLATFORM=offscreen /opt/anaconda3/bin/python3 BT2152_v3_pyqtgraph.py --selftest
```

`--selftest` 依序執行 `_selftest_wire_res`、`_selftest_wait_available`、`_selftest_fetch_completed`（內含 `_selftest_contract`、`_selftest_start_stop`、`_selftest_lifecycle`、`_selftest_markers`）與 `_selftest_fetch_alignment`，搭配共用 helper `_mock_gui()`（為所有狀態欄位填入明確初值，防止裸 `Mock()` 的 truthy 屬性造成守門測試假通過）：

| # | 自檢函式 | 涵蓋重點 |
|---|---|---|
| 1 | `_selftest_wire_res` | 導線電阻驗值（筆數、科學記號、sentinel、0.001–5Ω 邊界）、`CONF:INS:CURR` 出錯不送 `CAL`、驗值失敗附 `SYST:ERR?`、SAVE 前後錯誤處理 |
| 2 | `_selftest_wait_available` | `_PollingThread` settle/輪詢/取消、指令被拒每 5 秒讀錯快速失敗（<10s）、OCV 授權 4/16/32 通道與 4.3V 上限/sentinel 排除、儀器忙碌時不送 `INIT`/`CAL` |
| 3 | `_selftest_contract` | `VisaLink` 共用、`suspect` 旗標生命週期（查詢例外設旗與原樣重拋、黏著、失敗重開保留、成功重開清除、讀錯逾時再標）與 `resync()` 序號核對（0 次 `clear()`）、`_drain_errors`、`_ensure_idle`、`MockInstrument`（含未知查詢拋 `ValueError` 與 `suspect`）、`_refresh_controls` 完整真值表 |
| 4 | `_selftest_start_stop` | CSV 失敗不動圖表且 0 次 `ABORt`、`-213`/`-221`/`-222` 處理、殘留錯誤不送 `*CLS`、`ABORt` 後 Measuring 未歸零鎖定、普通停止 `inst.suspect`／`fetch_thread._needs_resync` 重同步順序（含無 `fetch_thread` 單獨 `suspect` 確認停機、重建失敗不查 `STAT`、乾淨 session 零重建）、重試序號不符鎖定、匹配延遲不計入總時長、補抓逾時/關檔失敗不顯示「測試完成」、fatal 期限提示一次、恢復後狀態列回綠 |
| 5 | `_selftest_lifecycle` | 連線/OCV/校準回呼與關窗狀態機（閒置關窗 0 次 `ABORt`、測試/OCV/校準中關窗、OCV/校準他機忙碌守門與空閒送出前取消、已送出 `INIT`/`CAL` 關窗逾時後保留中斷權與手動中斷解鎖、關窗期間五入口封鎖、INIT 期間關窗、未確認三選一與重試不補抓、搜尋逾時 30 秒恢復、變更目標使校準失效、搜尋位址不變保留校準） |
| 6 | `_selftest_markers` | 標記線顏色取未使用色避免碰撞（釘 A/B 刪 A 再釘 C）、NaN 顯示 `N/A` 且不含 `nan` |
| 7 | `_selftest_fetch_alignment` | `FetchThread` 陣列對齊不變式（`len(time_data) == len(v_data[ch]) == len(i_data[ch]) == len(temp_data)`）、逾時隔離與遲到回應 `resync()` 重讀、只勾電流/雙勾取小值、點數倒退、數值範圍驗證與持續超範圍單點 NaN、溫度短批/多筆/逾時與錯誤節流（第 1 次與每 100 次）、斷線 60 秒追平與 600 秒 fatal、序號不符立即 fatal、`recovered_signal`、CSV 電壓 `.6f` |

**3. 模擬模式 headless smoke test 與 probe 假儀器檢查**

`QT_QPA_PLATFORM=offscreen` + 勾模擬模式，monkeypatch `QMessageBox`，跑 OCV → In Situ → 開始測試 → 停止 → CSV 路徑不可寫（不動圖表且不送 `ABORt`）→ 閒置關窗（不送 `ABORt`）全流程並可並行 5 份驗證執行緒時序；另以假 `pyvisa` 驗證 `probe_bt2152.py` 預設唯讀、`--drain-errors` 與查詢失敗立即中止。腳本放系統暫存目錄，不留在專案內。

`MockInstrument` 讓 `FETC:VOLT:LOG:POIN?` 與 `FETC:TEMP:LOG:POIN?` 回同一個值、每次 `_start_ocv()` 都重設 `_ocv_ready_at`，所以**溫度落後**與**overlapped command 殘留狀態**模擬模式測不到——要驗那兩項須靠第 2 層假儀器或第 4 層真機。

**4. 真機驗證（以下 Phase 0 新行為與假設全部未經真機驗證）**

建議順序：`probe_bt2152.py`（唯讀）→ 測試用電芯的 OCV → 校準 → 10 分鐘短測 → 斷網恢復。

先跑唯讀探測（Phase 0 更新，未經真機驗證）：

```bash
python3 probe_bt2152.py --list                  # 只列 VISA 資源
python3 probe_bt2152.py                         # 用內建預設位址（完全唯讀）
python3 probe_bt2152.py --addr TCPIP0::169.254.4.61::inst0::INSTR
python3 probe_bt2152.py --drain-errors          # 讀出並清除錯誤佇列（上限 64 筆，會改變儀器狀態）
```

**預設完全唯讀**：不送 `INIT` / `CAL` / `ABORt` / 設定指令，也不送 `SYST:ERR?`，接著正在跑的測試不會被打斷；改由探測前後各讀一次 `STAT:OPER:COND?`（bit 13 GlobalError）回報是否有未讀錯誤，並提示可加 `--drain-errors`。四條 Alarm 查詢已更正為 `STAT:ALAR:COND*`（修正手冊標題排版錯字 `CONDiton`）。任一查詢拋例外立即中止並回傳退出碼 `3`（`0` 成功、`1` 連線失敗、`3` 查詢失敗），避免逾時不同步後讀到假值。會清暫存器的 `STAT:*:EVENt?` / `*ESR?` 與會中斷量測的 `*TST?` 刻意排除。

**需真機確認的假設清單（離線無法驗證，Phase 0 全項未經真機驗證）**：

1. `STAT:OPER:COND?` bit 4（Measuring）在匹配階段、OCV、自然結束後、`ABORt` 後的實際變化與延遲；`IDLE_GRACE_S=3`、停機確認時限 5 秒為推定值。
2. 匹配階段查 `POIN?` 會回 0，還是回 `220`／`270` 錯誤或逾時（若逾時，會被當成通訊失敗而反覆重同步）。
3. 重建 TCPIP session（`VisaLink.resync()`）不影響進行中的量測；遲到回應是否會跨 session 出現。
4. `SYST:LIC:CAT?` 的實際回傳格式（如 `032`、`"032"`、`+32`）。
5. 外部感測器未接等背景錯誤（230、231）是否會在 OCV／校準期間進入佇列，造成每 5 秒 `SYST:ERR?` 檢查誤判失敗。
6. 首點時間是 `t=0` 還是 `t=interval`；儀器自停後 `POIN?` 的實際值。
7. `ABORt` 後 log 是否仍可讀（若可，日後可評估改成先停機再補抓）。

接著用 GUI 跑實機檢查（未經真機驗證）：

| 檢查 | 怎麼做 | 預期 |
|---|---|---|
| 溫度落後 | 勾「外部溫度」跑 10 分鐘以上 | 圖 B 不噴 shape mismatch；CSV 的 `Temp_C` 可能有空格但列數不變 |
| 斷網恢復 | 32 通道 + interval 5s，測試中途拔網路線約 1–3 分鐘再接回 | 狀態列黃燈並每 10 秒嘗試 `resync()`（上限 600 秒才 fatal，fatal 時不自動送 `ABORt`），接回後核對序號、狀態列回綠並自動追平，CSV 時間欄連續不錯位 |
| 殘留狀態 | 連按兩次「OCV 偵測」 | 第二次的電壓值與第一次不同（不是上一輪的快取） |
| 測試時長 | 設 `24:00:00` 開始後查 `INIT:TEST:MATC? (@1)` | `<time>` 回 1440，不是 720；匹配階段顯示「匹配中 mm:ss」，首筆資料到達後才起算總時長 |

斷網恢復測試可能影響進行中的量測，正式樣品上請跳過或另接測試用電芯。

## Code review 修正記錄

2026-09-19 對 v3 做過一次完整 review，13 項發現全部修掉，分三波套用。發現清單、每項的觸發情境與任務邊界在 `優化任務清單.md`。

改動集中在四處，之後動到這些地方要特別小心：

- `FetchThread`：`run()` 拆成 `_fetch_once()` + `_fetch_log()`，**長度驗證一律在寫入 deque 之前**，不符就整批丟棄且不推進 `current_offset`；**CSV 先整批寫入並 flush 成功，才 append 進 deque**（2026-11-09 起）。溫度以 `current_offset` 為單一時間軸基準（`temp_offset` 已移除），缺值補 NaN。單批上限 `8192 // 通道數`。
- `_PollingThread`：`OcvThread` / `InSituThread` 的共同基底，`_wait_available()` 帶取消旗標與逾時，進等待迴圈前先等 `AVAI?` 歸零（沒用 `*OPC?`，理由寫在 docstring）。
- `start_test()`：CSV 先開才送 `INIT:TEST:MATC`；`<time>` 由總紀錄時間推導；送出後必讀 `SYST:ERR?`。
- `connect_inst()`：勾選狀態與 `self.inst` 型別不一致就重建連線，但測試進行中不動。

保護參數 `TEST_OVP_V` / `TEST_UVP_V` / `TEST_RES_OHM` / `TEST_CURR_A` / `TEST_OCP_A` 抽成模組常數（原本硬編在指令字串裡），尚未做成 GUI 選項。

## Codex + Opus 審查修正（2026-11-09）

流程：Codex 整檔靜態審查（17 項）→ Opus 對照原始碼複核（13 屬實／4 部分屬實，#2 降 WARNING、#4 降 SUGGESTION，另補 A–D 四項）→ Codex 分批修 → Opus 審查 diff → commit。

| 批次 | commit | 內容 |
|---|---|---|
| 1 | `1974e11` | #1 校準中停用/拒絕開始測試；#3 覆寫非空 CSV 先確認；#5 先停再通知；#7 ABORt 失敗警告＋紅燈；A `FetchThread` 改 `threading.Event` 可中斷等待；B/#2 關窗確認、`wait()` 逾時取消關窗；#15 無 VISA backend 仍可用模擬模式；#16 標記容差 0.5×interval；#17 以 `_plotted_channels` 避免重複重建；C 連續擷取失敗只停擷取、**不送 ABORt**，使用者手動停止才送 |
| 2 | `0f8f132` | #8 CSV 錯誤即 fatal 不重試、先寫 CSV 再進 deque、表頭/關檔失敗處理；#6 停止時 ABORt 前補抓（上限 1024 批）；#11 時長超限直接拒絕；#4 繪圖只畫本輪有擷取的量；#14 溫度點數查詢失敗獨立計數＋警告；#12 位址變更重連；停止中忽略遲到的 fatal；selftest 新增 CSV 部分寫入/flush 失敗案例 |
| 3 | 見 git log | `/codex-review:code` 整檔複審 4 輪：closeEvent 逾時不再取消 OCV/校準、擷取逾時明示狀態；`stop_test()` 回傳成功/失敗，ABORt 失敗進入 `_inst_unconfirmed`（鎖定 OCV/校準/開始、中斷鈕可重試、不顯示完成），OCV/校準完成回呼不得解除鎖定；通訊 fatal 後使用者手動停止可做一次有界補抓（CSV fatal 仍禁止）；未確認狀態下關窗可選「強制關閉」，重試中斷失敗時重建 session 再 ABORt |

兩批皆通過 `py_compile` 與 offscreen `--selftest`；Opus 另用 MockInstrument 整合腳本驗過關鍵路徑。**尚未真機驗證。**

## 優化與複審（2026-12-02，已合併 PR #1，`main` @ `ab000ab`）

流程：Codex(astra, low) 審查 → Opus 評論 → Opus 寫規格 → Codex 實作 → Opus 驗收。`--selftest` 在缺 pyvisa 環境以假模組＋offscreen 跑過（四組通過）；**GUI 與真機皆未驗證**。

| commit | 內容 |
|---|---|
| `604604f` | 繪圖更新以 100ms QTimer 合併（`_schedule_plot`）；OCV 後新增通道與時間軸長度不符者不繪；測試時長改 `time.monotonic()`；hover 讀 `_plot_times`（上次繪圖快照，免加鎖）；`closeEvent` 不再在 GUI 執行緒等 `fetch_thread`（交給 `stop_test` 背景處理） |
| `30f854a` | 停止期間通訊 fatal 導致跳過補抓時補一則 note（「停止補抓略過」）；溫度 log 落後電壓時警告一次（NaN 補位、不回填，`_temp_short_warned`）；`_on_close_stopped` 在 `inst.close()` 前 `wait()` OCV/校準/搜尋執行緒；selftest (2) 補斷言 |
| `ba256e0`/`ab000ab` | `.DS_Store` 移出版控並加入 `.gitignore` |

- 已知未處理：溫度落後時 offset 與電壓共用、不回填（僅警告，待真機確認是否會發生）；改顏色/線寬仍整圖重建（#6，等實際卡頓再做）。（註：`_closing` 與關窗狀態機已於 Phase 0 實作，未經真機驗證。）
- 上方「複審中提出但刻意不修」的「追平積欠資料重複重繪」與「closeEvent 的 wait 阻塞 GUI」已由 `604604f` 及後續 Phase 0 關窗狀態機處理（`_finish_close()` 內的 `inst.close()` 仍在 GUI 執行緒）。
- 分支：`my-project`、`claude/clever-albattani-89w6hx` 已刪；後者的 `.gitignore` commit 已用 `ab000ab` 重做。

## Phase 0 整合更新（2026-12-30，全部未經真機驗證）

基準 `5a77f17`，分三波完成（T1–T8，零衝突合併）：

- **T1（`probe_bt2152.py`、`SCPI參考字典.md`）**：修正 `STAT:ALAR:COND*` 指令拼字與字典「保護事件清除」說明（只能送 `OUTPut:PROTection:CLEar`，前面板無法清除）；probe 改為預設完全唯讀、前後查 `STAT:OPER:COND?` bit 13、加 `--drain-errors`（上限 64 筆）、任一查詢失敗立即中止回傳 3。
- **T2（共用契約與地基）**：建立 `VisaLink`、`_StartRejected`、`_IdentityMismatch`、SCPI helper（`_drain_errors`/`_is_measuring`/`_wait_not_measuring`/`_ensure_idle`）、`_refresh_controls`/`_refresh_status`、`lbl_identity`、`_on_target_changed`、表格 `NoEditTriggers`、`MockInstrument` 更新與 7 組自檢拆分。
- **T3（`FetchThread`）**：全查詢走 `_query()` 逾時隔離與 `resync()` 重讀、只勾電壓/只勾電流/雙勾取小值、點數倒退檢查、數值範圍檢查與重同步後單點 NaN 容錯、溫度異常隔離與錯誤節流（第 1 次與每 100 次）、斷線 10 秒重試至 600 秒才 fatal、`recovered_signal`、CSV 電壓 `.6f`。
- **T4（`OcvThread`/`InSituThread`）**：移除 `*CLS` 改用 `_ensure_idle()`、輪詢每 5 秒讀 `SYST:ERR?` 快速失敗、OCV 依 `SYST:LIC:CAT?` 查通道並以 `TEST_OVP_V`（4.3V）為入選上限、`InSituThread` 送 `CONF` 後立即讀錯、驗值失敗附儀器錯誤。
- **T5（啟停／fatal／計時）**：CSV 開檔與表頭成功才設 `_test_active` 並送 `INIT`（失敗不動舊圖與儀器）、`INIT` 錯誤區分 `-213`/未啟動與已啟動、首筆資料到達才起算總時長（匹配超 900 秒警告）、補抓總時限 30 秒、`ABORt` 後若 session 待同步則先 `resync()` 再確認 Measuring 歸零、區分完成與資料不完整警告、fatal 保留期限但不自動 `ABORt`。
- **T6（連線／回呼／關窗）**：入口全面守門、搜尋結果未變不撤銷校準、OCV 排除/NaN 顯示、完整非同步關窗狀態機（`_continue_close`/`_ask_close_unconfirmed`/`_on_close_timeout`）、閒置關窗 0 次 `ABORt`。
- **T7（標記線）**：選用未被佔用的 `MARKER_COLORS`、NaN 顯示 `N/A`。
- **T9 驗收與 R1–R3 收尾（`e16ba8a`、`d4f073a`）**：修正 OCV／校準守門階段關窗誤送 `ABORt`（`_PollingThread.issued`）、關窗 30 秒逾時後已送出作業保留中斷權（R1）、`VisaLink`/`MockInstrument` `suspect` 旗標與 `_abort_inst` 雙條件重同步（R2）、自檢防卡住與送出前取消／突變覆蓋（R3）。離線驗收通過 7 組 `--selftest`、5 份並行 strict smoke、44/44 獨立假 VISA 故障注入（F1–F16＋X1–X7）與 11/11 突變測試；Wave 1–2 的 7 個已合併子 worktree 與本地分支已清理。目前位於分支 `vboys60-dev/chore-project-review`，尚未 push 或合併至 `main`。

**以上全部 Phase 0 與 R1–R3 新行為皆僅通過離線驗證，尚未接真機驗證（含校準期間 Measuring 位元語意、停機延遲與實際 VISA session 重建）。**

### 歷史待辦與決策記錄（2026-11-11；部分項目已由 Phase 0 取代）

- **目前狀態（2026-11-11）**：第 3 批中「不需真機即可實作」的 #9（`0f6aae1`）、#11（`5a557bd`）、#10（`66ded34`）已 commit 並 push，皆經 Opus 審查、`--selftest` 通過，但**全部未經真機驗證**。#9／#10／#11 的實作決定與真機待確認項見下方各條目。尚未做：#6、C 策略（需真機／使用者決策）、第 4 批真機流程；做完後再跑 `/codex-review:code` 整檔複審。
- **第 3 批（需真機確認語意）**：
  - #9 settle 階段可能把上一輪殘留的 `AVAI?`=1 當成功 → 先加 `SYST:ERR?` 檢查，再確認 AVAI 實際行為。
    - **已 commit `0f6aae1`、待真機**（Opus 審查通過，附真機風險）：settle 未見 0 → 查 `SYST:ERR?` 並 raise；INIT 前加 `*CLS`；假儀器自檢已接入 `--selftest`。風險：若真機 INIT 後 `AVAI?` 不一定先讀到 0（量測極快或 INIT 不清 AVAI），OCV/In Situ 會誤判失敗。真機請錄 `AVAI?` 讀值序列確認；不成立則改 `*OPC` + `*ESR?` 輪詢。
  - #10 校準結果未驗證（筆數、9.91E37 sentinel、合理範圍）就 `SAVE 1` 並放行測試；電阻上限需依手冊或實測定。
    - **已實作並 commit `66ded34`（Opus 審查通過，未經真機驗證）**：`_validate_wire_res` 在 `SAVE 1` 前檢查筆數、float 解析、sentinel、有限值及 `0.001 <= R <= 5Ω`。失敗保留通道、原始值與處置指引，並提示「儀器揮發性導線電阻值可能已被本次校準改寫且未存檔，須重新校準成功後才能測試」。
    - **決定記錄（未經真機驗證）**：
      - P1：與 Opus 原建議 `0 <= R` 相反，下限改為 **0.001Ω**。依原廠 MATLAB 範例（`R>5||R<0.001` 判異常；`BT2152B-prg.md` 第 1355 行），此為 GUI 驗收門檻；低於下限提示「0 為開機/CLEar 預設值，無法確認校準有效」。
      - P2：與 Opus 原建議失敗後 `LOAD 1` 相反，**不送 LOAD 1/CLEar，改用 `_cal_valid` 守門**。`LOAD 1` 載入的是檔案 1 舊值，非本輪校準前值的還原；`CLEar` 全通道歸零也擋不了測試。初始、重新 OCV、重新校準與所有連線重建（含 `_abort_inst` 重開 session）均撤銷有效性，僅校準成功回呼設為有效。
      - P3：維持 **5Ω 常數**，註解引用手冊第 1019 行「導線電阻須在 0~5Ω」；僅補超限訊息：儀器 range 可能非 5Ω 或接線/接觸不良，請檢查指定通道後重新 OCV 偵測→校準；本 GUI 不支援 >5Ω。
      - 守門漏洞已修：`_on_stopped` 原本只看 `active_channels`，校準失敗後中斷成功可能重新啟用測試。兩處啟用 `btn_start` 均要求通道非空、`_cal_valid`、非 `_inst_unconfirmed`；`start_test` 在 CSV 覆寫詢問之前同樣檢查並提示先校準。
      - 新增 `SYST:ERR?` helper：解析逗號前整數、遇 0 停止、最多讀 10 次，保留非零錯誤原文，無法解析則 raise。保留 INIT 前 `*CLS`；VAL? 驗證後、SAVE 前有「本輪儀器錯誤」就不 SAVE、不放行；SAVE 後有非零錯誤仍視為校準成功，但提示「校準完成，但存檔到記憶體 1 失敗：<err>」。通訊或解析例外沿用失敗路徑。
      - P6／自檢已補：每案期望值、真實 SCPI 科學記號（含空格與換行）、0.001 成功／0.000999 失敗／0 失敗、MockInstrument 0.05~0.25Ω 與 `SYST:ERR?` 回 0、本輪 error queue 非零不 SAVE、不放行、SAVE 後報錯成功但警告、解析／通訊例外、校準失敗後中斷成功仍鎖定、守門條件與連線重建撤銷校準。
    - **驗證（未經真機驗證）**：使用啟動腳本同一 Anaconda 環境執行 `QT_QPA_PLATFORM=offscreen python3 BT2152_v3_pyqtgraph.py --selftest`，四組自檢全部通過；`git diff --check` 通過。
    - **真機待確認（以上均未經真機驗證）**：`CONF:TEST:WIRE:RES?` 是否回 5，以及是否要校準前固定 range；校準失敗後 `VAL?` 的實際值；完成後 `SYST:ERR?` 是否會有無關錯誤造成誤判失敗；`VAL?` 實際回傳格式。
    - **刻意不做（未經真機驗證）**：LOAD 1/CLEar、可調或動態上限、校準前送或查 range、P4（失敗時全通道標 Error 的既有行為不改）、P5（sentinel/isfinite 檢查冗餘不改）。
  - #6 確認 `ABORt` 前後 log 是否仍可讀（目前補抓放在 ABORt 之前）。
  - C 的策略（fatal 不送 ABORt）建議和真機使用者確認。
  - #11 偵測「儀器已自停」（不限時長時儀器於 tint×24h 自停，GUI 計時照跑）。
    - **已 commit `5a557bd`、待真機**（Opus 審查通過，低嚴重度項已修）：依 `expected_total_points` 收齊資料後發出完成訊號，走正常停止流程；提示列出預期點數與不足時手動中斷，自檢涵蓋逐點遞增、完成訊號恰好一次、點數公式與 GUI 守門。真機待確認：(a) 自停後 `FETC:*:LOG:POIN?` 的值；(b) 第一點時間為 `t=interval` 還是 `t=0`，若 `t=0` 多記一點則公式需 +1，否則最後 1 點會被截掉（與 #6／時間軸同一問題）；(c) `POIN?` 少報時不會自動停止，需手動中斷。
- **第 4 批（#13 已完成，`c3edb99`＋`83d5549`，未真機驗證）**：連線／`INIT:TEST:MATC`＋`SYST:ERR?`／停止（等擷取執行緒＋補抓＋ABORt＋重建 session）全改由 `_IoTask`（QThread）執行，`_run_io(fn, on_done)` 派工、`_io_busy` 旗標防重入（忙碌中 `start_ocv/start_in_situ/start_test/stop_test` 直接 return）。`stop_test(manual, on_done, allow_rebuild)` 改非同步，Phase 0 起結果以 `on_done(stopped, data_ok)` 回報；`closeEvent` 改為非同步關窗狀態機（見「v3 架構」）。**規則**：`_run_io` 的 fn 在背景跑，不可碰 widget／彈窗（警告收集成 notes 由主執行緒顯示），且作業期間 `self.inst` 由該作業獨占。
  - **Codex 整檔複審（2026-11-09，4 輪，最終 APPROVED）**：已修三項——連線重建失敗且 `inst` 為 None 時清空 `active_channels`、停用校準/開始、表格設 X；停止期間發生的 CSV fatal 會被 `on_fetch_fatal` 忽略，改由 `stop_test` 的 job 在 `wait()` 後補報（`FetchThread._fatal_notified` 記錄 GUI 是否已提示，補抓例外已涵蓋時不重複）；`closeEvent` 確認對話框（巢狀事件迴圈）之後再檢查狀態。
  - **複審中提出但當時未修**：settle 階段殘留 `AVAI?`=1（#9）、校準結果驗證（#10）、追平積欠資料重複重繪（`604604f`）、關窗狀態機（Phase 0）均已陸續補齊，仍待真機確認。
  - 驗證腳本（模擬模式 headless）寫在暫存目錄未留專案內，需要時照 `_run_io` 的非同步流程用 `processEvents` 輪詢重寫。
- **小項**：（#2 逾時警告文字已於第 3 批處理）（已決定）校準重跑失敗會讓「開始測試」保持停用，需再校準成功才能按——接受此行為；`__pycache__` 已加入 `.gitignore` 並移出版控。
- 第 3 批（真機語意項）與 Phase 0 新行為均需在真機上依「驗證方式」第 4 節實際驗證。

### 已知殘留限制

- Event 能中斷輪詢等待，但無法取消進行中的 VISA query（最長 10 秒）。
- CSV 失敗時檔案可能留有部分批次資料，該批不會進圖表也不會重試。
- `_finish_close()` 最後的 `inst.close()` 仍在 GUI 執行緒執行。

## 錯誤日誌（除錯用）

- **位置**：`logs/bt2152.log`（專案目錄下，已加入 `.gitignore`）。1 MB × 5 份輪替，總量上限約 6 MB。日誌目錄不可寫時退回 stderr（Terminal 視窗）。
- **何時寫入**：只有正式啟動（`python3 BT2152_v3_pyqtgraph.py` / `啟動BT2152.command`）；`--selftest` 不寫。
- **記什麼**：啟動時的 Python/pyvisa/pyqtgraph 版本；擷取錯誤（WARNING）、擷取中斷 fatal（ERROR）、`ABORt` 失敗含堆疊、測試開始/停止（INFO）；以及所有未處理例外（CRITICAL，含 slot、QTimer、`QThread.run` 內的）。每行格式帶時間與 `[執行緒名稱]`。
- **實作**：`_setup_logging()`，模組 logger 為 `log`。PyQt5 的 slot/QTimer/QThread 例外一律走 `sys.excepthook`，**不是** `threading.excepthook`（對 QThread 無效，已實測），所以只掛前者。掛上後未處理例外不再讓程式 abort，而是繼續跑——`FetchThread` 若意外死掉，GUI 可能仍顯示「測試中」，請看日誌。
- **加新紀錄點**：直接 `log.info/warning/exception(...)`，參數用 `%s` 佔位符傳入。不要在輪詢迴圈逐筆記 SCPI 指令，會灌爆日誌。
- **注意**：日誌含完整 CSV 路徑與 VISA 錯誤字串（可能有使用者名稱、儀器位址）；外傳前先檢查。
- **未做**：`--debug`/DEBUG 等級（目前沒有 `log.debug` 呼叫）、持續錯誤節流（首次/每 N 次/恢復）、GUI「開啟日誌資料夾」按鈕。
