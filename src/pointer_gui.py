# -*- coding: utf-8 -*-
r"""指针缩放 —— 图形界面（v1.1 新版面）

线程模型
--------
   主线程    tkinter 界面（tkinter 必须独占主线程）
   钩子线程  SetWindowsHookEx + RegisterHotKey + 消息循环
   动画线程  尺寸缓动（Animator 自带）
   托盘线程  通知栏图标的消息循环（开了「后台运行」才有）

界面**不做任何跨线程回调**：tkinter 不是线程安全的，从钩子线程里调 after()
或改控件迟早会崩。统一用 after() 在主线程轮询读状态，简单且稳。
托盘线程同理：它只往 actions 队列丢 "show" / "quit"，主线程轮询处理。

布局
----
   头部          标题 + 副标题 + 日间/夜间切换 + 状态胶囊
   状态卡        当前字号大字、进度条、启用 / 窗口置顶开关
   大小卡        平时大小、按下大小
   动画卡        按下时长、松开时长、帧率
   曲线卡        两条曲线、回弹强度、尺寸轨迹预览图
   触发按键卡    分段选择器
   底部          按钮 + 一行操作反馈

外观层在 `pz_ui.py`：颜色/圆角/自绘控件都在那儿，本文件只管排布和取值。
所有普通 tk 控件都经 `_lbl()` / `_frm()` 创建，它们会向 UI 登记颜色键，
换主题时统一回填。

用法
----
    pythonw pointer_gui.py
    python  pointer_gui.py --config ..\\pointer-zoom.ini
"""

import argparse
import ctypes
import os
import queue
import sys
import time
import tkinter as tk
from tkinter import ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pointer_zoom as pz   # noqa: E402
import pz_tray              # noqa: E402
import pz_ui as ui           # noqa: E402

VERSION = "1.2.0"
SUBTITLE = "按下鼠标时动画缩放系统光标"

CARD_W = 528                 # 卡片初始宽度（窗口可拖宽，卡片会跟着拉伸）
MIN_W = 620                  # 窗口最小宽：卡片 + 内边距 + 滚动条
MIN_H = 440                  # 窗口最小高

CURVES = sorted(pz.CURVES.keys())
TRIGGERS = [("left", "左键"), ("right", "右键"),
            ("middle", "中键"), ("both", "左右键")]

HINT = {
    "linear": "匀速",
    "ease_out_quad": "快出慢停",
    "ease_out_cubic": "减速明显",
    "ease_out_quart": "一按到位",
    "ease_out_expo": "瞬间到达",
    "ease_out_back": "冲过头再弹回",
    "ease_in_out_back": "两端回弹",
    "ease_out_elastic": "橡皮筋抖动",
    "ease_out_bounce": "落地弹跳",
    "ease_in_out_cubic": "两头慢中间快",
    "ease_out_quint": "减速最利落",
    "ease_out_sine": "轻柔减速",
    "ease_in_out_sine": "Apple 式两头柔",
    "smootherstep": "最平滑无感",
    "material_emphasized": "MD3 标准",
    "material_decelerate": "MD3 减速",
    "css_ease": "浏览器默认",
}


