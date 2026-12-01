# -*- coding: utf-8 -*-
"""
iKF-Nano 电脑端控制软件（图形版）
功能：
  1. 控制降噪档位 / 通透 / LDAC / 查询状态
  2. 记忆上次设置：像手机 App 一样，连接成功后自动恢复上次的降噪档位与 LDAC
  3. 开机自启：注册到 Windows 启动项，开机静默运行并自动连接耳机
  4. 后台驻留：关闭窗口最小化到系统托盘，可随时恢复
  5. 音频通道修复：显示声音是否走在耳机上，支持一键把系统默认输出切回耳机
  6. 退出时优雅断开 BLE，确保耳机链路释放（否则下次会连不上、必须重启）
协议：FF <SEQ> <LEN> <CMD+载荷> AA，写特征 0x00F1 / 通知 0x00F2（见 ikf_control.py）
依赖：bleak, pystray, pillow（pip install bleak pystray pillow）
用法：
  python ikf_app.py                 # 正常启动（打开窗口）
  python ikf_app.py --autostart     # 开机静默启动（自动连接并最小化到托盘）
"""
import sys, os, json, threading, queue, asyncio, time
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from ikf_control import IKF, ANC_MODES, ANC_LEVELS, MODE_NAME, LEVEL_NAME
import win_audio   # 系统音频输出设备查询/切换（只处理 A2DP，与 BLE 控制通道无关）

APP_NAME = r"IKFControlApp"
APP_VERSION = "0.1.7"
WIN_TITLE = "iKF-Nano 控制"
MUTEX_NAME = r"Local\iKF-Nano-Control-SingleInstance"


def acquire_single_instance():
    """保证只有一份程序在跑。

    这是"软件显示连接不上"的头号原因：BLE 控制通道同一时刻只允许一个客户端，
    开机自启那份已经占着链路，用户再双击图标就会再起一份，两份互相抢，
    新开的那份永远连不上。用命名互斥量把它挡在启动之前。"""
    import ctypes
    try:
        ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return ctypes.windll.kernel32.GetLastError() != 183   # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def focus_existing_window(prefix=WIN_TITLE):
    """把已经在跑的那份窗口叫到前台（它可能正缩在托盘里）。"""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    # 必须显式声明参数类型：64 位下 HWND 是 64 位指针，
    # 不声明的话 ctypes 按 32 位 int 传参，句柄被截断，永远取不到窗口标题
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.EnumWindows.restype = wintypes.BOOL
    u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(hwnd, buf, 256)
        if buf.value.startswith(prefix):
            found.append(hwnd)
        return True

    try:
        u32.EnumWindows(_cb, 0)
    except Exception:
        return False
    if not found:
        return False
    hwnd = found[0]
    try:
        u32.ShowWindow(hwnd, 9)        # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
    except Exception:
        return False
    return True


