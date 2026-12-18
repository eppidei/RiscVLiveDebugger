# widgets_writers.py
import math
import os
import re
import struct
import threading
import customtkinter as ctk
from tkinter import filedialog

from gui.gui_autocomplete import SymbolAutocomplete
from core.ocd_backend import OpenOCDSession, format_ocd_write_cmd
from core.ocd_logger import debug_logger
from widgets.widgets_base import BaseWidget, decode_ocd_word, type_bit_width

debug_logger.register_module("widgets_writers", __file__)


class VarSlider(BaseWidget):
    # --- WRITE SLIDER WIDGET ---
    def __init__(self, parent, app):
        self._base_border_color = "#2E7D32"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="")
        self.var_type = ctk.StringVar(value="uint32")
        self.min_val = ctk.StringVar(value="0")
        self.max_val = ctk.StringVar(value="255")
        self.slider_timer = None

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="Write | Addr/Name:").grid(row=0, column=0, padx=5)
        self.name_entry = ctk.CTkEntry(config_frame, textvariable=self.var_name, width=140)
        self.name_entry.grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=5)
        self.type_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32"],
            width=85,
            command=lambda _c: self.sym_ctrl.revalidate(),
        )
        self.type_combo.grid(row=0, column=3, padx=5)

        ctk.CTkLabel(config_frame, text="Min:").grid(row=0, column=4, padx=5)
        self.min_entry = ctk.CTkEntry(config_frame, textvariable=self.min_val, width=60)
        self.min_entry.grid(row=0, column=5, padx=5)

        ctk.CTkLabel(config_frame, text="Max:").grid(row=0, column=6, padx=5)
        self.max_entry = ctk.CTkEntry(config_frame, textvariable=self.max_val, width=60)
        self.max_entry.grid(row=0, column=7, padx=5)

        self.apply_btn = ctk.CTkButton(config_frame, text="Apply", width=60, command=self.update_config)
        self.apply_btn.grid(row=0, column=8, padx=10)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=9, padx=5)

        self.current_val_label = ctk.CTkLabel(
            self, text="Target Value: 0", font=("Consolas", 14, "bold"), text_color="#4CAF50"
        )
        self.current_val_label.pack(pady=(2, 0))

        self.slider = ctk.CTkSlider(self, from_=0, to=255)
        self.slider.pack(fill="x", padx=15, pady=(4, 10))
        self.slider.configure(command=self.on_slider_change)
        self.slider.set(0)
        self._slider_btn_color = self.slider.cget("button_color")
        self._slider_prog_color = self.slider.cget("progress_color")

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.name_entry,
                textvariable=self.var_name,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    def is_var_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        if not is_valid:
            if self.slider_timer is not None:
                try:
                    self.after_cancel(self.slider_timer)
                except Exception:
                    pass
                self.slider_timer = None
            self.slider.configure(state="disabled", button_color="#555555", progress_color="#424242")
            self.current_val_label.configure(text="Locked: Select Loaded Var or 0xHex", text_color="#FF5252")
        else:
            self.slider.configure(
                state="normal",
                button_color=self._slider_btn_color,
                progress_color=self._slider_prog_color,
            )
            self.current_val_label.configure(
                text=f"Target Value: {int(self.slider.get())}", text_color="#4CAF50"
            )

    def _on_symbol_committed(self, expr: str, plan, _trigger: str):
        if not plan:
            return
        sug = plan.get("suggested_type") or plan.get("suggested_monitor_type")
        if sug in ("uint8", "uint16", "uint32", "int8", "int16", "int32"):
            self.var_type.set(sug)
        elif sug in ("uint64", "int64", "double"):
            self.app.log_msg(
                f"[64-Bit Precision Guard] '{expr}' is 64-bit ({sug}). VarSlider is restricted to 8/16/32-bit "
                "integers to avoid 53-bit float slider rounding — use '+ Enum' or '+ Mem Loader' for exact 64-bit writes."
            )

    def update_config(self):
        try:
            min_v = int(self.min_val.get())
            max_v = int(self.max_val.get())
            if min_v >= max_v:
                max_v = min_v + 1
                self.max_val.set(str(max_v))
            self.slider.configure(from_=min_v, to=max_v)
            if self.is_var_valid():
                self.current_val_label.configure(text=f"Target Value: {int(self.slider.get())}")
        except ValueError:
            self.app.log_msg("ERROR: Min and Max must be valid integers.")

    def on_slider_change(self, val):
        if getattr(self, "_syncing", False) or not self.winfo_exists() or not self.is_var_valid():
            return
        int_val = int(val)
        self.current_val_label.configure(text=f"Target Value: {int_val}")

        if self.slider_timer:
            self.after_cancel(self.slider_timer)
        self.slider_timer = self.after(200, lambda: self.execute_write(int_val))

    def execute_write(self, value):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.sym_ctrl.revalidate()
            return

        v_type = self.var_type.get()
        bits = 8 if "8" in v_type else (16 if "16" in v_type else 32)
        if v_type.startswith("int"):
            lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        else:
            lo, hi = 0, (1 << bits) - 1
        clamped_val = max(lo, min(hi, int(round(value))))
        raw_word = clamped_val & ((1 << bits) - 1)

        cmd_map = {8: "mwb", 16: "mwh", 32: "mww"}
        mem_cmd = cmd_map[bits]
        hex_val = hex(raw_word)
        self.app.abort_transfers = False

        def _write_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        ocd.send(f"{mem_cmd} {addr} {hex_val}")
                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")
                        self.after(0, lambda: self.app.log_msg(f"Wrote {clamped_val} ({hex_val}) to {name}"))
                except Exception as e:
                    self.after(0, lambda: self.app.log_msg(f"Write ERROR: {str(e)}"))

        threading.Thread(target=_write_task, daemon=True).start()

    def get_sync_requests(self):
        if not self.is_var_valid():
            return []
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        if not addr:
            return []
        v_type = self.var_type.get()
        mem_cmd = "mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw")
        return [(addr, mem_cmd)]

    def apply_sync_results(self, raw_map: dict):
        if not self.is_var_valid():
            return
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        v_type = self.var_type.get()
        mem_cmd = "mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw")
        raw_u32 = raw_map.get((addr, mem_cmd))
        if raw_u32 is None or not self.winfo_exists():
            return

        val = int(decode_ocd_word(raw_u32, v_type))
        if self.slider_timer:
            self.after_cancel(self.slider_timer)
            self.slider_timer = None

        try:
            min_v = int(self.min_val.get())
        except ValueError:
            min_v = 0
        try:
            max_v = int(self.max_val.get())
        except ValueError:
            max_v = 255

        bounds_changed = False
        if val < min_v:
            min_v = val
            self.min_val.set(str(min_v))
            bounds_changed = True
        if val > max_v:
            max_v = val
            self.max_val.set(str(max_v))
            bounds_changed = True
        if min_v >= max_v:
            max_v = min_v + 1
            self.max_val.set(str(max_v))
            bounds_changed = True

        self._syncing = True
        try:
            self.slider.configure(from_=min_v, to=max_v)
            self.slider.set(val)
            self.current_val_label.configure(text=f"Target Value: {val}")
        finally:
            self._syncing = False

        if bounds_changed:
            self.app.log_msg(
                f"Sync Note: Expanded '{name}' slider range to [{min_v}, {max_v}] to fit target value {val}."
            )

    def get_state(self):
        return {
            "widget_type": "write",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "min_val": self.min_val.get(),
            "max_val": self.max_val.get(),
            "slider_val": int(self.slider.get()),
        }

    def set_state(self, state):
        self.var_type.set(state.get("var_type", "uint32"))
        self.min_val.set(state.get("min_val", "0"))
        self.max_val.set(state.get("max_val", "255"))
        self.update_config()
        if "slider_val" in state:
            try:
                s_val = int(state["slider_val"])
                self.slider.set(s_val)
            except (ValueError, TypeError):
                pass
        self.var_name.set(state.get("var_name", ""))
        self.sym_ctrl.revalidate()

    def destroy(self):
        if self.slider_timer is not None:
            try:
                self.after_cancel(self.slider_timer)
            except Exception:
                pass
            self.slider_timer = None
        super().destroy()