class ZoomGui:
    def __init__(self, root, cfg, cfg_path):
        self.root = root
        self.cfg_path = cfg_path
        self.cfg = dict(cfg)
        self.app = pz.PointerZoom(self.cfg)
        self.hook_thread = None
        self._save_job = None
        self._hook_error_reported = False
        self._shutting_down = False
        self._hide_hinted = False     # 首次藏进托盘时弹一次气泡提示
        # 窗口动效：淡入淡出 / 平滑滚动的 after 句柄（同一时刻只留一个）
        self._fade_job = None
        self._fade_token = 0
        self._scroll_job = None
        self._tick_job = None
        self._open_job = None
        self._bar_frac = 0.0          # 状态条当前显示的比例（平滑跟随真实值）
        # 托盘：线程只往队列丢字符串，主线程 _tick 里轮询处理
        self.tray = None
        self.tray_actions = queue.Queue()
        self.ui = ui.UI(root, "light")

        root.title("指针缩放 " + VERSION)
        root.resizable(True, True)
        self.ui.reg(root, bg="bg")
        self._style_ttk()

        self._build()
        self._start_engine()
        if self.cfg.get("close_to_tray"):
            self._ensure_tray()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._tick_job = root.after(60, self._tick)
        self._center()
        self._play_open_anim()

    # ------------------------------------------------------------ 小工具

    def _frm(self, parent, bg="bg"):
        """建一个会跟随换主题的 Frame。"""
        return self.ui.reg(tk.Frame(parent), bg=bg)

    def _lbl(self, parent, text, fg="text", bg="bg", font="f_label",
             anchor="w", **kw):
        """建一个会跟随换主题的 Label。"""
        w = tk.Label(parent, text=text, font=getattr(self.ui, font),
                     anchor=anchor, **kw)
        return self.ui.reg(w, bg=bg, fg=fg)

    def _style_ttk(self):
        """只用了 Combobox，把它压平成扁平观感。

        下拉列表（popdown）不吃 ttk 样式，走 option 数据库，得单独给色，
        否则深色主题下展开是一块白板。
        """
        p = self.ui.pal
        try:
            st = ttk.Style()
            if "clam" in st.theme_names():
                st.theme_use("clam")
            st.configure("TCombobox", padding=5, arrowsize=14)
            st.map("TCombobox",
                   fieldbackground=[("readonly", "!disabled", p["card_alt"])],
                   background=[("readonly", "!disabled", p["card"])],
                   foreground=[("readonly", "!disabled", p["text"])])
            self.root.option_add("*TCombobox*Listbox.background", p["card"])
            self.root.option_add("*TCombobox*Listbox.foreground", p["text"])
            # 展开列表的字体也归入全局衬线
            self.root.option_add("*TCombobox*Listbox.font", self.ui.f_label)
            self.root.option_add("*TCombobox*Listbox.selectBackground",
                                 p["accent"])
            self.root.option_add("*TCombobox*Listbox.selectForeground",
                                 p["on_accent"])
            self.root.option_add("*TCombobox*Listbox.bordercolor", p["border"])
            self.root.option_add("*TCombobox*Listbox.relief", "flat")
        except Exception:
            pass

    def _center(self):
        root = self.root
        root.update_idletasks()
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        w = max(MIN_W, min(root.winfo_reqwidth(), sw - 60))
        h = max(MIN_H, min(root.winfo_reqheight(), sh - 140))
        root.minsize(MIN_W, MIN_H)
        root.resizable(True, True)
        root.geometry("%dx%d" % (w, h))
        # 显式给过一次尺寸后，tkinter 就不再自动跟随内容伸缩了；
        # 之后内容变高由滚动区兜底，不会和用户拖拽窗口打架。
        root.update_idletasks()
        root.geometry("+%d+%d" % (max(0, (sw - w) // 2),
                                  max(0, (sh - h) // 4)))

    # ------------------------------------------------------------ 窗口动效

    def _set_alpha(self, a):
        """窗口整体透明度。Windows 支持 -alpha；某些环境不支持就静默跳过。"""
        try:
            self.root.attributes("-alpha", max(0.0, min(1.0, a)))
        except Exception:
            pass

    def _fade_to(self, end, ms, on_done=None):
        """把窗口淡到 end（0..1）。用 token 作废旧动画，随时可打断。"""
        self._fade_token += 1
        token = self._fade_token
        if self._fade_job is not None:
            try:
                self.root.after_cancel(self._fade_job)
            except Exception:
                pass
            self._fade_job = None
        try:
            start = float(self.root.attributes("-alpha"))
        except Exception:
            start = 1.0
        if ms <= 0 or abs(end - start) < 0.01:
            self._set_alpha(end)
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            return
        dur = ms / 1000.0
        t0 = time.perf_counter()

        def step():
            self._fade_job = None
            if token != self._fade_token:
                return                  # 被更新的动画接管了
            try:
                if not self.root.winfo_exists():
                    return
            except tk.TclError:
                return                  # 窗口已经销毁（_shutdown 抢先了）
            t = (time.perf_counter() - t0) / dur
            if t >= 1.0:
                self._set_alpha(end)
                if on_done:
                    try:
                        on_done()
                    except Exception:
                        pass
                return
            self._set_alpha(start + (end - start) * (1 - (1 - t) ** 3))
            try:
                self._fade_job = self.root.after(12, step)
            except tk.TclError:
                pass

        step()

    def _play_open_anim(self):
        """开场：从全透明淡入。比「啪」地一下出现柔和得多。"""
        try:
            self.root.attributes("-alpha", 0.0)
        except Exception:
            return                      # 不支持透明度就正常显示
        self._open_job = self.root.after(30, lambda: self._fade_to(1.0, 240))

    def _hide_to_tray(self):
        """淡出后再藏进通知栏；藏好把 alpha 复原，下次显示才有得淡入。"""
        def done():
            try:
                self.root.withdraw()
            except tk.TclError:
                pass
            self._set_alpha(1.0)

        self._fade_to(0.0, 110, done)

    def _card(self, pady=0):
        """建一张卡片，并把它的高度变化上报给滚动区。"""
        card = ui.Card(self.viewport, self.ui, width=CARD_W,
                       on_fit=self._update_scrollregion)
        card.pack(fill="x", pady=(pady, 0))
        return card

    # ------------------------------------------------------------ 滚动区

    def _update_scrollregion(self, *_a):
        if getattr(self, "scroll", None) is None:
            return
        self.scroll.configure(scrollregion=self.scroll.bbox("all"))
        # canvas 的"期望高度"跟上内容，初始窗口尺寸才能按内容定
        self.scroll.configure(height=max(120, self.viewport.winfo_reqheight()))

    def _on_scroll_resize(self, _evt):
        w = self.scroll.winfo_width()
        if w > 1:
            # 卡片宽度跟着 canvas 走，窗口拖多宽卡片就多宽
            self.scroll.itemconfigure(self._scroll_win, width=w)
        self._update_scrollregion()

    def _on_wheel(self, evt):
        # Windows 滚轮一档 delta=120；用固定档数而不是 delta/120，
        # 不然小 delta 的触摸板会除出 0 滚不动
        try:
            first, last = self.scroll.yview()
        except tk.TclError:
            return "break"
        span = last - first
        if span >= 0.999:
            return "break"                  # 内容没超出视口
        step = max(0.04, span * 0.55)       # 一档滚半屏多一点，带缓动
        self._scroll_to(first - step if evt.delta > 0 else first + step)
        return "break"

    def _scroll_to(self, target):
        """平滑滚到 yview 比例 target。和窗口淡入同一套：可打断、销毁自停。"""
        try:
            first, last = self.scroll.yview()
        except tk.TclError:
            return
        span = last - first
        target = max(0.0, min(max(0.0, 1.0 - span), target))
        if self._scroll_job is not None:
            try:
                self.root.after_cancel(self._scroll_job)
            except Exception:
                pass
            self._scroll_job = None
        start = first
        if abs(target - start) < 1e-4:
            return
        t0 = time.perf_counter()
        dur = 0.15

        def step():
            self._scroll_job = None
            try:
                if not self.scroll.winfo_exists():
                    return
            except tk.TclError:
                return
            t = (time.perf_counter() - t0) / dur
            if t >= 1.0:
                try:
                    self.scroll.yview_moveto(target)
                except tk.TclError:
                    pass
                return
            v = start + (target - start) * (1 - (1 - t) ** 3)
            try:
                self.scroll.yview_moveto(v)
            except tk.TclError:
                return
            try:
                self._scroll_job = self.root.after(12, step)
            except tk.TclError:
                pass

        step()

    def _build_scroller(self, parent):
        """中间的可滚动区：一个 Canvas 里装着 viewport Frame。

        头部和底部按钮留在滚动区外面（固定不动），滚的只有中间那排卡片。
        """
        self.scroll = tk.Canvas(parent, bg=self.ui.pal["bg"],
                                highlightthickness=0, bd=0)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.ui.reg(self.scroll, bg="bg")
        self.scrollbar = ui.Scrollbar(parent, self.ui,
                                      command=self.scroll.yview)
        self.scrollbar.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        self.scroll.configure(yscrollcommand=self.scrollbar.set)

        self.viewport = self._frm(parent, "bg")
        self._scroll_win = self.scroll.create_window(0, 0,
                                                    window=self.viewport,
                                                    anchor="nw")
        self.scroll.bind("<Configure>", self._on_scroll_resize)
        self.viewport.bind("<Configure>",
                           lambda _e: self._update_scrollregion())
        # Tk 的事件**不会**从子控件冒泡到父 Frame —— 绑在 viewport 上只有
        # 指针正好落在卡片之间的空隙才生效，落在卡片上完全收不到（卡片盖住了
        # 视口绝大部分面积，等于滚轮失灵）。绑到顶层窗口才行：每个子控件的
        # bindtags 链里都有顶层窗口，滚轮落在窗口内任何位置都能收到。
        # 下拉框展开后的 popdown 是独立 Toplevel，不受影响，滚它自己的列表。
        self.root.bind("<MouseWheel>", self._on_wheel)
        self.scroll.bind("<MouseWheel>", self._on_wheel)
        for w in (self.viewport, self.scroll):
            w.bind("<Prior>", lambda _e: self.scroll.yview_scroll(-1, "pages"))
            w.bind("<Next>", lambda _e: self.scroll.yview_scroll(1, "pages"))
            w.bind("<Home>", lambda _e: self.scroll.yview_moveto(0.0))
            w.bind("<End>", lambda _e: self.scroll.yview_moveto(1.0))

    # ------------------------------------------------------------ 界面构建

    def _build(self):
        p = self.ui.pal
        outer = self._frm(self.root)
        outer.pack(fill="both", expand=True, padx=14, pady=14)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        # ---------------- 头部（固定，不随内容滚动）----------------
        head = self._frm(outer)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        left = self._frm(head)
        left.pack(side="left", anchor="w")
        self._lbl(left, "指针缩放", fg="text", font="f_title").pack(anchor="w")
        self._lbl(left, "v%s  ·  %s" % (VERSION, SUBTITLE), fg="text2",
                  font="f_sub").pack(anchor="w")

        right = self._frm(head)
        right.pack(side="right", anchor="e")
        self.var_theme = tk.StringVar(value="light")
        ui.Segmented(right, self.ui, [("light", "日间"), ("dark", "夜间")],
                     self.var_theme, command=self._on_theme_change,
                     bg="bg").pack(anchor="e")

        # ---------------- 中间：可滚动的卡片区 ----------------
        mid = self._frm(outer)
        mid.grid(row=1, column=0, columnspan=2, sticky="nsew")
        mid.rowconfigure(0, weight=1)
        mid.columnconfigure(0, weight=1)
        self._build_scroller(mid)

        # ---------------- 状态 ----------------
        card = self._card()
        self._build_status(card)
        card.fit()

        # ---------------- 大小 ----------------
        card = self._card(pady=10)
        self._build_size(card)
        card.fit()

        # ---------------- 动画 ----------------
        card = self._card(pady=10)
        self._build_anim(card)
        card.fit()

        # ---------------- 曲线 ----------------
        card = self._card(pady=10)
        self._build_curve(card)
        card.fit()

        # ---------------- 触发按键 ----------------
        card = self._card(pady=10)
        self._build_trigger(card)
        card.fit()

        # ---------------- 底部（固定，不随内容滚动）----------------
        foot = self._frm(outer)
        foot.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))

        row = self._frm(foot)
        row.pack(fill="x")
        ui.Button(row, self.ui, "试一下", command=self.preview,
                  kind="secondary", bg="bg").pack(side="left")
        ui.Button(row, self.ui, "恢复原始大小", command=self.reset,
                  kind="secondary", bg="bg").pack(side="left", padx=(8, 0))
        ui.Button(row, self.ui, "退出", command=self.on_close,
                  kind="ghost", bg="bg").pack(side="right")
        ui.Button(row, self.ui, "保存配置", command=self.save_now,
                  kind="primary", bg="bg").pack(side="right", padx=(0, 8))

        self.lbl_footer = self._lbl(foot, "", fg="text2", font="f_small")
        self.lbl_footer.pack(fill="x", pady=(8, 0))

        self._update_scrollregion()

    # ---- 状态卡 ----

    def _build_status(self, card):
        u = self.ui
        p = u.pal
        inner = card.inner
        inner.columnconfigure(1, weight=1)

        num = self._frm(inner, bg="card")
        num.grid(row=0, column=0, rowspan=2, sticky="w")
        self.var_current = tk.StringVar(value="--")
        big = tk.Label(num, textvariable=self.var_current, font=self.ui.f_big,
                       bg=p["card"], fg=p["text"], anchor="sw")
        self.ui.reg(big, bg="card", fg="text")
        big.pack(side="left")
        self._lbl(num, "px", fg="text2", bg="card", font="f_num",
                  anchor="sw").pack(side="left", pady=(0, 8))

        self.var_hint = tk.StringVar(value="")
        hint = self._lbl(inner, "", fg="text2", bg="card", font="f_small")
        hint.grid(row=0, column=1, sticky="sw", padx=(16, 0))
        hint.configure(textvariable=self.var_hint)

        self.bar = self.ui.reg(
            tk.Canvas(inner, height=8, highlightthickness=0, bd=0), bg="card")
        self.bar.grid(row=1, column=1, sticky="ew", padx=(16, 0))
        self.bar.bind("<Configure>", lambda _e: self._draw_bar())

        self.var_state = tk.StringVar(value="")
        pill = ui.StatusPill(inner, u, self.var_state, kind="green")
        pill.grid(row=0, column=2, rowspan=2, sticky="e", padx=(16, 0))
        pill.configure(width=96)

        sep = self.ui.reg(tk.Frame(inner, height=1), bg="border")
        sep.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(14, 0))

        # 两个开关并排放，省一行高度
        row = self._frm(inner, bg="card")
        row.grid(row=3, column=0, columnspan=3, sticky="w", pady=(14, 0))
        self.var_enabled = tk.BooleanVar(value=self.cfg["enabled"])
        ui.Switch(row, u, self.var_enabled, command=self._on_toggle_enabled
                  ).pack(side="left")
        self._lbl(row, "启用", fg="text", bg="card").pack(side="left",
                                                          padx=(8, 0))

        self.var_top = tk.BooleanVar(value=bool(self.cfg.get("topmost", True)))
        ui.Switch(row, u, self.var_top,
                  command=self._on_toggle_top).pack(side="left",
                                                    padx=(26, 0))
        self.root.attributes("-topmost", self.var_top.get())
        self._lbl(row, "窗口置顶", fg="text2", bg="card").pack(side="left",
                                                               padx=(8, 0))

        self.var_tray = tk.BooleanVar(value=bool(self.cfg.get(
            "close_to_tray")))
        ui.Switch(row, u, self.var_tray, command=self._on_toggle_tray
                  ).pack(side="left", padx=(26, 0))
        self._lbl(row, "后台运行", fg="text2", bg="card").pack(side="left",
                                                              padx=(8, 0))

        card.caption("后台运行：点 × 关闭窗口时不退出，缩到通知栏；"
                     "左键点托盘图标显示 / 隐藏窗口，右键菜单可退出"
                     ).grid(row=4, column=0, columnspan=3, sticky="w",
                            pady=(10, 0))

    # ---- 大小卡 ----

    def _build_size(self, card):
        card.title("大小").grid(row=0, column=0, sticky="w", pady=(0, 10))
        card.inner.columnconfigure(1, weight=1)

        self.var_idle = tk.IntVar(value=self.cfg["idle_size"])
        self._slider_row(card, 1, "平时", 1, pz.SIZE_MAX, self.var_idle,
                         "px", self._on_size_change)
        self.var_click = tk.IntVar(value=self.cfg["click_size"])
        self._slider_row(card, 2, "按下", 1, pz.SIZE_MAX, self.var_click,
                         "px", self._on_size_change)

        card.caption("平时 = 不点击时的大小；按下 = 按住鼠标时缩小到的大小"
                     ).grid(row=3, column=0, columnspan=4, sticky="w",
                            pady=(10, 0))

    # ---- 动画卡 ----

    def _build_anim(self, card):
        card.title("动画").grid(row=0, column=0, sticky="w", pady=(0, 10))
        card.inner.columnconfigure(1, weight=1)

        self.var_press_ms = tk.IntVar(value=self.cfg["press_ms"])
        self._slider_row(card, 1, "按下", 0, 800, self.var_press_ms, "ms",
                         self._on_anim_change)
        self.var_release_ms = tk.IntVar(value=self.cfg["release_ms"])
        self._slider_row(card, 2, "松开", 0, 800, self.var_release_ms, "ms",
                         self._on_anim_change)
        self.var_fps = tk.IntVar(value=self.cfg["fps"])
        self._slider_row(card, 3, "帧率", 10, 144, self.var_fps, "fps",
                         self._on_anim_change)

    # ---- 曲线卡 ----

    def _build_curve(self, card):
        inner = card.inner
        card.title("缓动曲线").grid(row=0, column=0, columnspan=4,
                                    sticky="w", pady=(0, 10))
        inner.columnconfigure(1, weight=1)

        for row, key, who in ((1, "press_curve", "按下"),
                              (2, "release_curve", "松开")):
            card.text_label(who).grid(row=row, column=0, sticky="w",
                                      padx=(0, 10))
            var = tk.StringVar(value=self.cfg[key])
            cb = ttk.Combobox(inner, textvariable=var, values=CURVES,
                              state="readonly", width=24, font=self.ui.f_label)
            cb.grid(row=row, column=1, sticky="w")
            cb.bind("<<ComboboxSelected>>",
                    lambda _e: self._on_curve_change())
            hint = self._lbl(inner, "", fg="text3", bg="card", font="f_small")
            hint.grid(row=row, column=2, columnspan=2, sticky="w",
                      padx=(12, 0))
            var.trace_add("write", lambda *_a: self._refresh_curve_hints())
            if row == 1:
                self.var_press_curve = var
                self.lbl_press_hint = hint
            else:
                self.var_release_curve = var
                self.lbl_release_hint = hint

        self.var_strength = tk.DoubleVar(value=self.cfg["strength"])
        self._slider_row(card, 3, "回弹强度", 1.0, 3.0, self.var_strength, "",
                         self._on_curve_change, is_int=False,
                         entry_col=3, suffix_col=None)

        self.canvas = self.ui.reg(
            tk.Canvas(inner, height=152, highlightthickness=1), bg="card")
        self.canvas.configure(highlightbackground=self.ui.c("border"))
        self.canvas.grid(row=4, column=0, columnspan=4, sticky="ew",
                         pady=(12, 0))
        self.canvas.bind("<Configure>", lambda _e: self.draw_preview())

    # ---- 触发按键卡 ----

    def _build_trigger(self, card):
        card.title("触发按键").grid(row=0, column=0, sticky="w",
                                    pady=(0, 10))
        card.inner.columnconfigure(1, weight=1)
        self.var_trigger = tk.StringVar(value=self.cfg["trigger"])
        ui.Segmented(card.inner, self.ui, TRIGGERS, self.var_trigger,
                     command=self._on_trigger_change,
                     height=32).grid(row=1, column=0, sticky="w")
        card.caption("按住鼠标哪个键时触发缩小"
                     ).grid(row=2, column=0, columnspan=4, sticky="w",
                            pady=(8, 0))

    # ---- 滑块行 ----

    def _slider_row(self, card, row, label, lo, hi, var, suffix, callback,
                    is_int=True, entry_col=2, suffix_col=3):
        parent = card.inner
        card.text_label(label).grid(row=row, column=0, sticky="w",
                                    padx=(0, 10), pady=(5, 0))
        ui.Slider(parent, self.ui, var, lo, hi, is_int=is_int,
                  command=callback).grid(row=row, column=1, sticky="ew",
                                         pady=(5, 0))
        ui.ValueEntry(parent, self.ui, var, is_int=is_int, on_commit=callback,
                      width=5).grid(row=row, column=entry_col, sticky="w",
                                    padx=(10, 0) if entry_col == 2 else 0,
                                    pady=(5, 0))
        if suffix and suffix_col is not None:
            self._lbl(parent, suffix, fg="text2", bg="card", font="f_small"
                      ).grid(row=row, column=suffix_col, sticky="w",
                             padx=(4, 0), pady=(5, 0))

    # ------------------------------------------------------------ 引擎控制

    def _start_engine(self):
        self.app.start()
        self.hook_thread = pz.HookThread(self.app)
        self.hook_thread.start()
        # 快捷键退出（Ctrl+Alt+Q）只在钩子线程里发 WM_QUIT，界面收不到 ——
        # 挂个回调，让它走主线程的完整退出流程（存配置、摘托盘、关窗口）
        self.app.quit_callback = lambda: self.tray_actions.put("quit")

    # ------------------------------------------------------------ 托盘

    def _ensure_tray(self):
        """确保托盘图标在。建失败不致命（比如 explorer 没起来），降级运行。"""
        if self.tray is not None:
            return
        try:
            tray = pz_tray.TrayIcon(self.tray_actions)
            if tray.start():
                self.tray = tray
                return
        except Exception:
            pass
        self.tray = None
        try:
            self._flash("通知栏图标创建失败，后台运行暂不可用")
        except Exception:
            pass

    def _drop_tray(self):
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None

    def _drain_tray(self):
        """把托盘线程丢来的动作在主线程里处理掉。"""
        acts = []
        while True:
            try:
                acts.append(self.tray_actions.get_nowait())
            except queue.Empty:
                break
        for act in acts:
            if act == "show":
                self._show_window()
            elif act == "toggle":
                try:
                    visible = bool(self.root.winfo_viewable())
                except tk.TclError:
                    return          # 窗口刚被销毁
                if visible:
                    self._hide_to_tray()
                else:
                    self._show_window()
            elif act == "quit":
                self._shutdown()

    def _show_window(self):
        self.root.deiconify()
        self._set_alpha(0.0)            # 从透明淡入，避免「闪」地蹦出来
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass
        self._fade_to(1.0, 170)

    # ------------------------------------------------------------ 事件处理

    def _apply(self):
        """把界面上的值同步进配置对象，并立刻生效。"""
        c = self.cfg
        c["idle_size"] = max(pz.SIZE_MIN, min(pz.SIZE_MAX, self.var_idle.get()))
        c["click_size"] = max(pz.SIZE_MIN,
                              min(pz.SIZE_MAX, self.var_click.get()))
        c["press_ms"] = max(0, self.var_press_ms.get())
        c["release_ms"] = max(0, self.var_release_ms.get())
        c["fps"] = max(10, min(144, self.var_fps.get()))
        c["press_curve"] = self.var_press_curve.get()
        c["release_curve"] = self.var_release_curve.get()
        c["strength"] = round(self.var_strength.get(), 2)
        c["trigger"] = self.var_trigger.get()
        c["enabled"] = self.var_enabled.get()
        c["close_to_tray"] = bool(self.var_tray.get())
        c["topmost"] = bool(self.var_top.get())
        self.app.anim.fps = c["fps"]
        # broadcast 没有对应的界面控件，但要原样透传给动画线程
        c["broadcast"] = c.get("broadcast", pz.BROADCAST_NONE)
        self.app.anim.broadcast = c["broadcast"]
        self._schedule_save()

    def _on_size_change(self):
        self._apply()
        # 没按住时，平时大小要立刻体现在指针上
        if not self.app.pressed:
            self.app.anim.snap(self.cfg["idle_size"] if self.app.enabled
                               else self.app.original)
        self.draw_preview()

    def _on_anim_change(self):
        self._apply()
        self.draw_preview()

    def _on_curve_change(self):
        self._apply()
        self._refresh_curve_hints()
        self.draw_preview()

    def _on_trigger_change(self):
        self._apply()

    def _on_toggle_enabled(self):
        self.app.enabled = self.var_enabled.get()
        self._apply()
        if self.app.enabled:
            self.app.anim.snap(self.cfg["idle_size"])
        else:
            self.app.pressed = False
            self.app.anim.snap(self.app.original)

    def _on_toggle_top(self):
        self.root.attributes("-topmost", self.var_top.get())
        self._apply()

    def _on_toggle_tray(self):
        self._apply()
        if self.cfg["close_to_tray"]:
            self._ensure_tray()
        else:
            self._drop_tray()

    def _on_theme_change(self):
        self.ui.set_theme(self.var_theme.get())
        self._style_ttk()
        self.canvas.configure(highlightbackground=self.ui.c("border"))
        self.draw_preview()
        self._draw_bar()

    def _refresh_curve_hints(self):
        self.lbl_press_hint.config(
            text=HINT.get(self.var_press_curve.get(), ""))
        self.lbl_release_hint.config(
            text=HINT.get(self.var_release_curve.get(), ""))

    # ------------------------------------------------------------ 操作

    def preview(self):
        """跑一遍按下 + 松开的完整动画，不用真的点鼠标。"""
        self._apply()
        c = self.cfg
        self.app.pressed = False
        self.app.anim.goto(c["idle_size"], c["release_ms"],
                           c["release_curve"], c["strength"])
        self.root.after(c["release_ms"] + 120,
                        lambda: self.app.anim.goto(
                            c["click_size"], c["press_ms"],
                            c["press_curve"], c["strength"]))
        self.root.after(c["release_ms"] + c["press_ms"] + 320,
                        lambda: self.app.anim.goto(
                            c["idle_size"], c["release_ms"],
                            c["release_curve"], c["strength"]))

    def reset(self):
        self.app.pressed = False
        self.app.anim.snap(self.app.original)
        self._flash("已恢复原始大小 %dpx" % self.app.original)

    def save_now(self):
        self._apply()
        pz.save_config(self.cfg_path, self.cfg)
        self._flash("配置已保存到 %s" % os.path.basename(self.cfg_path))

    def _schedule_save(self):
        if self._save_job:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(800, self._auto_save)

    def _auto_save(self):
        self._save_job = None
        pz.save_config(self.cfg_path, self.cfg)

    def _flash(self, text):
        self.lbl_footer.config(text=text)
        self.root.after(2500, lambda: self.lbl_footer.config(text=""))

    # ------------------------------------------------------------ 曲线预览

    def draw_preview(self):
        cv = self.canvas
        cv.delete("all")
        u = self.ui
        p = u.pal

        w = cv.winfo_width()
        h = cv.winfo_height()
        if w <= 1:
            w = 452
        if h <= 1:
            h = 152
        left, right = 40, w - 14
        top, bottom = 14, h - 24

        c = self.cfg
        press_ms = max(1, c["press_ms"])
        release_ms = max(1, c["release_ms"])
        span = max(press_ms, release_ms)

        def sample(curve_name, ms, frm, to):
            fn = pz.CURVES.get(curve_name, pz.CURVES["linear"])
            pts = []
            steps = max(12, int(ms / 6))
            for i in range(steps + 1):
                t = i / steps
                size = frm + (to - frm) * fn(t)
                pts.append((t * ms, max(pz.SIZE_FLOOR,
                                        min(pz.SIZE_MAX, size))))
            return pts

        press = sample(c["press_curve"], press_ms, c["idle_size"],
                       c["click_size"])
        release = sample(c["release_curve"], release_ms, c["click_size"],
                         c["idle_size"])
        all_sizes = [s for _, s in press] + [s for _, s in release]
        lo = min(all_sizes) - 5
        hi = max(all_sizes) + 5
        if hi - lo < 12:
            lo, hi = lo - 6, hi + 6

        def px(t_ms, size):
            x = left + (t_ms / span) * (right - left)
            y = bottom - (size - lo) / (hi - lo) * (bottom - top)
            return x, y

        # 网格 + 坐标轴
        for i in (1, 2, 3):
            y = bottom - i * (bottom - top) / 4.0
            cv.create_line(left, y, right, y, fill=p["border"])
        cv.create_line(left, top, left, bottom, fill=p["border"])
        cv.create_line(left, bottom, right, bottom, fill=p["border"])

        cv.create_text(left - 8, top, text="%.0f" % hi, anchor="e",
                       fill=p["text3"], font=u.f_axis)
        cv.create_text(left - 8, bottom, text="%.0f" % lo, anchor="e",
                       fill=p["text3"], font=u.f_axis)
        cv.create_text(left, h - 9, text="0ms", anchor="w",
                       fill=p["text3"], font=u.f_axis)
        cv.create_text(right, h - 9, text="%.0fms" % span, anchor="e",
                       fill=p["text3"], font=u.f_axis)

        # 面积 + 曲线
        for pts, key in ((press, "press"), (release, "release")):
            color = p[key]
            soft = ui.tint(color, p["card"], 0.90)
            flat = [coord for (t, s) in pts for coord in px(t, s)]
            x_first, y_first = px(*pts[0])
            x_last, y_last = px(*pts[-1])
            cv.create_polygon(flat + [x_last, bottom, x_first, bottom],
                              fill=soft, outline="")
            cv.create_line(*flat, fill=color, width=2, smooth=True,
                           capstyle=tk.ROUND, joinstyle=tk.ROUND)
            for x, y in ((x_first, y_first), (x_last, y_last)):
                cv.create_oval(x - 3.2, y - 3.2, x + 3.2, y + 3.2,
                               fill=color, outline=p["card"], width=1.2)

        # 图例
        lx = right - 92
        cv.create_line(lx, 14, lx + 14, 14, fill=p["press"], width=2)
        cv.create_text(lx + 19, 14, text="按下", anchor="w", fill=p["text2"],
                       font=u.f_small)
        cv.create_line(lx, 28, lx + 14, 28, fill=p["release"], width=2)
        cv.create_text(lx + 19, 28, text="松开", anchor="w", fill=p["text2"],
                       font=u.f_small)

    # ------------------------------------------------------------ 轮询刷新

    def _draw_bar(self):
        w = self.bar.winfo_width()
        if w <= 1:
            return
        p = self.ui.pal
        cur = self.app.anim.current
        target = max(0.0, min(1.0, cur / pz.SIZE_MAX))
        # _tick 是 60ms 一次，直接画会一格格跳；指数逼近让中间帧也连起来
        self._bar_frac += (target - self._bar_frac) * 0.30
        if abs(target - self._bar_frac) < 0.0015:
            self._bar_frac = target
        frac = self._bar_frac
        self.bar.delete("all")
        self.bar.create_rectangle(0, 0, w * frac, 8,
                                  fill=p["press"] if self.app.pressed
                                  else p["green"], outline="")
        self.bar.create_rectangle(w * frac, 0, w, 8, fill=p["track"],
                                  outline="")

    def _tick(self):
        self._drain_tray()
        try:
            alive = self.root.winfo_exists()
        except tk.TclError:
            return          # _shutdown 刚在这次回调里把窗口销毁了
        if not alive:
            return
        cur = self.app.anim.current
        self.var_current.set("%d" % round(cur))
        c = self.cfg
        self.var_hint.set("平时 %d → 按下 %d"
                          % (c["idle_size"], c["click_size"]))
        self.var_state.set("已启用" if self.app.enabled else "已停用")

        self._draw_bar()

        if self.var_enabled.get() != self.app.enabled:
            self.var_enabled.set(self.app.enabled)

        if (self.hook_thread and self.hook_thread.error
                and not self._hook_error_reported):
            self._hook_error_reported = True
            self.lbl_footer.config(text="钩子启动失败：%s"
                                   % self.hook_thread.error)
            self.lbl_footer.config(foreground=self.ui.pal["red"])

        self._tick_job = self.root.after(60, self._tick)

    # ------------------------------------------------------------ 退出

    def on_close(self):
        """点 × 或「退出」按钮。开了后台运行：只藏窗口；否则完整退出。

        托盘图标不在时先**重试一次**，实在建不起来就弹窗告知再退出 ——
        绝不静默消失（窗口 withdraw 后连任务栏图标都没了，用户会以为
        程序没了；Win11 还会把新应用的托盘图标收进溢出区）。
        """
        if self._shutting_down:
            return
        if self.cfg.get("close_to_tray"):
            if self.tray is None:
                self._ensure_tray()
            if self.tray is not None:
                self._hide_to_tray()
                if not self._hide_hinted:
                    self._hide_hinted = True
                    try:
                        self.tray.notify("指针缩放仍在后台运行",
                                         "左键点通知栏图标找回窗口，"
                                         "右键图标可退出")
                    except Exception:
                        pass
                return
            self._warn_no_tray()
        self._shutdown()

    def _warn_no_tray(self):
        """托盘建不起来时的兜底告知（模态弹窗，pythonw 下也能弹）。"""
        try:
            ctypes.windll.user32.MessageBoxW(
                0,
                "通知栏图标创建失败，无法最小化到后台。\n"
                "点击「确定」后程序将退出。",
                "指针缩放", 0x30)       # MB_ICONWARNING
        except Exception:
            pass

    def _shutdown(self):
        """完整退出：存配置、摘托盘、停钩子、还原指针、关窗口。幂等。"""
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            self._apply()
            if self._save_job:
                self.root.after_cancel(self._save_job)
            pz.save_config(self.cfg_path, self.cfg)
            self._drop_tray()
            if self.hook_thread:
                self.hook_thread.stop()
            self.app.restore()
        finally:
            # 先把挂起的 after 全停掉：destroy 之后它们再触发，Tk 会往
            # stderr 打 "invalid command name"，白白吓人一跳
            self.ui.stop_anims()
            for job in (self._tick_job, self._open_job,
                        self._fade_job, self._scroll_job):
                if job is None:
                    continue
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
            self.root.destroy()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    default_ini = os.path.join(os.path.dirname(here), "pointer-zoom.ini")
    parser = argparse.ArgumentParser(description="指针缩放图形界面")
    parser.add_argument("--config", default=default_ini)
    args = parser.parse_args()

    cfg = pz.load_config(args.config)
    root = tk.Tk()
    ZoomGui(root, cfg, args.config)
    root.mainloop()


if __name__ == "__main__":
    main()