def resource_path(name):
    """打包后资源在 _MEIPASS 临时目录，脚本运行则在源码目录。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

# 配置文件：打包后放 exe 同目录，源码运行放源码目录（与 exe 分开）——
# 但两者各自独立保存，避免手动用 exe、自启却走源码导致配置分家。
# 解决方式：自启统一指向 exe，保证都用同一份 exe 配置。
if getattr(sys, "frozen", False):
    CONFIG_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    CONFIG_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(CONFIG_DIR, "ikf_app_config.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

DEFAULT_MAC = "B0:F0:0C:90:F0:73"
AUDIO_KEY = "iKF"   # 在系统播放设备里按此关键字识别耳机的 A2DP 端点

# 档位 -> (模式字, 档位字, 显示名)
LEVEL_ORDER = ["adaptive", "light", "balanced", "deep"]
LEVEL_LABEL = {"adaptive": "自适应", "light": "轻度", "balanced": "均匀(中度)", "deep": "重度"}
ANCHOR = {}

def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"mode": "anc", "level": "deep", "ldac": False}

def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


LOG_FILE = os.path.join(CONFIG_DIR, "ikf_app.log")
LOG_MAX_SIZE = 512 * 1024


def log_file_line(msg):
    """日志同时落盘：界面日志一关窗口就没了，出问题只能靠猜。
    超过 512KB 轮转一次，不会无限增长。"""
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_SIZE:
            os.replace(LOG_FILE, LOG_FILE + ".1")
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


class IKFOps(threading.Thread):
    """后台线程：持有 asyncio 事件循环与耳机连接，执行控制/查询，结果经 queue 回报主线程。"""
    def __init__(self, mac, q):
        super().__init__(daemon=True)
        self.mac = mac
        self.q = q            # 主线程 queue
        self.loop = None
        self.busy = threading.Lock()
        self._client = None
        self.wr_uuid = None
        self.connected = False
        self._connecting = False
        self._quitting = False     # 正在退出（退出期间禁止触发新的自动重连）
        self._io = None            # 串行化蓝牙读写（asyncio.Lock，在 run() 里创建）
        self.last_ld = None        # 上次读到的 LDAC，避免每次都重复查询
        self.last_bt = None        # 上次读到的电量
        self._query_fail = 0       # 连续查询失败次数（用于判定链路其实已断）

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self._io = asyncio.Lock()  # 同一时刻只允许一个协程读写 BLE
        self.loop.run_forever()

    # ---- 提交协程到后台 loop ----
    def submit(self, coro, done_name=None):
        if not self.loop:
            return None
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut

    # ---- 连接 ----
    def connect(self):
        # 同步置位 _connecting，避免与看门狗重连竞争（协程真正启动前标志已生效）
        if self._connecting:
            return None
        self._connecting = True
        with self.busy:
            fut = self.submit(self._connect_coro())
        if fut is None:
            self._connecting = False
        return fut

    async def _connect_coro(self):
        try:
            if self._client is not None:
                old = self._client
                was_connected = False
                try:
                    was_connected = bool(old.client.is_connected)
                except Exception:
                    pass
                try: await old.disconnect()
                except Exception: pass
                self._client = None
                # 只有确实还在连着的旧链路才需要等释放；本来就断了的别白等。
                # 旧版不管三七二十一固定睡 2 秒，手动点重连会有明显的"点了没反应"。
                if was_connected:
                    for _ in range(20):          # 最多等 2 秒
                        try:
                            if not old.client.is_connected:
                                break
                        except Exception:
                            break
                        await asyncio.sleep(0.1)
                    await asyncio.sleep(0.6)     # Windows 蓝牙栈释放句柄的余量
            c = IKF(self.mac)
            await c.connect()
            self._client = c
            self.wr_uuid = c.wr_uuid
            self.connected = True
            self._query_fail = 0
            # 先把"正在连接"放开，再回报连接成功：
            # 否则界面已经显示"已连接"，用户点降噪却被告知"还在连接"，要白等一秒多
            self._connecting = False
            self.q.put(("state", True))
            self.q.put(("log", f"已连接 {self.mac}  写={c.wr_uuid}"))
            # 连接后查询一次当前状态（全量：恢复记忆需要真实 LDAC 值）
            await asyncio.sleep(0.3)
            await self._query_status(full=True)
        except Exception as e:
            self.connected = False
            self.q.put(("state", False))
            self.q.put(("log", f"连接失败: {type(e).__name__}: {e}"))
        finally:
            self._connecting = False

    def alive(self):
        """查询底层蓝牙连接是否真实存在。

        光看 is_connected 不够：耳机切断后 Windows 的该属性可能一直是 True，
        所以还要结合"查询是否连续失败"（失败会把 connected 置 False）。"""
        c = self._client
        if c is None:
            return False
        try:
            if not c.client.is_connected:
                return False
        except Exception:
            return False
        return bool(self.connected)

    def disconnect(self):
        with self.busy:
            return self.submit(self._disconnect_coro())

    async def _disconnect_coro(self):
        try:
            if self._client is not None:
                await self._client.disconnect()
        except Exception:
            pass
        self._client = None
        self.connected = False
        self._query_fail = 0
        self.q.put(("state", False))
        self.q.put(("log", "已断开"))

    def shutdown(self, timeout=8.0):
        """退出前优雅断开：确认 BLE 链路真正释放后再结束进程。

        这是"断开后连不上、必须重启"的根因修复：旧版退出时只关闭窗口，
        进程带着未释放的 BLE 连接直接消失，耳机那边仍认为"和电脑连着"，
        于是拒绝新连接，直到耳机超时或电脑重启。"""
        try:
            fut = self.submit(self._shutdown_coro())
            if fut is not None:
                fut.result(timeout=timeout)   # 等断开真正完成（带超时兜底）
        except Exception:
            pass
        try:
            if self.loop:
                self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass

    async def _shutdown_coro(self):
        c = self._client
        if c is not None:
            try:
                await c.disconnect()
            except Exception:
                pass
            # 轮询确认链路已断开（最多 5 秒）
            for _ in range(50):
                try:
                    if not c.client.is_connected:
                        break
                except Exception:
                    break
                await asyncio.sleep(0.1)
        self._client = None
        self.connected = False

    # ---- 指令 ----
    def set_anc(self, mode, level=None):
        with self.busy:
            return self.submit(self._set_anc_coro(mode, level))

    async def _set_anc_coro(self, mode, level):
        c = self._client
        if c is None or self._connecting:
            self.q.put(("log", "耳机还没连上（或正在连接），请稍等 1~2 秒再点"))
            return
        try:
            async with self._io:
                await c.set_anc(mode, level if level is not None else 0x03)
        except Exception as e:
            # 旧版这里没有 try：链路半断时异常被吞掉，点了完全没反应
            self.q.put(("log", f"降噪指令发送失败: {type(e).__name__}: {e}"))
            return
        self.q.put(("log", f"已发送降噪指令: 模式=0x{mode:02X} 档=0x{level or 0:02X}"))
        # 只回读降噪本身（约 0.4 秒），不再顺带查 LDAC 和电量，否则界面要等三趟
        await asyncio.sleep(0.3)
        await self._query_status()

    def set_ldac(self, on):
        with self.busy:
            return self.submit(self._set_ldac_coro(on))

    async def _set_ldac_coro(self, on):
        c = self._client
        if c is None or self._connecting:
            self.q.put(("log", "耳机还没连上（或正在连接），请稍等 1~2 秒再点"))
            return
        try:
            async with self._io:
                await c.set_ldac(on)
        except Exception as e:
            self.q.put(("log", f"LDAC 指令发送失败: {type(e).__name__}: {e}"))
            return
        self.q.put(("log", f"已发送 LDAC: {'开' if on else '关'} (开/关会短暂断连)"))
        await asyncio.sleep(0.5)
        await self._query_status(full=True)

    def query(self):
        with self.busy:
            return self.submit(self._query_status(full=True))

    def query_silent(self, full=False):
        """周期轮询：只刷新 UI，不刷日志、不中断正在执行的命令。"""
        if self.busy.locked():
            return None
        with self.busy:
            return self.submit(self._query_status(silent=True, full=full))

    async def _query_status(self, silent=False, full=False):
        """读取真实状态并回报。silent=True 时只刷新 UI 不刷日志（供周期轮询用）。

        full=False 时只读降噪（1 次往返），LDAC/电量沿用上次结果，
        避免每 3 秒都发 3 条查询把链路占满、让用户点按后要等好几秒。"""
        c = self._client
        if c is None:
            return None
        try:
            async with self._io:
                m, l = await c.query_anc()
                ld, bt = self.last_ld, self.last_bt
                if full:
                    await asyncio.sleep(0.15)
                    ld = await c.query_ldac()
                    await asyncio.sleep(0.15)
                    bt = await c.query_battery()
                    if ld is not None:
                        self.last_ld = ld
                    if bt is not None:
                        self.last_bt = bt
            self.q.put(("status", (m, l, ld, bt)))
            self._query_fail = 0
            if not silent:
                mode_txt = MODE_NAME.get(m, f"0x{m:02X}") if m is not None else "?"
                level_txt = LEVEL_NAME.get(l, l) if l is not None else ""
                ld_txt = "开" if ld == 1 else ("关" if ld == 0 else "?")
                bt_txt = "?" if bt is None else ("—(固件固定100)" if bt == 100 else f"{bt}%")
                self.q.put(("log", f"状态: {mode_txt}{'-'+str(level_txt) if m==1 else ''}  LDAC={ld_txt}  电量={bt_txt}"))
        except Exception as e:
            # Windows 的 is_connected 未必及时反映耳机已关机/走远：
            # 只有真去读一次才会失败。连续失败两次就判定链路已断，
            # 让看门狗重连 —— 否则界面一直显示"已连接"，用户点降噪却毫无反应。
            self._query_fail += 1
            if self._query_fail >= 2:
                if self.connected:
                    self.connected = False
                    self.q.put(("state", False))
                if not silent:
                    self.q.put(("log", f"查询连续失败，判定链路已断开: {type(e).__name__}"))
            elif not silent:
                self.q.put(("log", f"查询失败: {type(e).__name__}: {e}"))


class IKFPanel:
    def __init__(self, root, autostart=False):
        self.root = root
        root.title(f"{WIN_TITLE} v{APP_VERSION}")
        root.geometry("440x664")
        root.resizable(False, False)
        try:
            root.iconbitmap(resource_path("ikf_icon.ico"))
        except Exception:
            pass

        self.cfg = load_config()
        self._restore_stage = None  # 记忆恢复状态机: None / "await_status" / "await_reconnect"
        self._restoring = False     # 恢复记忆中：此间读回的中间态不回写配置，避免污染记忆
        self.q = queue.Queue()
        self.ops = IKFOps(DEFAULT_MAC, self.q)
        self.ops.start()
        self.tray_icon = None
        self.want_apply = True   # 是否在连接后自动应用记忆设置
        self._last_reconn = time.monotonic()  # 上次自动重连时间戳（防抖，初始=启动时刻）
        self._reconn_backoff = 0   # 连续重连失败次数，用于退避（5→10→20→40→60 秒）
        self._quitting = False     # 正在退出：进门后不再触发新的自动重连
        self._manual_retry = False # 用户点过重连但被占用的尝试挡掉 → 结束后自动补一次
        self._poll_n = 0           # 轮询计数：每 10 次（约 30 秒）才全量刷新 LDAC/电量
        self._last_audio = 0.0     # 上次刷新音频输出状态的时间（避免每 3 秒枚举端点）

        self._build_ui()
        self._sync_apply_controls()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

        if autostart:
            # 自启动：后台运行，窗口最小化到托盘
            self.root.after(800, self._hide_to_tray)
        self.root.after(500, self.try_connect)
        self.root.after(1000, self._watchdog)

    # ---------- 界面 ----------
    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}
        row = ttk.Frame(self.root); row.pack(fill="x", **pad)
        self.lbl_state = ttk.Label(row, text="● 控制通道：未连接", font=("Microsoft YaHei UI", 10))
        self.lbl_state.pack(side="left")
        self.btn_reconn = ttk.Button(row, text="重新连接", command=self.try_connect)
        self.btn_reconn.pack(side="right")
        # 显式退出按钮：关窗口只是缩到托盘，很多人找不到怎么真正退出，
        # 结果以为关了却又开一份，两份抢同一条蓝牙控制通道
        ttk.Button(row, text="退出", command=self._quit).pack(side="right", padx=(0, 6))

        # 音频通道状态 + 一键切回耳机。
        # 注意：BLE 控制通道连上 ≠ 声音走耳机。放歌走的是经典蓝牙 A2DP，
        # 用哪个输出设备由 Windows 决定，所以这里单独显示、单独提供修复按钮。
        arow = ttk.Frame(self.root); arow.pack(fill="x", **pad)
        self.lbl_audio = ttk.Label(arow, text="音频输出：查询中…", font=("Microsoft YaHei UI", 10))
        self.lbl_audio.pack(side="left")
        self.btn_audio = ttk.Button(arow, text="切到耳机", command=self.switch_audio_to_headset)
        self.btn_audio.pack(side="right")

        # 记忆 + 自启
        box = ttk.LabelFrame(self.root, text="设置记忆与自启动", padding=8)
        box.pack(fill="x", **pad)
        self.var_apply = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text="连接后自动恢复上次的降噪/LDAC 设置（像手机记忆档位）",
                        variable=self.var_apply, command=self._sync_apply_controls).pack(anchor="w")
        self.var_auto = tk.BooleanVar(value=self._is_autostart())
        ttk.Checkbutton(box, text="开机自启动（后台运行，自动连接耳机）",
                        variable=self.var_auto, command=self._on_toggle_autostart).pack(anchor="w")

        # 降噪模式
        mode = ttk.LabelFrame(self.root, text="降噪模式", padding=8)
        mode.pack(fill="x", **pad)
        self.mode_var = tk.StringVar(value="anc")
        mrow = ttk.Frame(mode); mrow.pack(fill="x")
        self._mk_mode_btn(mrow, "正常", "off")
        self._mk_mode_btn(mrow, "通透", "transparency")
        self._mk_mode_btn(mrow, "降噪", "anc")

        # 降噪档位（仅降噪下有效）
        lv = ttk.Frame(self.root); lv.pack(fill="x", **pad)
        ttk.Label(lv, text="降噪强度:").pack(side="left")
        self.level_var = tk.StringVar(value="deep")
        for key in LEVEL_ORDER:
            ttk.Radiobutton(lv, text=LEVEL_LABEL[key], value=key,
                            variable=self.level_var, command=self._on_level).pack(side="left", padx=2)

        # LDAC
        lrow = ttk.Frame(self.root); lrow.pack(fill="x", **pad)
        ttk.Label(lrow, text="LDAC:").pack(side="left")
        self.ldac_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(lrow, text="开启 LDAC 高音质", variable=self.ldac_var,
                        command=self._on_ldac_toggle).pack(side="left")
        ttk.Label(lrow, text=" (切换会短暂断连，之后需恢复降噪)",
                  foreground="gray").pack(side="left")

        # 状态
        st = ttk.LabelFrame(self.root, text="当前状态", padding=8)
        st.pack(fill="both", expand=True, **pad)
        self.var_status = tk.StringVar(value="暂无")
        ttk.Label(st, textvariable=self.var_status, font=("Consolas", 10),
                  justify="left").pack(anchor="w")

        # 日志
        ttk.Label(self.root, text="日志").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(self.root, height=6, state="disabled",
                                             font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        if self.ldac_var.get() != bool(self.cfg.get("ldac", False)):
            self.ldac_var.set(bool(self.cfg.get("ldac", False)))

    def _mk_mode_btn(self, parent, text, mode_key):
        b = ttk.Radiobutton(parent, text=text, value=mode_key,
                            variable=self.mode_var, command=self._on_mode)
        b.pack(side="left", padx=2)
        ANCHOR[mode_key] = b

    # ---------- 交互 ----------
    def _on_mode(self):
        key = self.mode_var.get()
        if key == "anc":
            self._apply_anc(self.level_var.get())
        elif key == "off":
            self._apply_anc("off")
        elif key == "transparency":
            self._apply_anc("transparency")

    def _on_level(self):
        if self.mode_var.get() == "anc":
            self._apply_anc(self.level_var.get())

    def _apply_anc(self, spec):
        """spec: 'off'/'transparency'/'adaptive'/'light'/'balanced'/'deep'"""
        self._cancel_restore()   # 用户手动改过，就不再让记忆恢复覆盖这次操作
        if spec in ANC_MODES:      # off / transparency
            mode = ANC_MODES[spec]
            name = "正常" if mode == 0x02 else "通透"
            self.cfg.update({"mode": spec, "name": name})
            self.ops.set_anc(mode)
            self.q.put(("log", f"切换降噪模式 -> {name}"))
        else:                      # 降噪任意档
            level = ANC_LEVELS.get(spec, 0x03)
            self.cfg.update({"mode": "anc", "level": spec,
                             "name": "降噪-" + LEVEL_LABEL[spec]})
            self.ops.set_anc(0x01, level)
            self.q.put(("log", f"切换降噪 -> {LEVEL_LABEL[spec]}"))
        save_config(self.cfg)

    def _on_ldac_toggle(self):
        self._cancel_restore()
        on = self.ldac_var.get()
        self.cfg["ldac"] = on
        save_config(self.cfg)
        self.ops.set_ldac(on)

    def _sync_apply_controls(self):
        self.want_apply = self.var_apply.get()

    # ---------- 连接 ----------
    def try_connect(self):
        # 已经连着就别拆链路：旧版会先断开再重连，用户一点就"掉线十几秒"
        if self.ops.alive():
            self._log("已连接，无需重连（已刷新状态）")
            self.ops.query()
            self._last_reconn = time.monotonic()
            self._reconn_backoff = 0
            self.btn_reconn.config(state="normal")
            return
        self._last_reconn = time.monotonic()
        self._reconn_backoff = 0
        if self.ops._connecting:
            # 上一次尝试还在进行（最长十几秒），先记下来，失败后自动补一次
            self._manual_retry = True
            self._log("上一次连接还在进行，结束后自动再试一次")
            return
        self._log(">> 手动重连 ...")
        self.btn_reconn.config(state="disabled")
        self.lbl_state.config(text="● 控制通道：连接中…", foreground="orange")
        if self.ops.connect() is None:
            # 已被其他连接抢先（或后台未就绪），恢复按钮状态
            self.btn_reconn.config(state="normal")
            self._manual_retry = True
            self._log("已有连接正在进行，结束后自动再试一次")

    # ---------- 音频输出（A2DP，与 BLE 控制通道相互独立） ----------
    def _refresh_audio(self):
        """刷新音频输出状态：耳机连着不代表声音走了耳机。"""
        try:
            cur = win_audio.get_default_output()
            ep = win_audio.find_headset_endpoint(AUDIO_KEY)
            if ep and cur and cur["guid"].lower() == ep["guid"].lower():
                self.lbl_audio.config(text="● 音频输出：耳机", foreground="green")
            elif ep:
                self.lbl_audio.config(
                    text="● 音频输出：扬声器（耳机已连但未被选为输出）", foreground="orange")
            else:
                # 没有活动的耳机端点：耳机音频链路还没就绪（A2DP 未连上）
                self.lbl_audio.config(text="● 音频输出：耳机音频未就绪", foreground="gray")
        except Exception:
            self.lbl_audio.config(text="● 音频输出：未知", foreground="gray")

    def switch_audio_to_headset(self):
        """一键把系统默认播放设备切回耳机。"""
        try:
            ok, msg = win_audio.switch_to_headset(AUDIO_KEY)
        except Exception as e:
            ok, msg = False, f"切换失败：{type(e).__name__}: {e}"
        self._log(msg)
        self._refresh_audio()

    def _watchdog(self):
        """每 3 秒：周期刷新真实状态；检测断连并自动重连（带退避）。
        以耳机真实连接为准，避免“已断开仍显示已连接、状态停滞”的问题。"""
        if self._quitting:
            return   # 退出流程已接管，不再排下一次定时器
        try:
            if self.ops.connected:
                # 连着的状态下周期静默拉取真实状态，UI 始终反映耳机实际
                self._poll_n += 1
                self.ops.query_silent(full=(self._poll_n % 10 == 0))
            if not self.ops.alive() and not self.ops._connecting:
                # 蓝牙已断开（或从未连上），且没有正在进行的连接
                if self.ops.connected:
                    self.ops.connected = False
                    self.lbl_state.config(text="● 控制通道：未连接", foreground="gray")
                    self._log("检测到蓝牙连接已断开")
                now = time.monotonic()
                if self._restore_stage == "await_reconnect":
                    # 切 LDAC 引起的断连是预期内的，不该排队等退避。
                    # 旧版会按 5/10/20/40/60 秒等，体感就是"切完 LDAC 半天不恢复"。
                    if now - self._last_reconn > 4:
                        self._last_reconn = now
                        self._log(">> LDAC 切换后重连 ...")
                        self.ops.connect()
                else:
                    # 退避重连：连不上时不要每 5 秒死磕，否则反复冲击蓝牙栈，
                    # 会把连接搞成僵死状态（只能重启电脑）。3→6→9→12→15 秒封顶。
                    # 原来封顶 60 秒，耳机拿远再戴回来要干等一分钟才被认出来。
                    delay = min(3 * (self._reconn_backoff + 1), 15)
                    if now - self._last_reconn > delay:
                        self._last_reconn = now
                        self._log(f">> 自动重连 ...（第 {self._reconn_backoff + 1} 次尝试）")
                        self.ops.connect()
                        self._reconn_backoff = min(self._reconn_backoff + 1, 5)  # 失败则拉长下次间隔
        except Exception as e:
            self._log(f"守护异常: {type(e).__name__}: {e}")
        # 音频端点枚举要走一次 COM + 遍历注册表，没必要每 3 秒都做，15 秒足够
        now2 = time.monotonic()
        if now2 - self._last_audio > 15:
            self._last_audio = now2
            self._refresh_audio()
        if not self._quitting:
            self.root.after(3000, self._watchdog)

    # ---------- 记忆应用 ----------
    def _mem_anc_spec(self):
        """把记忆配置转成降噪命令参数。返回 (mode, level)。"""
        mode = self.cfg.get("mode", "anc")
        if mode == "off":
            return (0x02, None)
        if mode == "transparency":
            return (0x03, None)
        return (0x01, ANC_LEVELS.get(self.cfg.get("level", "deep"), 0x03))

    def _send_mem_anc(self):
        mode, level = self._mem_anc_spec()
        self.ops.set_anc(mode, level)
        name = MODE_NAME.get(mode, "?")
        if mode == 0x01:
            name += "-" + LEVEL_NAME.get(level, "")
        self.q.put(("log", f"恢复降噪: {name}"))

    def _on_connected(self):
        """连接成功：启动记忆恢复流程（先读回真实状态，再按差异下发）。"""
        if not self.want_apply:
            self._log("连接成功（已关闭自动记忆，保持当前设置）")
            return
        if self._restore_stage == "await_reconnect":
            # LDAC 已切换并触发了重连：现在补设降噪即可
            self._restoring = True
            self._restore_stage = None
            self._log(">> 重连完成，补设降噪档位")
            self._send_mem_anc()
            self.root.after(1500, self._end_restore)
            return
        # 首次连接：先读回耳机真实状态，避免无谓的重复下发
        self._restoring = True
        self._restore_stage = "await_status"
        # 兜底：状态查询若一直不回，别把"恢复中"永久卡住
        # （卡住后 _sync_cfg_to_real 会一直跳过，记忆配置就再也不更新了）
        self.root.after(8000, self._restore_timeout)

    def _restore_timeout(self):
        if self._restore_stage == "await_status":
            self._restore_stage = None
            self._restoring = False
            self._log("读取耳机状态超时，跳过本次自动恢复")

    def _on_status(self, m, l, ld, bt):
        """收到真实状态：若正处于恢复流程，则按差异下发必要指令。"""
        self._render_status(m, l, ld, bt)
        if self._restore_stage == "await_status":
            self._restore_stage = None
            self._restore_from_real(m, l, ld)

    def _anc_differs(self, m, l):
        """耳机当前降噪状态是否与记忆不符。"""
        mode = self.cfg.get("mode", "anc")
        if mode == "off":
            return m != 0x02
        if mode == "transparency":
            return m != 0x03
        return not (m == 0x01 and l == ANC_LEVELS.get(self.cfg.get("level", "deep"), 0x03))

    def _restore_from_real(self, m, l, ld):
        """对比耳机真实状态与记忆，只下发有差异的指令，避免多次状态跳变。"""
        tgt_ldac = bool(self.cfg.get("ldac", False))
        # 1) LDAC 有差异 → 先切 LDAC（硬件会断连并重置降噪），重连后补降噪
        if ld is not None and bool(ld) != tgt_ldac:
            self._log(f">> 恢复记忆: LDAC {'开' if tgt_ldac else '关'}（会断连，重连后自动补设降噪）")
            self._restore_stage = "await_reconnect"
            self.ops.set_ldac(tgt_ldac)
            # 兜底：若 LDAC 切换未导致断连（6 秒内无重连），直接补设降噪
            self.root.after(6000, self._fallback_restore_anc)
            return
        # 2) LDAC 已一致 → 只对齐降噪
        if self._anc_differs(m, l):
            self._log(">> 恢复记忆: 应用降噪档位")
            self._send_mem_anc()
        else:
            self._log("连接成功，设置与记忆一致")
        self.root.after(1500, self._end_restore)

    def _fallback_restore_anc(self):
        """LDAC 切换未触发重连时的兜底：直接补设降噪。"""
        if self._restore_stage == "await_reconnect":
            self._restore_stage = None
            if self.ops.alive():
                self._send_mem_anc()
            self.root.after(1500, self._end_restore)

    def _end_restore(self):
        self._restoring = False

    def _cancel_restore(self):
        """用户手动改了设置：终止未完成的记忆恢复（含 LDAC 断连补设流程），
        否则恢复流程会在几秒后把用户刚选的档位又覆盖回去，看起来像"切降噪很慢"。"""
        if self._restore_stage or self._restoring:
            self._restore_stage = None
            self._restoring = False
            self._log("已接管手动设置，取消自动恢复记忆")

    # ---------- 自启动 ----------
    def _is_autostart(self):
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY)
            v, _ = winreg.QueryValueEx(k, APP_NAME)
            winreg.CloseKey(k)
            return True
        except Exception:
            return False

    def _on_toggle_autostart(self):
        if self.var_auto.get():
            self._enable_autostart()
        else:
            self._disable_autostart()

    def _enable_autostart(self):
        # 打包成 exe 后直接指向 exe；脚本运行则用 pythonw 静默启动
        if getattr(sys, "frozen", False):
            cmd = f'"{sys.executable}" --autostart'
        else:
            pyw = sys.executable.replace("python.exe", "pythonw.exe")
            script = os.path.abspath(__file__)
            cmd = f'"{pyw}" "{script}" --autostart'
        try:
            import winreg
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY)
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
            winreg.CloseKey(k)
            self.var_auto.set(True)
            self._log("已开启开机自启（静默后台运行）")
        except Exception as e:
            self.var_auto.set(False)
            messagebox.showerror("自启失败", str(e))

    def _disable_autostart(self):
        try:
            import winreg
            winreg.DeleteValue(winreg.HKEY_CURRENT_USER, RUN_KEY, APP_NAME)
            self.var_auto.set(False)
            self._log("已关闭开机自启")
        except Exception:
            self.var_auto.set(False)
            self._log("取消自启（未发现记录）")

    # ---------- 托盘驻留 ----------
    def _on_close(self):
        # 关闭按钮 -> 隐藏到托盘（后台运行）
        self._hide_to_tray()

    def _hide_to_tray(self):
        # 托盘建不起来就别藏窗口：藏了又拿不出来，进程会变成"幽灵"
        if not self._ensure_tray():
            self._log("托盘不可用，保持窗口显示（请用界面上的「退出」关闭程序）")
            return
        self.root.withdraw()

    def _ensure_tray(self):
        if self.tray_icon:
            return True
        try:
            import pystray
            from PIL import Image
            img = Image.open(resource_path("ikf_icon.ico")).convert("RGB")
            img = img.resize((64, 64), Image.LANCZOS)
            menu = pystray.Menu(
                # 回调一律转回主线程执行，pystray 自己的线程不碰 Tk
                pystray.MenuItem("显示窗口", lambda *a: self._call(self._show_window_ui), default=True),
                pystray.MenuItem("连接", lambda *a: self._call(self.try_connect)),
                pystray.MenuItem("退出", lambda *a: self._call(self._quit)),
            )
            self.tray_icon = pystray.Icon(APP_NAME, img, "iKF-Nano 控制", menu)
            self.tray_icon.run_detached()
            self._log("已后台驻留到托盘（点击托盘图标可恢复）")
            return True
        except Exception as e:
            self._log(f"托盘初始化失败: {e}")
            return False

    def _show_window(self, icon=None, item=None):
        self._call(self._show_window_ui)

    def _show_window_ui(self):
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass
        self._log("窗口已恢复")

    def _quit(self, icon=None, item=None):
        """退出：先优雅断开 BLE（确认链路释放），再结束进程。

        这是"退出后耳机连不上、必须重启"的根治点：旧版直接 destroy 窗口，
        进程带着未释放的 BLE 连接消失，耳机仍以为连着电脑，拒绝后续连接。"""
        if self._quitting:
            return
        self._quitting = True
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        self._log("正在断开耳机连接，释放蓝牙链路 ...")

        def _worker():
            # 断开要等几秒，放后台线程，避免界面卡死
            self.ops.shutdown()
            self._call(self._destroy_once)   # 不能从工作线程直接碰 Tk

        threading.Thread(target=_worker, daemon=True).start()
        self.root.after(8000, self._destroy_once)   # 兜底：最长等 8 秒强制退出

    def _destroy_once(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---------- 消息泵 ----------
    def _log(self, msg):
        self.q.put(("log", msg))

    def _call(self, fn):
        """把要在主线程执行的动作丢进队列。

        托盘菜单的回调跑在 pystray 自己的线程里，直接碰 Tk 控件是未定义行为
        （轻则点了没反应，重则整个界面卡死/崩溃）。"""
        self.q.put(("call", fn))

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "call":
                    try:
                        payload()
                    except Exception as e:
                        self._append_log(f"后台动作失败: {type(e).__name__}: {e}")
                elif kind == "state":
                    conn = payload
                    self.btn_reconn.config(state="normal")
                    if conn:
                        self._reconn_backoff = 0   # 连上了，重置退避计数
                        self._manual_retry = False
                    self.lbl_state.config(
                        text="● 控制通道：已连接" if conn else "● 控制通道：未连接",
                        foreground="green" if conn else "gray")
                    if conn:
                        self._on_connected()
                    elif self._manual_retry:
                        # 用户点过重连，但被上一次尝试挡掉了：这次失败后自动补一次
                        self._manual_retry = False
                        self._log(">> 自动补一次手动重连 ...")
                        self.root.after(1200, self.try_connect)
                elif kind == "status":
                    m, l, ld, bt = payload
                    self._on_status(m, l, ld, bt)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _render_status(self, m, l, ld, bt):
        # 同步界面勾选到耳机真实状态（程序 set 不会触发 command，安全）
        if m == 1:
            s = f"降噪模式 : 降噪-{LEVEL_NAME.get(l, l)}"
            self.mode_var.set("anc")
            ivl = {0: "adaptive", 1: "light", 2: "balanced", 3: "deep"}
            if l in ivl:
                self.level_var.set(ivl[l])
        elif m == 2:
            s = "降噪模式 : 正常 (降噪关闭)"
            self.mode_var.set("off")
        elif m == 3:
            s = "降噪模式 : 通透"
            self.mode_var.set("transparency")
        else:
            s = f"降噪模式 : 0x{m:02X}"
        if ld is not None:
            self.ldac_var.set(ld == 1)
        s += f"\nLDAC     : {'开' if ld == 1 else ('关' if ld == 0 else '?')}"
        if bt is None:
            bt_txt = "?"
        elif bt == 100:
            bt_txt = "不支持（固件固定回报 100）"
        else:
            bt_txt = f"{bt} %"
        s += f"\n电量     : {bt_txt}"
        self.var_status.set(s)
        # 把真实状态写回记忆配置，保证“记忆”始终与耳机实际一致（重启后能正确恢复）
        self._sync_cfg_to_real(m, l, ld)

    def _sync_cfg_to_real(self, m, l, ld):
        # 恢复记忆中：读到的 LDAC 重置/降噪补设等中间态不写回配置，
        # 避免把用户要的降噪记忆（如重度）被临时"off"覆盖，造成开机档位来回跳
        if self._restoring:
            return
        ivl = {0: "adaptive", 1: "light", 2: "balanced", 3: "deep"}
        if m == 1:
            mode, level = "anc", ivl.get(l, self.cfg.get("level", "deep"))
        elif m == 2:
            mode, level = "off", self.cfg.get("level", "deep")
        elif m == 3:
            mode, level = "transparency", self.cfg.get("level", "deep")
        else:
            return
        changed = False
        if mode != self.cfg.get("mode"):
            self.cfg["mode"] = mode; changed = True
        if m == 1 and level != self.cfg.get("level"):
            self.cfg["level"] = level; changed = True
        if ld is not None and bool(ld) != bool(self.cfg.get("ldac", False)):
            self.cfg["ldac"] = bool(ld); changed = True
        if changed:
            save_config(self.cfg)

    def _append_log(self, msg):
        log_file_line(msg)
        self.log.config(state="normal")
        self.log.insert("end", msg + "\n")
        # 日志框只增不删，长时间挂机（如耳机不在范围反复重连）内存会缓慢增长：
        # 超过 2000 行就一次性删掉最旧的 1000 行，批量删避免每行都做一次删除操作
        try:
            lines = int(float(self.log.index("end-1c")))   # 当前总行数
            if lines > 2000:
                self.log.delete("1.0", f"{lines - 1000}.0")
        except Exception:
            pass   # 文本控件异常不影响日志本身
        self.log.see("end")
        self.log.config(state="disabled")


def main():
    autostart = "--autostart" in sys.argv
    if not acquire_single_instance():
        # 已有实例：自启场景静默退出，手动双击则把它叫出来，绝不新起一份去抢蓝牙链路
        if not autostart and not focus_existing_window():
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo("iKF-Nano 控制",
                                "程序已经在后台运行了。\n请看任务栏右下角的托盘图标，双击可打开窗口。")
            r.destroy()
        return
    root = tk.Tk()
    IKFPanel(root, autostart=autostart)
    root.mainloop()

if __name__ == "__main__":
    main()