class EnumSelectorWidget(BaseWidget):
    # --- DISCRETE VALUE / CHOICE SWITCHER WIDGET ---
    def __init__(self, parent, app):
        self._base_border_color = "#3F51B5"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="")
        self.var_type = ctk.StringVar(value="uint32")

        self.choices_str = ctk.StringVar(value="OFF:0, ON:1")
        self.current_selection = ctk.StringVar(value="OFF")

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="Choice | Addr/Name:").grid(row=0, column=0, padx=5)
        self.name_entry = ctk.CTkEntry(config_frame, textvariable=self.var_name, width=140)
        self.name_entry.grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=5)
        self.ENUM_TYPES = [
            "uint8", "uint16", "uint32", "uint64",
            "int8", "int16", "int32", "int64",
            "float", "double",
        ]
        self.type_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=self.ENUM_TYPES,
            width=85,
            command=lambda _c: self.sym_ctrl.revalidate(),
        )
        self.type_combo.grid(row=0, column=3, padx=5)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=4, padx=10)

        choices_frame = ctk.CTkFrame(self, fg_color="transparent")
        choices_frame.pack(fill="x", padx=10, pady=(0, 4))

        ctk.CTkLabel(choices_frame, text="Values [Label:Val, ...]:").pack(side="left", padx=5)
        self.choices_entry = ctk.CTkEntry(choices_frame, textvariable=self.choices_str, width=260)
        self.choices_entry.pack(side="left", padx=5, fill="x", expand=True)
        self.set_choices_btn = ctk.CTkButton(
            choices_frame, text="Set Choices", width=95, command=self.rebuild_buttons
        )
        self.set_choices_btn.pack(side="left", padx=5)

        self.btn_container = ctk.CTkFrame(self, fg_color="#1E1E1E", corner_radius=6)
        self.btn_container.pack(fill="x", padx=15, pady=(4, 10))

        self.parsed_choices = {}
        self.segmented_btn = None
        self.rebuild_buttons()

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.name_entry,
                textvariable=self.var_name,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    def is_var_valid(self) -> bool:
        if not hasattr(self, "sym_ctrl"):
            return True
        return bool(self.sym_ctrl.is_valid)

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        if self.segmented_btn is not None and self.segmented_btn.winfo_exists():
            self.segmented_btn.configure(state="normal" if is_valid else "disabled")

    def _on_symbol_committed(self, _expr: str, plan, _trigger: str):
        if plan and plan.get("suggested_type") in self.ENUM_TYPES:
            self.var_type.set(plan["suggested_type"])

    def rebuild_buttons(self):
        raw = self.choices_str.get()
        self.parsed_choices.clear()

        for pair in raw.split(","):
            if ":" in pair:
                label, val_str = pair.split(":", 1)
                label = label.strip()
                val_str = val_str.strip()
                try:
                    low_s = val_str.lower()
                    if low_s.startswith(("0x", "-0x", "+0x")):
                        val = int(val_str, 16)
                    elif low_s.startswith(("0b", "-0b", "+0b")):
                        val = int(val_str, 2)
                    elif "." in val_str or "e" in low_s or low_s.endswith("f"):
                        val = float(low_s.rstrip("f"))
                    else:
                        val = int(val_str, 10)
                    self.parsed_choices[label] = val
                except ValueError:
                    pass

        if not self.parsed_choices:
            self.parsed_choices = {"OFF": 0, "ON": 1}

        if self.segmented_btn:
            self.segmented_btn.destroy()

        labels = list(self.parsed_choices.keys())
        if self.current_selection.get() not in labels:
            self.current_selection.set(labels[0])

        self.segmented_btn = ctk.CTkSegmentedButton(
            self.btn_container,
            values=labels,
            variable=self.current_selection,
            command=self.on_choice_selected,
            state="normal" if self.is_var_valid() else "disabled",
        )
        self.segmented_btn.pack(fill="x", padx=10, pady=8)
        self.after(20, self._on_viewport_configure)

    def on_choice_selected(self, label):
        if getattr(self, "_syncing", False) or not self.winfo_exists() or not self.is_var_valid():
            return
        val = self.parsed_choices.get(label)
        if val is not None:
            self.execute_write(val)

    def execute_write(self, value):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.sym_ctrl.revalidate()
            return

        v_type = self.var_type.get()
        bits = type_bit_width(v_type)
        if v_type == "float":
            try:
                packed = struct.pack("<f", float(value))
                int_val = struct.unpack("<I", packed)[0]
                hex_val = f"0x{int_val:08X}"
            except Exception as e:
                self.app.log_msg(f"Float Write ERROR: {e}")
                return
        elif v_type == "double":
            try:
                packed = struct.pack("<d", float(value))
                int_val = struct.unpack("<Q", packed)[0]
                hex_val = f"0x{int_val:016X}"
            except Exception as e:
                self.app.log_msg(f"Double Write ERROR: {e}")
                return
        else:
            if v_type.startswith("int"):
                lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
            else:
                lo, hi = 0, (1 << bits) - 1
            clamped_int = max(lo, min(hi, int(value)))
            int_val = clamped_int & ((1 << bits) - 1)
            hex_val = f"0x{int_val:0{bits // 4}X}" if bits == 64 else hex(int_val)

        write_tcl = format_ocd_write_cmd(addr, int_val, bits=bits)
        choice_label = self.current_selection.get()
        self.app.abort_transfers = False

        def _write_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        ocd.send(write_tcl)
                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")
                        note_64 = " [paired 32b mww in 1 halt]" if bits == 64 else ""
                        self.after(
                            0,
                            lambda: self.app.log_msg(
                                f"Choice Write: set '{name}' to {choice_label} ({hex_val}){note_64}"
                            ),
                        )
                except Exception as e:
                    self.after(0, lambda: self.app.log_msg(f"Choice Write ERROR: {str(e)}"))

        threading.Thread(target=_write_task, daemon=True).start()

    def _sync_mem_cmd(self) -> str:
        bits = type_bit_width(self.var_type.get())
        return "mdb" if bits == 8 else ("mdh" if bits == 16 else ("mdw2" if bits == 64 else "mdw"))

    def get_sync_requests(self):
        if not self.is_var_valid():
            return []
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        if not addr:
            return []
        return [(addr, self._sync_mem_cmd())]

    def apply_sync_results(self, raw_map: dict):
        if not self.is_var_valid():
            return
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        v_type = self.var_type.get()
        mem_cmd = self._sync_mem_cmd()
        raw_uval = raw_map.get((addr, mem_cmd))
        if raw_uval is None or not self.winfo_exists():
            return

        val = decode_ocd_word(raw_uval, v_type)
        matched_label = None
        for lbl, c_val in self.parsed_choices.items():
            if v_type in ("float", "double"):
                fv = float(val)
                fc = float(c_val)
                if math.isnan(fv) and math.isnan(fc):
                    matched_label = lbl
                    break
                if math.isinf(fv) or math.isinf(fc):
                    if fv == fc:
                        matched_label = lbl
                        break
                    continue
                tol = 1e-11 if v_type == "double" else 1e-6
                rtol = 1e-10 if v_type == "double" else 1e-5
                if abs(fv - fc) <= max(tol, rtol * abs(fc)):
                    matched_label = lbl
                    break
            else:
                if int(val) == int(c_val):
                    matched_label = lbl
                    break

        self._syncing = True
        try:
            if matched_label is not None:
                self.current_selection.set(matched_label)
            else:
                self.current_selection.set("")
                disp = f"{val:.8g}" if v_type == "double" else (f"{val:.4g}" if v_type == "float" else str(val))
                self.app.log_msg(
                    f"Sync Warning: '{name}' = {disp} on target does not match any choice in [{self.choices_str.get()}]."
                )
        finally:
            self._syncing = False

    def get_state(self):
        return {
            "widget_type": "enum_selector",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "choices_str": self.choices_str.get(),
            "current_selection": self.current_selection.get(),
        }

    def set_state(self, state):
        self.var_type.set(state.get("var_type", "uint32"))
        self.choices_str.set(state.get("choices_str", "OFF:0, ON:1"))
        self.var_name.set(state.get("var_name", ""))
        self.rebuild_buttons()
        sel = state.get("current_selection")
        if sel in self.parsed_choices:
            self.current_selection.set(sel)
        self.sym_ctrl.revalidate()


