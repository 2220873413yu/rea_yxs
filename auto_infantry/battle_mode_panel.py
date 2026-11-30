"""Controls and last confirmed main-city state for the primary emulator only."""
import tkinter as tk
from tkinter import ttk


class BattleModePanel(ttk.Frame):
    """Keep the general mode switch separate from authorization for repair and diamond use."""

    def __init__(self, parent, on_switch, on_check):
        super().__init__(parent, padding=12)
        self.mode = tk.BooleanVar(self, value=False)
        self.repair = tk.BooleanVar(self, value=False)
        self.defence = tk.StringVar(self, value='主城城防：待读取')
        self.remaining = tk.StringVar(self, value='修复剩余：—')
        self.status = tk.StringVar(self, value='自动修城关闭')
        header = ttk.Frame(self)
        header.pack(fill='x', pady=(0, 9))
        self.mode_button = ttk.Checkbutton(header, text='启用战斗模式', variable=self.mode, command=on_switch)
        self.mode_button.pack(side='left')
        self.check_button = ttk.Button(header, text='立即检查', command=on_check)
        self.check_button.pack(side='right')
        self.repair_button = ttk.Checkbutton(self, text='自动修城并用元宝加速', variable=self.repair, command=on_switch)
        self.repair_button.pack(anchor='w')
        ttk.Label(self, text='仅加速助手本轮确认开始的修复，元宝由服务器结算。', foreground='#666666').pack(anchor='w', pady=(4, 10))
        ttk.Label(self, textvariable=self.defence).pack(anchor='w')
        ttk.Label(self, textvariable=self.remaining).pack(anchor='w', pady=(4, 9))
        ttk.Label(self, textvariable=self.status, wraplength=710).pack(anchor='w')
        self.update_controls(False)

    def reset(self):
        """Clear both switches and previous account values before a new connection."""
        self.mode.set(False)
        self.repair.set(False)
        self.defence.set('主城城防：待读取')
        self.remaining.set('修复剩余：—')
        self.status.set('自动修城关闭')

    def update_controls(self, ready):
        """Allow explicit checks and switch changes only on a ready world connection."""
        for widget in (self.mode_button, self.repair_button, self.check_button):
            widget.state(['!disabled'] if ready else ['disabled'])

    def apply_snapshot(self, city):
        """Show the server-confirmed city values; remaining time is the value at receipt."""
        self.defence.set(f"主城城防：{city['current']:,} / {city['maximum']:,}   剩余修复次数：{city['repairs']}")
        seconds = city['seconds']
        self.remaining.set(f'修复剩余：{seconds // 60} 分 {seconds % 60} 秒（回包时）' if seconds else '修复剩余：—')
