"""Controls for main-city repair and player assaults on the primary emulator."""
import tkinter as tk
from tkinter import ttk


class BattleModePanel(ttk.Frame):
    """Show the battle master and separate authorizations for repair and player assaults."""

    def __init__(self, parent, on_mode, on_switch, on_check, on_assault, on_pick, on_garrison):
        super().__init__(parent, padding=12)
        self.mode = tk.BooleanVar(self, value=False)
        self.repair = tk.BooleanVar(self, value=False)
        self.defence = tk.StringVar(self, value='主城城防：待读取')
        self.remaining = tk.StringVar(self, value='修复剩余：—')
        self.status = tk.StringVar(self, value='自动修城关闭')
        header = ttk.Frame(self)
        header.pack(fill='x', pady=(0, 9))
        self.mode_button = ttk.Checkbutton(header, text='启用战斗模式', variable=self.mode, command=on_mode)
        self.mode_button.pack(side='left')
        self.check_button = ttk.Button(header, text='立即检查', command=on_check)
        self.check_button.pack(side='right')
        body = ttk.Frame(self)
        body.pack(fill='x')
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        repair_section = ttk.LabelFrame(body, text='主城修复', padding=8)
        repair_section.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
        self.repair_button = ttk.Checkbutton(repair_section, text='自动修城并用元宝加速',
                                             variable=self.repair, command=on_switch)
        self.repair_button.pack(anchor='w')
        ttk.Label(repair_section, text='仅加速助手本轮确认开始的修复，元宝由服务器结算。',
                  foreground='#666666', wraplength=320).pack(anchor='w', pady=(4, 10))
        ttk.Label(repair_section, textvariable=self.defence).pack(anchor='w')
        ttk.Label(repair_section, textvariable=self.remaining).pack(anchor='w', pady=(4, 9))
        ttk.Label(repair_section, textvariable=self.status, wraplength=320).pack(anchor='w')
        self.garrison = tk.BooleanVar(self, value=False)
        self.garrison_status = tk.StringVar(self, value='自动驻守关闭')
        self.garrison_controls = ttk.Frame(repair_section)
        self.garrison_button = ttk.Checkbutton(self.garrison_controls, text='自动驻守',
                                               variable=self.garrison, command=on_garrison)
        self.garrison_button.pack(anchor='w')
        ttk.Label(self.garrison_controls, textvariable=self.garrison_status, wraplength=320).pack(anchor='w')
        self.assault = tk.BooleanVar(self, value=False)
        self.assault_coordinate = tk.StringVar(self)
        self.assault_target = tk.StringVar(self, value='目标：未选择')
        self.assault_hero = tk.StringVar(self, value='最近出征：—')
        self.assault_receipt = tk.StringVar(self, value='最近结算：—')
        self.assault_status = tk.StringVar(self, value='自动讨伐关闭')
        self.target_chosen = False
        section = ttk.LabelFrame(body, text='近距离自动讨伐', padding=8)
        section.grid(row=0, column=1, sticky='nsew')
        target_row = ttk.Frame(section)
        target_row.pack(fill='x')
        ttk.Label(target_row, textvariable=self.assault_target, wraplength=245).pack(side='left')
        self.pick_button = ttk.Button(target_row, text='选为讨伐目标', command=on_pick)
        self.pick_button.pack(side='right')
        coordinate_row = ttk.Frame(section)
        coordinate_row.pack(fill='x', pady=(5, 0))
        ttk.Label(coordinate_row, text='地图坐标（如 182,120）').pack(side='left')
        self.coordinate_entry = ttk.Entry(coordinate_row, textvariable=self.assault_coordinate, width=14)
        self.coordinate_entry.pack(side='left', padx=(6, 8))
        self.confirm_coordinate_button = ttk.Button(coordinate_row, text='确认目标',
                                                    command=lambda: on_pick(self.assault_coordinate.get()))
        self.confirm_coordinate_button.pack(side='left')
        self.coordinate_entry.bind('<Return>', lambda _event: self.confirm_coordinate_button.invoke())
        ttk.Label(section, text='确认目标后，勾选自动讨伐才会出征。原目标离开后停止。',
                  foreground='#666666', wraplength=400).pack(anchor='w', pady=(3, 6))
        options = ttk.Frame(section)
        options.pack(fill='x')
        self.assault_button = ttk.Checkbutton(options, text='自动讨伐', variable=self.assault, command=on_assault)
        self.assault_button.pack(side='left')
        details = ttk.Frame(section)
        details.pack(fill='x', pady=(7, 3))
        ttk.Label(details, textvariable=self.assault_hero).pack(side='left')
        ttk.Label(details, textvariable=self.assault_receipt).pack(side='left', padx=(18, 0))
        ttk.Label(section, textvariable=self.assault_status, wraplength=400).pack(anchor='w')
        self.update_controls(False)

    def reset(self):
        """Clear authorizations and previous account values before a new connection."""
        self.mode.set(False)
        self.repair.set(False)
        self.defence.set('主城城防：待读取')
        self.remaining.set('修复剩余：—')
        self.status.set('自动修城关闭')
        self.garrison.set(False)
        self.garrison_status.set('自动驻守关闭')
        self.garrison_controls.pack_forget()
        self.assault.set(False)
        self.assault_coordinate.set('')
        self.apply_target(None)
        self.assault_status.set('自动讨伐关闭')

    def update_controls(self, ready):
        """Allow explicit checks and switch changes only on a ready world connection."""
        for widget in (self.mode_button, self.repair_button, self.check_button):
            widget.state(['!disabled'] if ready else ['disabled'])
        if self.mode.get():
            if not self.garrison_controls.winfo_manager():
                self.garrison_controls.pack(fill='x', pady=(9, 0))
        else:
            self.garrison_controls.pack_forget()
        self.garrison_button.state(['!disabled'] if ready and self.mode.get() else ['disabled'])
        target_state = ['!disabled'] if ready and not self.assault.get() else ['disabled']
        for widget in (self.pick_button, self.coordinate_entry, self.confirm_coordinate_button):
            widget.state(target_state)
        self.assault_button.state(['!disabled'] if ready and self.mode.get() and self.target_chosen else ['disabled'])

    def apply_target(self, target):
        """Identify the chosen main city by game display name and coordinates."""
        self.target_chosen = bool(target)
        self.assault_target.set(f"目标：{target['name']}（{target['x']}, {target['y']}）"
                                if target else '目标：未选择')
        self.assault_hero.set('最近出征：—')
        self.assault_receipt.set('最近结算：—')

    def apply_snapshot(self, city):
        """Show the server-confirmed city values; remaining time is the value at receipt."""
        self.defence.set(f"主城城防：{city['current']:,} / {city['maximum']:,}   剩余修复次数：{city['repairs']}")
        seconds = city['seconds']
        self.remaining.set(f'修复剩余：{seconds // 60} 分 {seconds % 60} 秒（回包时）' if seconds else '修复剩余：—')