class MemFileLoader(BaseWidget):
    # --- MEMORY FILE LOADER WIDGET ---
    def __init__(self, parent, app):
        self._base_border_color = "#F57C00"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.base_addr = ctk.StringVar(value="0x60000000")
        self.word_size = ctk.StringVar(value="32")
        self.filepath = None
        self.file_data = []
        self._uploading = False

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="File Loader | Addr/Name:").grid(row=0, column=0, padx=5)
        self.addr_entry = ctk.CTkEntry(config_frame, textvariable=self.base_addr, width=130)
        self.addr_entry.grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Size:").grid(row=0, column=2, padx=5)
        self.size_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.word_size,
            values=["8", "16", "32", "64"],
            width=70,
            command=lambda _c: self.sym_ctrl.revalidate(),
        )
        self.size_combo.grid(row=0, column=3, padx=5)

        self.select_file_btn = ctk.CTkButton(config_frame, text="Select HEX File", width=120, command=self.load_file)
        self.select_file_btn.grid(row=0, column=4, padx=15)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=5, padx=5)

        self.status_label = ctk.CTkLabel(self, text="No file selected.", text_color="gray", font=("Consolas", 12))
        self.status_label.pack(pady=4)

        self.upload_btn = ctk.CTkButton(
            self,
            text="Upload to Target",
            fg_color="#F57C00",
            hover_color="#E65100",
            command=self.execute_upload,
            state="disabled",
        )
        self.upload_btn.pack(pady=(0, 10))

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.addr_entry,
                textvariable=self.base_addr,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=True,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    def is_var_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def _refresh_upload_btn_state(self):
        can_upload = bool(self.file_data) and self.is_var_valid() and not self._uploading
        self.upload_btn.configure(state="normal" if can_upload else "disabled")
        self.select_file_btn.configure(state="disabled" if self._uploading else "normal")

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        self._refresh_upload_btn_state()
        if self._uploading:
            return
        if not is_valid:
            self.status_label.configure(
                text="Locked: Select valid buffer symbol or 0x hex.", text_color="#FF5252"
            )
        elif self.file_data:
            self.status_label.configure(
                text=f"Loaded {len(self.file_data)} words ready for upload.", text_color="#4CAF50"
            )
        else:
            self.status_label.configure(text="No file selected.", text_color="gray")

    def _on_symbol_committed(self, _expr: str, plan, _trigger: str):
        if plan and plan.get("suggested_elem_bits") in ("8", "16", "32", "64"):
            self.word_size.set(plan["suggested_elem_bits"])

    @staticmethod
    def _parse_hex_data_text(content: str, word_bits: int = 32) -> list:
        """Parses Intel HEX (:LLAAAATT...CC) or whitespace/comma-separated hex tokens (with optional 0x & comments)."""
        # Strip /* ... */ block comments first
        cleaned = re.sub(r"/\*.*?\*/", " ", content, flags=re.DOTALL)
        lines = [ln.strip() for ln in cleaned.splitlines()]

        # Check if file is Intel HEX format (:LLAAAATTDD...CC)
        ihex_lines = [ln for ln in lines if ln.startswith(":")]
        non_empty = [ln for ln in lines if ln and not ln.startswith(("//", "#", ";"))]
        if ihex_lines and len(ihex_lines) == len(non_empty):
            raw_bytes = bytearray()
            for ln in ihex_lines:
                hex_body = ln[1:].strip()
                if len(hex_body) < 10 or (len(hex_body) % 2) != 0:
                    continue
                byte_cnt = int(hex_body[0:2], 16)
                rec_type = int(hex_body[6:8], 16)
                if rec_type == 0x00:  # Data record
                    data_hex = hex_body[8 : 8 + byte_cnt * 2]
                    raw_bytes.extend(bytes.fromhex(data_hex))
                elif rec_type == 0x01:  # EOF
                    break
            step = 1 if word_bits == 8 else (2 if word_bits == 16 else (8 if word_bits == 64 else 4))
            if len(raw_bytes) % step != 0:
                raw_bytes.extend(b"\x00" * (step - (len(raw_bytes) % step)))
            fmt_ch = "B" if step == 1 else ("<H" if step == 2 else ("<Q" if step == 8 else "<I"))
            return [struct.unpack(fmt_ch, raw_bytes[i : i + step])[0] for i in range(0, len(raw_bytes), step)]

        words = []
        mask = (1 << word_bits) - 1
        for raw_ln in lines:
            # Strip //, #, and ; line comments
            ln = re.split(r"//|#|;", raw_ln, maxsplit=1)[0].strip()
            if not ln:
                continue
            for tok in re.split(r"[\s,]+", ln):
                if not tok or tok.startswith("@"):
                    continue
                m = re.fullmatch(r"(?:0[xX])?([0-9a-fA-F]+)", tok)
                if not m:
                    raise ValueError(f"Invalid hex token {tok!r}")
                words.append(int(m.group(1), 16) & mask)
        return words

    def _load_filepath(self, fp: str):
        self.filepath = fp
        self.file_data.clear()
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            ws_bits = int(self.word_size.get() or "32")
            self.file_data = self._parse_hex_data_text(content, word_bits=ws_bits)

            if self.file_data:
                if self.is_var_valid():
                    self.status_label.configure(
                        text=f"Loaded {len(self.file_data)} words ready for upload.", text_color="#4CAF50"
                    )
            else:
                self.status_label.configure(text="No hex values found in file.", text_color="#C62828")
            self._refresh_upload_btn_state()
        except Exception as e:
            self.status_label.configure(text=f"Error reading file: {e}", text_color="#C62828")
            self._refresh_upload_btn_state()

    def load_file(self):
        fp = filedialog.askopenfilename(filetypes=[("Text/Hex Files", "*.txt *.hex *.dat"), ("All Files", "*.*")])
        if not fp:
            return
        self._load_filepath(fp)

    def execute_upload(self):
        if not self.is_var_valid() or not self.file_data or self._uploading:
            return
        name = self.base_addr.get()
        base_addr_hex = self.get_resolved_addr(name)
        if not base_addr_hex:
            self.sym_ctrl.revalidate()
            return

        base_addr_int = int(base_addr_hex, 16)
        ws = self.word_size.get()
        ws_bits = int(ws) if ws in ("8", "16", "32", "64") else 32
        byte_step = ws_bits // 8
        word_mask = (1 << ws_bits) - 1
        upload_words = tuple((int(v) & word_mask) for v in self.file_data)
        self.app.abort_transfers = False
        self._uploading = True
        self.status_label.configure(text="Uploading...", text_color="#FFA000")
        self._refresh_upload_btn_state()

        def _upload_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    def _aborted():
                        self._uploading = False
                        if self.winfo_exists():
                            self.status_label.configure(text="Upload Aborted.", text_color="#FFB74D")
                            self._refresh_upload_btn_state()
                    self.after(0, _aborted)
                    return
                try:
                    aborted_midway = False
                    uploaded_cnt = 0
                    with OpenOCDSession(timeout=5.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")

                        batch_size = 15 if ws_bits == 64 else 30
                        for i in range(0, len(upload_words), batch_size):
                            if getattr(self.app, "abort_transfers", False):
                                aborted_midway = True
                                break
                            batch = upload_words[i : i + batch_size]
                            cmd_string = "; ".join(
                                format_ocd_write_cmd(base_addr_int + (i + j) * byte_step, val, bits=ws_bits)
                                for j, val in enumerate(batch)
                            )
                            ocd.send(cmd_string)
                            uploaded_cnt += len(batch)

                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")

                        def _done_ok():
                            self._uploading = False
                            if not self.winfo_exists():
                                return
                            if aborted_midway:
                                self.status_label.configure(
                                    text=f"Aborted after {uploaded_cnt}/{len(upload_words)} words.",
                                    text_color="#FFB74D",
                                )
                                self.app.log_msg(
                                    f"Upload aborted partway ({uploaded_cnt}/{len(upload_words)} words written to {name})."
                                )
                            else:
                                self.status_label.configure(
                                    text=f"Success: Uploaded {len(upload_words)} words.", text_color="#4CAF50"
                                )
                                self.app.log_msg(f"Finished writing {len(upload_words)} words to {name}")
                            self._refresh_upload_btn_state()

                        self.after(0, _done_ok)
                except Exception as e:
                    err_txt = str(e)

                    def _done_err():
                        self._uploading = False
                        if not self.winfo_exists():
                            return
                        self.status_label.configure(text="Upload Failed!", text_color="#C62828")
                        self._refresh_upload_btn_state()
                        self.app.log_msg(f"Loader ERROR: {err_txt}")

                    self.after(0, _done_err)

        threading.Thread(target=_upload_task, daemon=True).start()

    def get_state(self):
        return {
            "widget_type": "loader",
            "base_addr": self.base_addr.get(),
            "word_size": self.word_size.get(),
            "filepath": getattr(self, "filepath", ""),
        }

    def set_state(self, state):
        self.word_size.set(state.get("word_size", "32"))
        self.base_addr.set(state.get("base_addr", "0x60000000"))
        self.sym_ctrl.revalidate()
        saved_fp = state.get("filepath", "")
        if saved_fp and os.path.isfile(saved_fp):
            self._load_filepath(saved_fp)