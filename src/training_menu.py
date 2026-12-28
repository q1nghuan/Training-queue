"""Keyboard interface for the training queue. Only the main thread touches curses."""

import curses
import time
import unicodedata
from contextlib import suppress

from training_downloads import SUCCESS
import training_cos_reader as reader
from training_output_actions import Operation as OutputOperation, choose_finder, sources
from training_outputs import Outputs, direct_cos, file_size


class Cancelled(Exception):
    """Return from a form without applying its contents."""


def clean(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def cells(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1


def width(text):
    return sum(map(cells, text))


def clip(text, limit):
    used = 0
    for i, c in enumerate(text):
        used += cells(c)
        if used > limit:
            return text[:i]
    return text


def shorten(text, columns):
    if columns <= 0:
        return ""
    return clip(text, columns - 1) + "…" if width(text) > columns else text


def fit(text, columns):
    """按终端列宽对齐，截断中文时保留省略号和后续列的位置。"""
    text = shorten(text, columns)
    return text + " " * (columns - width(text))


def state_role(state):
    if state in {"RUNNING", "运行中", "训练中", "下载中"}:
        return "running"
    if state in SUCCESS:
        return "success"
    if state in {"FAILED", "EXECUTEFAILED", "EXECUTE_FAILED", "TIMED_OUT", "TIMEOUT",
                 "失败", "执行失败", "训练失败", "超时"}:
        return "warning"
    if state in {"STOPPED", "CANCELLED", "CANCELED", "TERMINATED", "ABORTED",
                 "已停止", "已取消", "已终止", "已暂停"}:
        return "stopped"
    return "waiting"


def wrap(lines, limit):
    for line in lines:
        text = clean(line)
        start = used = 0
        for i, c in enumerate(text):
            size = cells(c)
            if used + size > limit:
                yield text[start:i]
                start, used = i, 0
            used += size
        yield text[start:]


def moved(key, pos, count, page=1):
    if key == "home":
        return 0
    if key == "end":
        return max(0, count - 1)
    delta = {"up": -1, "down": 1, "tab": 1, "pgup": -page, "pgdn": page}.get(key, 0)
    return max(0, min(count - 1, pos + delta))


KEYS = {
    curses.KEY_UP: "up", curses.KEY_DOWN: "down", curses.KEY_LEFT: "left",
    curses.KEY_RIGHT: "right", curses.KEY_PPAGE: "pgup", curses.KEY_NPAGE: "pgdn",
    curses.KEY_HOME: "home", curses.KEY_END: "end", curses.KEY_DC: "delete",
    curses.KEY_ENTER: "enter", curses.KEY_BACKSPACE: "backspace", curses.KEY_BTAB: "up",
    "\r": "enter", "\n": "enter", "\x7f": "backspace", "\b": "backspace",
    "\x01": "home", "\x05": "end", "\x15": "clear", "\t": "tab",
}


def read_key(screen):
    """Accept both application-cursor sequences and ordinary arrows on macOS."""
    try:
        ch = screen.get_wch()
    except curses.error:
        return None  # Idle timeout, redraw the monitor status.
    if ch != "\x1b":
        return KEYS.get(ch, ch if isinstance(ch, str) else None)
    screen.timeout(0)
    try:
        prefix = screen.get_wch()
        if prefix not in ("[", "O"):
            curses.unget_wch(prefix)
            return "esc"
        code = screen.get_wch()
        if code in ("1", "3", "4", "5", "6"):
            if screen.get_wch() == "~":
                return {"1": "home", "3": "delete", "4": "end", "5": "pgup", "6": "pgdn"}[code]
            return None
        return {"A": "up", "B": "down", "C": "right", "D": "left",
                "H": "home", "F": "end"}.get(code)
    except curses.error:
        return "esc"
    finally:
        screen.timeout(450)


class TerminalMenu:
    def __init__(self, screen, app, errors, public_error):
        self.screen, self.app = screen, app
        self.errors, self.public_error = errors, public_error
        self.monitor = app.monitor
        self.focus = curses.A_REVERSE | curses.A_BOLD
        self.accent = curses.A_BOLD
        self.palette = {"user": self.accent, "label": 0, "muted": curses.A_DIM,
                        "ready": curses.A_BOLD, "running": curses.A_BOLD,
                        "waiting": curses.A_BOLD, "warning": curses.A_BOLD,
                        "success": curses.A_BOLD, "stopped": curses.A_BOLD}
        self.colored = False
        self.notice = ""
        self.task_pos = 0
        self._ticker_revision = None
        self._ticker_started = 0.0
        from training_download_menu import DownloadScreens
        self.down = DownloadScreens(self)
        screen.keypad(True)
        screen.timeout(450)
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(80)
        with suppress(curses.error):
            curses.curs_set(0)
        if curses.has_colors():
            with suppress(curses.error):
                curses.use_default_colors()
                # 在 256 色模式下使用更醒目的亮色，减少对终端主题基础色的依赖。
                colors = getattr(curses, "COLORS", 8)
                red, cyan, yellow = curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_YELLOW
                green, white = curses.COLOR_GREEN, curses.COLOR_WHITE
                if colors >= 256:
                    red, cyan, yellow = 203, 51, 226  # #ff5f5f, #00ffff, #ffff00
                    green, white = 46, 231  # #00ff00, #ffffff
                elif colors >= 16:
                    red, cyan, yellow = 9, 14, 11
                    green, white = 10, 15
                for i, (role, color) in enumerate((
                        ("user", cyan), ("running", green),
                        ("waiting", yellow), ("warning", red),
                        ("success", cyan), ("stopped", curses.COLOR_MAGENTA), ("ready", white)), 1):
                    curses.init_pair(i, color, -1)
                    self.palette[role] |= curses.color_pair(i)
                self.accent = self.palette["user"]
                self.colored = True

    def line(self, y, text, style=0, *, x=2, fill=False):
        n = self.w - x - 1
        if not (0 <= y < self.h and n > 0):
            return
        text = clip(clean(text), n)
        if fill:
            text += " " * (n - width(text))
        with suppress(curses.error):  # Terminal may have been resized during a redraw.
            self.screen.addstr(y, x, text, style)

    def right(self, y, text, style=0, *, identifier=""):
        """同分隔线右端对齐。窄窗口优先保留完整的任务编号。"""
        space = max(0, self.w - 4)
        text = clean(text)
        if identifier:
            code = clean(identifier)
            room = space - width(code)
            if room <= 4:
                text = code
            elif room == width(text) + 1:
                text += " " + code
            else:
                text = shorten(text, room - 2) + "  " + code
        text = shorten(text, space)
        self.line(y, text, style, x=self.w - 2 - width(text))

    def frame(self, title, *hints, show_monitor=True, notes=0):
        """底部依次放下载进度、当前页面提示和快捷键。返回预留提示区的首行。"""
        self.h, self.w = self.screen.getmaxyx()
        self.screen.erase()
        footer = self.h - len(hints) - notes
        self.end = footer - 1
        if not self.down.expanded and self.end >= 8:
            jobs = [job for job in self.down.queue.items if job.active]
            current = next((job for job in jobs if job.state != "排队中"), jobs[0] if jobs else None)
            if current:
                self.end -= 1
                self.status_line(self.end + 1, self.down.progress(current, self.w - 3))
        self.line(0, title, self.accent)
        if show_monitor:
            status = "补位运行中" if self.monitor.running else "补位已暂停"
            style = self.palette["running"] if self.monitor.running else curses.A_DIM
            self.right(0, status, style)
        rule = "─" * max(0, self.w - 4)
        self.line(1, rule, curses.A_DIM)
        self.ticker(self.end)
        for y, hint in enumerate(hints, self.h - len(hints)):
            if width(hint) > self.w - 4:
                # 各按键组之间用两个以上空格分隔。先压缩留白，再收紧组内间隔。
                groups = [part.strip() for part in hint.split("  ") if part.strip()]
                hint = " ".join(groups)
                if width(hint) > self.w - 4:
                    hint = " ".join(part.replace(" ", "") for part in groups)
            self.right(y, hint)
        return footer

    def ticker(self, y):
        """一次显示一条动态，定时切换；新动态立即显示。"""
        activity = getattr(self.app, "activity", None)
        revision, events = activity.snapshot() if activity else (0, ())
        now = time.monotonic()
        if revision != self._ticker_revision:
            self._ticker_revision, self._ticker_started = revision, now
        label = "动态  "
        room = max(0, self.w - 3 - width(label))
        if events:
            index = int(max(0, now - self._ticker_started) // 4) % len(events)
            stamp, message, role = events[index]
            stamp = stamp + "  "
            parts = [("muted", stamp), (role, shorten(clean(message), room - width(stamp)))]
        else:
            parts = [("muted", "暂无新动态")]
        self.status_line(y, [("user", label), *parts])

    def key(self, cursor=None):
        small = self.h < 13 or self.w < 44
        if small:
            self.screen.erase()
            self.line(0, "请放大终端至 44 列、13 行以上")
            self.line(1, "Esc 返回")
            cursor = None
        with suppress(curses.error):
            if cursor:
                self.screen.move(*cursor)
            curses.curs_set(int(cursor is not None))
        self.screen.refresh()
        key = read_key(self.screen)
        if (not small and cursor is None and not self.down.expanded
                and key in ("j", "J")):
            self.down.show_queue()
            return None
        return key if not small or key == "esc" else None

    def list_rows(self, count, pos, label, *, top=3, reserve=0, moving=False):
        size = max(1, self.end - top - reserve)
        first = max(0, min(pos - size // 2, count - size))
        for i in range(first, min(count, first + size)):
            current = i == pos
            pointer = ("◆" if moving else "▶") if current else " "
            self.line(top + i - first, f" {pointer}  {label(i)}",
                      self.focus if current else 0, fill=current)
        return size

    def panel(self, top, height, title, indices, current, label, empty, *, count=True, anchor=None):
        """固定标题，按行数分页。两栏可独立滚动。"""
        size = max(1, height - 1)
        index = current if current in indices else anchor
        page = indices.index(index) // size if index in indices else 0
        pages = max(1, (len(indices) + size - 1) // size)
        heading = f"{title}  ·  {len(indices)} 项" if count else title
        if pages > 1:
            heading += f"    第 {page + 1}/{pages} 页"
        self.line(top, heading, self.accent)
        if not indices:
            self.line(top + 1, "    " + empty, curses.A_DIM)
        for offset, index in enumerate(indices[page*size:(page+1)*size], 1):
            focused = index == current
            prefix = " ▶  " if focused else "    "
            parts = label(index)
            if isinstance(parts, str):
                parts = [("label", parts)]
            self.status_line(top + offset, [("label", prefix), *parts], focused=focused)
        return size

    def choose(self, title, options, intro="", *, pos=0):
        """A shared arrow selector for action lists and safe-default confirmations."""
        while True:
            self.frame(title, "↑↓ 选择    Enter 确认    Esc 返回")
            self.line(2, intro)
            self.list_rows(len(options), pos, lambda i: options[i][1], top=4)
            key = self.key()
            if key == "esc":
                return None
            if key == "enter":
                return options[pos][0]
            for action, _ in options:
                if len(action) == 1 and key and key.lower() == action:
                    return action
            pos = moved(key, pos, len(options))

    def confirm(self, title, message, label):
        return self.choose(title, [("cancel", "取消"), ("confirm", label)], message) == "confirm"

    def viewer(self, title, lines, refresh=None, *, download=None):
        top = 0
        cache = None
        while True:
            hint = "↑↓ 滚动   Esc 返回" + ("   R 刷新" if refresh else "")
            if download:
                hint += "   D 下载"
            self.frame(title, hint)
            if cache != self.w:
                data = list(wrap(lines, max(4, self.w - 5)))
                cache = self.w
            size = max(1, self.end - 2)
            top = min(top, max(0, len(data) - size))
            for i, line in enumerate(data[top:top + size], 2):
                self.line(i, line)
            key = self.key()
            if key in ("esc", "enter", "q"):
                return
            if download and key in ("d", "D"):
                download()
                continue
            if refresh and key in ("r", "R"):
                lines, top, cache = refresh(), 0, None
            top = moved(key, top, len(data) - size + 1, size)

    def logs(self):
        """只在主线程绘制。向上翻阅时固定快照，恢复跟随后再补上新消息。"""
        follow, events, data, columns, top = True, (), [], None, 0
        while True:
            state = "实时跟随" if follow else "暂停滚动"
            self.frame("巡检日志  ·  " + state, "↑↓ 滚动   PgUp/PgDn 翻页   Esc 返回",
                       "空格 暂停或继续滚动   End 回到最新")
            latest = tuple(self.app.events.copy()) if follow else events
            if columns != self.w or latest != events:
                columns, events = self.w, latest
                data = list(wrap(events or ("还没有巡检日志。启动自动补位后，消息会出现在这里。",),
                                 max(4, columns - 5)))
                newest = len(data) - len(list(wrap(events[-1:], max(4, columns - 5))))
            size = max(1, self.end - 2)
            last = max(0, len(data) - size)
            top = last if follow else min(top, last)
            for y, line in enumerate(data[top:top + size], 2):
                self.line(y, line, self.accent if follow and y - 2 + top >= newest else 0)
            key = self.key()
            if key in ("esc", "enter", "q"):
                return
            if key == " ":
                follow = not follow
            elif key in ("end", "r", "R"):
                follow = True
            elif key in ("home", "up", "down", "pgup", "pgdn"):
                top = moved(key, top, last + 1, size)
                follow = key in ("down", "pgdn") and top == last

    def form(self, title, labels, values, *, accept, secret=False, hint="", save=None, scripts=False,
             startup=False):
        """Prefill values, allow editing in place and apply only after the final Enter."""
        positions = list(map(len, values))
        idx, error = 0, ""
        while True:
            last = idx == len(labels) - 1
            self.frame(title, "↑↓ 切换    ←→ 移动光标    Ctrl+U 清空" if len(labels) > 1
                       else "←→ 移动光标    Ctrl+U 清空",
                       f"Enter {accept if last else '下一项'}    Esc {'进入本地模式' if startup else '取消'}",
                       show_monitor=not startup)
            self.line(2, error or hint, curses.A_BOLD if error else 0)
            for i, (label, value) in enumerate(zip(labels, values)):
                y = (3 + i * 2) if self.end < 12 and len(labels) >= 3 else (4 + i * 3)
                self.line(y, label, self.accent if i == idx else 0)
                visible = "*" * len(value) if secret else clean(value)
                if i == idx:
                    before = visible[:positions[i]]
                    tail = clip(before[::-1], max(0, self.w - 10))[::-1]
                    visible = tail + visible[positions[i]:]
                    cursor = (y + 1, 4 + width(tail))
                self.line(y + 1, "  " + visible, curses.A_REVERSE if i == idx else 0, fill=i == idx)
            key = self.key(cursor)
            text, pos = values[idx], positions[idx]
            if key == "esc":
                raise Cancelled
            if scripts and key == "\x06":  # Ctrl+F
                files = self.app.scripts()
                if not files:
                    error = "清单目录里没有 .sh 文件，可直接输入命令"
                    continue
                selected = self.choose("选择启动文件", [(f, f) for f in files],
                                       "Enter 填入命令，Esc 返回编辑")
                if selected:
                    idx, error = 1, ""
                    values[idx] = selected
                    positions[idx] = len(selected)
                continue
            if key == "enter" and last:
                if startup and not text:
                    error = "请输入" + labels[idx]
                    continue
                try:
                    return save(*values) if save else values[0]
                except self.errors as exc:
                    error = self.public_error(exc)
                continue
            if key in ("up", "down", "tab", "enter"):
                idx = (idx + (-1 if key == "up" else 1)) % len(labels)
                continue
            if key is None:
                continue
            error = ""
            if key == "left":
                pos = max(pos - 1, 0)
            elif key == "right":
                pos = min(pos + 1, len(text))
            elif key == "home":
                pos = 0
            elif key == "end":
                pos = len(text)
            elif key == "clear":
                text, pos = "", 0
            elif key == "backspace" and pos:
                text, pos = text[:pos-1] + text[pos:], pos - 1
            elif key == "delete":
                text = text[:pos] + text[pos+1:]
            elif len(key) == 1 and key.isprintable():
                text, pos = text[:pos] + key + text[pos:], pos + 1
            values[idx], positions[idx] = text, pos

    def prompt(self, label, secret, *, startup=False):
        value = self.form("登录学习平台", [label], [""], accept="登录" if startup and secret else "继续",
                          secret=secret, hint=self.app.username or "仅用于本次登录", startup=startup)
        if not value:
            raise Cancelled
        self.busy("登录学习平台", "正在登录…")
        return value

    def startup_login(self):
        def prompt(label, secret):
            return self.prompt(label, secret, startup=True)

        while True:
            try:
                if self.app.session.env_file and self.app.api is None:
                    self.busy("登录学习平台", "正在登录学习平台…")
                self.app.startup_login(prompt)
                return
            except (Cancelled, KeyboardInterrupt):
                return
            except self.errors as exc:
                error = self.public_error(exc)
            while True:
                self.frame("登录未完成", "Enter 重试    Esc 进入本地模式", show_monitor=False)
                for y, line in enumerate(wrap([error], max(4, self.w - 5)), 3):
                    if y >= self.end:
                        break
                    self.line(y, line, self.palette["warning"])
                key = self.key()
                if key == "esc":
                    return
                if key == "enter":
                    break

    def busy(self, title, message="正在连接学习平台…"):
        footer = self.frame(title, notes=1)
        self.right(footer, message, self.accent)
        self.screen.refresh()

    def change(self, rows, index):
        row = rows[index] if index is not None else {}
        values = [str(row.get(name) or "") for name in ("name", "command")]
        adding = index is None

        def save(name, command):
            self.app.update(rows, index, name=name.strip(), command=command)
            self.notice = "已加入待确认，按 C 确认后移至上栏" if adding else "已保存修改"
            return len(rows) if adding else index

        return self.form("添加本地任务" if adding else "修改本地任务",
                         ["任务名称", "启动命令或 @script.sh   Ctrl+F 选脚本"], values, accept="保存",
                         hint="保存进下栏，确认后才会排队" if adding else "保存后保留所在栏位",
                         save=save, scripts=True)

    def reorder(self, rows, index):
        group = [r for r in rows if r.get("_draft") == rows[index].get("_draft")]
        if len(group) < 2:
            self.notice = "同一栏至少有两项时才能排序"
            return index

        def next_key(order, pos, moving):
            self.frame("调整顺序", "↑↓ 移动任务    空格 放下" if moving else "↑↓ 选择任务    空格 选中",
                       "Enter 保存顺序    Esc 放弃更改")
            state = "移动中" if moving else "选择中"
            self.line(2, f"{state}  {pos+1}/{len(group)}   仅调整本栏顺序")
            self.list_rows(len(group), pos, lambda i: group[order[i]].get("name") or "未命名",
                           moving=moving)
            key = self.key()
            return {"esc": "cancel", "enter": "save", " ": "toggle"}.get(key, key)

        position = self.app.reorder(rows, index, next_key)
        if position is None:
            return None
        self.notice = "已保存本地顺序"
        return position

    def task_action(self, rows, index, key):
        popup = key == "enter"
        name = (rows[index].get("name") or "未命名") if rows else ""
        choices = [("v", "V    查看详情与启动命令"), ("e", "E    修改任务"),
                   (" ", "空格 调整顺序"), ("d", "D    删除本地任务"), ("a", "A    添加新任务")]
        draft = bool(rows and rows[index].get("_draft"))
        if draft:
            choices.insert(0, ("c", "C    确认，加入待提交队尾"))
        else:
            choices.append(("c", "C    暂缓，放回待确认"))
        choices.append(("k", "K    检查全部任务配置"))
        while True:
            if popup:
                pos = next((i for i, option in enumerate(choices) if option[0] == key), 0)
                key = self.choose("任务操作", choices, name, pos=pos)
                if key is None:
                    return None
            try:
                if key == "v":
                    self.viewer("任务详情", self.app.details(rows[index]))
                elif key == "k":
                    self.check()
                else:
                    # Browsing leaves polling live. Only a pending change blocks a new send.
                    with self.monitor.guard:
                        if key == "c":
                            dest = self.app.move(rows, index)
                            self.notice = "已确认，移至待提交队尾" if draft else "已暂缓，放回待确认"
                            return dest
                        if key in {"a", "e"}:
                            return self.change(rows, index if key == "e" else None)
                        if key == " ":
                            position = self.reorder(rows, index)
                            if position is not None:
                                return position
                        if key == "d" and self.confirm("删除本地任务", name, "确认删除（云端任务不变）"):
                            self.app.update(rows, index, delete=True)
                            self.notice = "已从本地清单删除，云端任务不受影响"
                            return index
            except Cancelled:
                pass
            if not popup:
                return None

    def tasks(self):
        rows = self.app.rows()
        query = self.notice = ""
        current = min(self.task_pos, max(0, len(rows) - 1))
        while True:
            # 发送回执会在后台移除上栏条目。以名称保留原选择，避免误操作下一条。
            fresh = self.app.rows()
            if fresh != rows:
                old = rows[current].get("name") if rows and current < len(rows) else None
                rows = fresh
                current = next((i for i, r in enumerate(rows) if r.get("name") == old),
                               min(current, max(0, len(rows) - 1)))
            indices = [i for i, r in enumerate(rows)
                       if not query or query.casefold() in str(r.get("name", "")).casefold()]
            pos = indices.index(current) if current in indices else 0
            if indices:
                self.task_pos = current = indices[pos]
            ready = [i for i in indices if not rows[i].get("_draft")]
            drafts = [i for i in indices if rows[i].get("_draft")]
            action = ("C 确认到上栏" if current in drafts else "C 暂缓到下栏") if indices else "R 刷新"
            if self.screen.getmaxyx()[1] < 90:
                hints = (f"↑↓选择 Tab换栏 {action.replace(' ', '')} /查找",
                         "Enter操作 空格排序 K检查 Esc返回")
            else:
                hints = (f"↑↓ 选择  Tab 换栏  {action}  / 查找  A 新增  E 修改",
                         "D 删除  V 详情  空格排序  Enter 操作  K 检查全部配置  Esc 返回")
            footer = self.frame("本地任务管理", *hints, notes=1)
            upper = max(2, (self.end - 2) // 2)
            empty = "没有匹配项" if query else "暂无任务"
            def label(i):
                return str(rows[i].get("name") or "未命名")
            up_size = self.panel(2, upper, "待提交", ready, current, label,
                                 empty if query else "在下栏按 C 确认后加入")
            down_size = self.panel(2 + upper, self.end - 2 - upper, "待确认", drafts, current, label,
                                   empty if query else "按 A 新增任务")
            hint = "Esc 清除筛选  ·  " + query if query else "新任务要先确认才会提交"
            if indices and not query:
                cmd = str(rows[current].get("command", ""))
                hint = cmd if cmd.startswith("@") else "自定义命令  ·  V 查看内容"
            self.right(footer, self.notice or hint, self.accent if self.notice else curses.A_DIM)
            key = self.key()
            if not key:
                continue
            key = key.lower()
            self.notice = ""
            if key == "esc":
                if query:
                    query = ""
                    continue
                return
            try:
                if key == "/":
                    query = self.form("查找本地任务", ["任务名称关键词"], [query], accept="查找").strip()
                    continue
                if key == "r":
                    self.notice = "已重新读取清单"
                    continue
                if key == "k":
                    self.check()
                    continue
                if key == "tab":
                    other = ready if current in drafts else drafts
                    if other:
                        current = other[0]
                    continue
                if key in ("delete", "backspace"):
                    key = "d"
                if not rows and key == "enter":
                    key = "a"
                if key == "a" or (indices and key in {"enter", "e", "d", " ", "v", "c"}):
                    result = self.task_action(rows, current, key)
                    if result is not None:
                        rows = self.app.rows()
                        current = min(result, max(0, len(rows) - 1))
                        query = ""
                elif indices:
                    size = down_size if current in drafts else up_size
                    current = indices[moved(key, pos, len(indices), size)]
            except Cancelled:
                pass
            except self.errors as exc:
                self.viewer("操作未完成", [self.public_error(exc)])

    def history(self):
        def fetch():
            self.busy("训练历史")
            return self.app.online("history", self.prompt)

        live, past = fetch()
        current = 0
        last_past = len(live)
        while True:
            rows = live + past
            up = list(range(len(live)))
            down = list(range(len(live), len(rows)))
            footer = self.frame("训练历史  ·  北京时间", "←→ 或 PgUp/PgDn 翻历史   ↑↓ 选择",
                                "Tab 换栏  Enter 详情  D 下载  R 刷新  Esc 返回", notes=1)
            if self.w >= 90:
                stamp, span, status_cols = slice(None), 20, 14
                headings = ("开始时间（提交）", "结束时间（最近同步）")
            elif self.w >= 62:
                stamp, span, status_cols = slice(5, 16), 11, 11
                headings = ("开始(提交)", "结束(同步)")
            else:
                stamp, span, status_cols = slice(11, 16), 5, 7
                headings = ("开始", "同步")

            gap = "  " if self.w >= 66 else " "
            # 扣掉左右留白、选择指针、时间、状态和列间距。时长始终贴右。
            remaining = self.w - 8 - 2 * span - status_cols - 4 * len(gap)

            def date_cell(value):
                return fit(value[stamp] if value else "—", span)

            def last_columns(name, duration):
                duration = " " * max(0, 8 - width(duration)) + duration
                return gap + fit(name, remaining - width(duration)) + gap + duration

            title = gap.join(fit(text, span) for text in headings)
            tail = last_columns("任务名称" if remaining >= 16 else "任务", "持续时间")
            self.line(2, f"    {title}{gap}{fit('状态', status_cols)}{tail}", curses.A_DIM)
            upper = max(2, min(len(live) + 1, (self.end - 3) // 2))

            def label(i):
                row = rows[i]
                times = date_cell(row["submitted"]) + gap + date_cell(row["observed"])
                duration = self.app.history_duration(row)
                return [("label", times + gap),
                        (state_role(row["state"]), fit(row["state"], status_cols)),
                        ("label", last_columns(clean(row["name"]), duration))]

            run = sum(row["state"] == "RUNNING" for row in live)
            heading = f"正在运行 {run} 项" + (f" · 排队等 {len(live)-run} 项" if len(live) > run else "")
            self.panel(3, upper, heading, up, current, label, "暂无运行或排队任务", count=False)
            if current in down:
                last_past = current
            page = self.panel(3 + upper, self.end - 3 - upper, "历史任务", down, current, label,
                              "暂无已结束任务", anchor=last_past)
            if rows:
                row = rows[current]
                self.right(footer, "腾讯云任务编号" if row["remote_id"] else "平台请求编号",
                           curses.A_DIM, identifier=row["remote_id"] or row["id"])
            key = self.key()
            if not key:
                continue
            key = key.lower()
            if key in ("esc", "q"):
                return
            if key == "r":
                uid = rows[current]["id"] if rows else None
                live, past = fetch()
                last_past = len(live)
                current = next((i for i, r in enumerate(live + past) if r["id"] == uid),
                               len(live) if past else 0)
            elif key in ("enter", "v") and rows:
                pick = rows[current]
                self.viewer("任务详情  ·  北京时间", self.app.history_details(pick),
                            download=(lambda: self.down.history(pick)) if current in down else None)
            elif key == "d" and rows:
                self.down.history(rows[current])
            elif key == "tab" and live and past:
                current = 0 if current in down else last_past
            elif key in ("pgup", "pgdn", "left", "right") and past:
                number = (last_past - len(live)) // page
                delta = 1 if key in ("pgdn", "right") else -1
                number = max(0, min((len(past)-1)//page, number + delta))
                current = len(live) + number * page
            elif rows:
                current = moved(key, current, len(rows))

    def check(self):
        title = "检查全部任务配置"

        def fetch():
            self.busy(title, "正在检查待提交和待确认两栏的所有任务…")
            return self.app.online("check", self.prompt)

        self.viewer(title, fetch(), fetch)

    def output_operation(self, title, action, *, total=0, **kwargs):
        operation = OutputOperation(action, **kwargs)
        started, last_current = time.monotonic(), ""
        while operation.thread.is_alive():
            try:
                state = operation.status()
                if state["current"] != last_current:
                    started, last_current = time.monotonic(), state["current"]
                footer = self.frame(title, "Esc 停止后续操作", notes=1)
                self.line(3, state["phase"], self.accent)
                if total:
                    self.line(5, f"已完成 {state['completed']} / {total}")
                if state["current"]:
                    self.line(7, clean(state["current"]))
                if action == "upload" and state["current"]:
                    amount = state["bytes"]
                    size = state.get("size", 0)
                    speed = amount / max(1, time.monotonic() - started)
                    percent = int(100 * amount / size) if size else 0
                    self.line(9, f"{percent}%  {file_size(amount)}/{file_size(size)}    {file_size(speed)}/s")
                if operation.stop.is_set():
                    self.right(footer, "正在停止；已提交的请求会先等待结果", self.accent)
                elif state["phase"] in ("正在提交，等待校验", "正在校验", "正在删除"):
                    self.right(footer, "当前请求结束后可停止", curses.A_DIM)
                if self.key() == "esc":
                    operation.cancel()
            except KeyboardInterrupt:
                operation.cancel()
        operation.thread.join()
        return operation.status()

    def output_review(self, title, lines):
        top, old_width, rows = 0, 0, []
        while True:
            self.frame(title, "↑↓ 滚动  PgUp/PgDn 翻页  Enter 下一步  Esc 取消")
            if self.w != old_width:
                rows = list(wrap(lines, max(4, self.w - 5)))
                old_width = self.w
            page = max(1, self.end - 2)
            top = min(top, max(0, len(rows) - page))
            for i, line in enumerate(rows[top:top + page], 2):
                self.line(i, line)
            key = self.key()
            if key == "esc":
                return False
            if key == "enter":
                return True
            top = moved(key, top, max(0, len(rows) - page) + 1, page)

    @staticmethod
    def output_version_note(status):
        return {"Enabled": "COS 已开启版本控制：删除会创建删除标记，历史版本仍保留并可能产生费用。",
                "Suspended": "COS 版本控制已暂停：删除可能无法恢复，请先确认备份。",
                "Disabled": "COS 未开启版本控制：删除后可能无法恢复，请先确认备份。"}.get(
                    status, "无法确认 COS 版本控制状态：删除后可能无法恢复，请先确认备份。")

    @staticmethod
    def output_overwrite_note(status):
        return {"Enabled": "COS 已开启版本控制：同名上传会产生新版本，历史版本仍保留。",
                "Suspended": "COS 版本控制已暂停：覆盖可能无法恢复，请先确认备份。",
                "Disabled": "COS 未开启版本控制：覆盖后可能无法恢复，请先确认备份。"}.get(
                    status, "无法确认 COS 版本控制状态：覆盖后可能无法恢复，请先确认备份。")

    def output_upload(self, browser):
        choice = self.choose("上传到 COS", [("files", "选择 Mac 文件（可多选）"),
                                         ("folder", "选择 Mac 文件夹"),
                                         ("path", "输入本地文件或文件夹路径")],
                             "目标目录  " + browser.current.prefix)
        if not choice:
            return ""
        if choice == "path":
            path = self.form("输入上传路径", ["本机文件或文件夹的完整路径"], [""],
                             accept="继续").strip()
            paths = [path] if path else []
        else:
            self.busy("上传到 COS", "正在打开 Mac 文件选择器…")
            paths = choose_finder(folder=choice == "folder")
        if not paths:
            return "已取消上传"
        files = sources(paths, browser.current.prefix)
        state = self.output_operation("上传前核对 COS", "upload-plan", keys=[f["key"] for f in files])
        if state["error"]:
            self.viewer("无法准备上传", [state["error"]])
            return ""
        plan = state["result"]
        collisions = {item["key"] for item in plan["items"] if item["expected"] is not None}
        lines = [f"目标：cos://{reader.BUCKET}/{browser.current.prefix}",
                 f"文件 {len(files)} 个，共 {file_size(sum(f['size'] for f in files))}；空文件夹不会上传。",
                 f"同名对象 {len(collisions)} 个" + ("，上传会替换当前对象。" if collisions else "。"), ""]
        for item in files:
            marker = "[同名] " if item["key"] in collisions else ""
            lines.extend([f"{marker}{item['key']}  ({file_size(item['size'])})", "  本机  " + item["path"]])
        if collisions:
            lines += ["", self.output_overwrite_note(plan["versioning"])]
        if not self.output_review("上传预览  ·  请核对文件和位置", lines):
            return "已取消上传"
        if collisions:
            answer = self.form("确认覆盖同名对象", ["输入 覆盖 确认上传（其他内容或 Esc 取消）"],
                               [""], accept="确认").strip()
            if answer != "覆盖":
                return "已取消上传"
        elif not self.confirm("确认上传", f"将 {len(files)} 个文件上传到当前 COS 目录。", "确认上传"):
            return "已取消上传"
        state = self.output_operation("正在上传 COS", "upload", total=len(files),
                                      files=files, items=plan["items"])
        return self.output_result(browser, "上传", state, len(files))

    def output_delete(self, browser, keys):
        state = self.output_operation("删除前核对 COS", "delete-plan", keys=sorted(keys))
        if state["error"]:
            self.viewer("无法准备删除", [state["error"]])
            return "", False
        plan = state["result"]
        items = plan["items"]
        lines = [f"将删除以下 {len(items)} 个 COS 对象，共 "
                 f"{file_size(sum(item['expected']['size'] for item in items))}。",
                 self.output_version_note(plan["versioning"]),
                 "运行中的训练可能继续写入，请确认这些文件当前没有使用。", ""]
        lines += [f"{item['key']}  ({file_size(item['expected']['size'])})" for item in items]
        if not self.output_review("删除预览  ·  请核对每个对象", lines):
            return "已取消删除", False
        answer = self.form("确认删除 COS 对象", ["输入 删除 确认（其他内容或 Esc 取消）"],
                           [""], accept="确认").strip()
        if answer != "删除":
            return "已取消删除", False
        state = self.output_operation("正在删除 COS 对象", "delete", total=len(items), items=items)
        return self.output_result(browser, "删除", state, len(items)), True

    def output_result(self, browser, action, state, total):
        count, error = state["completed"], state["error"]
        text = f"{action}完成 {count}/{total}" if not error else f"{action}已停止，完成 {count}/{total}"
        activity = getattr(self.app, "activity", None)
        if activity:
            activity.add(f"COS {text}", "warning" if error else "success")
        details = [text]
        if error:
            details += ["", error, "", "当前对象：" + state["current"]]
        try:
            browser.refresh()
        except self.errors:
            details += ["", "目录刷新失败，返回后按 R 重新读取。"]
        if error or len(details) > 1:
            self.viewer(f"COS {action}结果", details)
        return text

    def outputs(self):
        browser = Outputs()
        marked = set()

        def fetch(entry):
            self.busy("训练产出  ·  COS", "正在读取 COS 文件信息或日志…")
            return browser.details(entry, preview=True)

        notice = ""
        try:
            route = "本机直连 COS" if direct_cos() else "通过 SSH 连接中转机"
            self.busy("训练产出  ·  COS", f"{route}，正在读取 {reader.ROOT}…")
            try:
                browser.refresh()
            except self.errors as exc:
                self.viewer("暂时无法读取训练产出", [self.public_error(exc), "", "返回后按 R 重试。"])
            while True:
                folder = browser.current
                entries = folder.visible
                selected = entries[folder.pos] if entries else None
                if self.screen.getmaxyx()[1] < 55:
                    hints = ("↑↓选择 Enter打开 /筛选 R刷新 V路径 Q退出",
                             "空格选 A全 X清 D下载 U上传 K删除 Esc退")
                elif self.screen.getmaxyx()[1] < 90:
                    hints = ("↑↓选择 Enter打开 /筛选 R刷新 V路径 Q退出",
                             "空格多选 A全选 X清空 D下载 U上传 K删除 Esc返回")
                else:
                    hints = ("↑↓ 选择  Enter 打开  PgUp/PgDn 翻页  / 筛选  R 刷新  V 路径",
                             "空格 多选  A 本页全选  X 清空  D 下载  U 上传  K 删除  Q 退出  Esc 返回")
                footer = self.frame("训练产出  ·  COS", *hints, notes=1)
                path = clean(folder.prefix)
                if width(path) > self.w - 4:
                    path = "…/" + clip(path[::-1], self.w - 7)[::-1]
                self.line(2, path, curses.A_DIM)
                wide = self.w >= 86 and any(row.modified for row in entries)

                def label(i, rows=entries, show_time=wide):
                    item = rows[i]
                    size = "      目录" if item.folder else f"{file_size(item.size):>10}"
                    mark = "[✓] " if folder.prefix + item.name in marked else ("[ ] " if marked else "")
                    row = f"{mark}{size}   {clean(item.name)}"
                    if not show_time:
                        return row
                    limit = self.w - 29
                    if width(row) > limit:
                        row = clip(row, limit - 1) + "…"
                    return row + " " * (limit - width(row) + 2) + item.modified

                title = "目录与文件" if not folder.query else "筛选  " + clip(folder.query, 16)
                if marked:
                    title += f"  ·  已选 {len(marked)} 项"
                empty = "没有匹配项，Esc 清除筛选" if folder.query else "暂无文件，按 R 刷新"
                page = self.panel(3, self.end - 3, title, range(len(entries)),
                                  folder.pos, label, empty)
                if folder.query:
                    hint = "Esc 清除筛选   ·   " + folder.query
                elif selected:
                    hint = selected.name
                    if selected.modified:
                        hint = "修改时间（北京） " + selected.modified + "   ·   " + hint
                else:
                    hint = "U 上传到当前目录   ·   Q 退出浏览"
                self.right(footer, notice or hint, self.accent if notice else curses.A_DIM)
                key = self.key()
                if not key:
                    continue
                key = key.lower()
                notice = ""
                try:
                    if key == "q":
                        return
                    if key == "x":
                        marked.clear()
                        continue
                    if key == " " and selected:
                        marked.symmetric_difference_update([folder.prefix + selected.name])
                        continue
                    if key == "a":
                        start = folder.pos // page * page
                        visible = {folder.prefix + e.name for e in entries[start:start + page]}
                        if visible <= marked:
                            marked.difference_update(visible)
                        else:
                            marked.update(visible)
                        continue
                    if key == "d" and (selected or marked):
                        if self.down.outputs(browser, marked or {folder.prefix + selected.name}):
                            marked.clear()
                            notice = "已加入下载队列，按 J 查看"
                        continue
                    if key == "u":
                        notice = self.output_upload(browser)
                        continue
                    if key == "k" and (selected or marked):
                        notice, applied = self.output_delete(browser, marked or {folder.prefix + selected.name})
                        if applied:
                            marked.clear()
                        continue
                    if key in ("esc", "left", "backspace", "b"):
                        if folder.query:
                            original = folder.entries.index(selected) if selected else 0
                            folder.query, folder.pos = "", original
                        elif not browser.back():
                            return
                    elif key == "/":
                        term = self.form("筛选训练产出", ["当前目录名称关键词"], [folder.query],
                                         accept="筛选").strip()
                        folder.query, folder.pos = term, 0
                    elif key == "r":
                        self.busy("刷新训练产出", "正在重新读取当前目录…")
                        browser.refresh()
                        notice = "已刷新当前目录"
                    elif key == "v":
                        self.viewer("产出路径  ·  COS", browser.details(selected))
                    elif key in ("enter", "right") and selected:
                        if selected.folder:
                            self.busy("打开训练产出", "正在读取 " + selected.name)
                            browser.enter(selected)
                        elif selected.previewable:
                            self.viewer("产出文件  ·  COS", fetch(selected),
                                        lambda entry=selected: fetch(entry))
                        else:
                            self.viewer("产出文件  ·  COS", browser.details(selected, preview=True))
                    else:
                        folder.pos = moved(key, folder.pos, len(entries), page)
                except Cancelled:
                    pass
                except self.errors as exc:
                    self.viewer("无法读取训练产出", [self.public_error(exc)])
        finally:
            browser.close()

    def toggle(self):
        if self.monitor.running:
            self.monitor.stop()
            self.notice = "自动补位已暂停，云端任务继续运行"
            return
        count = sum(not r.get("_draft") for r in self.app.rows())
        if self.confirm("启动自动补位", f"待提交 {count} 项。有空位时自动提交，待确认任务不会发送。",
                        "确认启动自动补位"):
            self.busy("启动自动补位")
            self.app.online("start", self.prompt)

    def status_line(self, y, parts, *, focused=False):
        style = self.focus if focused else 0
        if not self.colored:
            self.line(y, "".join(text for _, text in parts), style, fill=focused)
            return
        x = 2
        for i, (role, text) in enumerate(parts):
            self.line(y, text, style | self.palette[role], x=x, fill=focused and i == len(parts)-1)
            x += width(text)

    def home_frame(self):
        """用户名与云端始终同排，空间不足时本地队列和补位另起一行。"""
        cloud, note = self.app.cloud_display(compact=self.screen.getmaxyx()[1] < 70)
        notes = [note] if note else []
        message = self.notice or self.monitor.failure
        if message and (not note or note[1] != message):
            notes.insert(0, ("user" if self.notice else "warning", message))
        footer = self.frame("训练队列  /  主菜单", "↑↓ 选择  Enter 确认  J 下载队列  Esc 退出",
                            show_monitor=False, notes=len(notes))
        for y, (role, text) in enumerate(notes, footer):
            self.right(y, text, self.palette[role])

        available = self.w - 4
        status = "补位运行中" if self.monitor.running else "补位已暂停"
        local = self.app.local_parts()
        account = clean(self.app.username or "未指定")
        suffix = [("muted", "  ·  " if self.w >= 70 else " · "), *cloud] if cloud else []
        room = available - sum(width(text) for _, text in suffix)
        identity = [("user", shorten(account, room)), *suffix]
        queue = [("muted", "  │  "), *local]
        top = self.end - 1
        if width(account) + sum(width(s) for _, s in queue) + width(status) + 3 <= room:
            self.status_line(top, [*identity, *queue])
        else:
            self.status_line(top, identity)
            top -= 1
            self.status_line(top, local)
        self.right(top, status, self.palette["running" if self.monitor.running else "muted"])
        return self.end - top

    def home(self, pos):
        while True:
            toggle = "暂停自动补位" if self.monitor.running else "启动自动补位"
            items = [("t", "本地任务管理"), ("r", "训练历史"), ("o", "训练产出  ·  COS"),
                     ("d", "模型下载"), ("p", toggle), ("l", "巡检日志"), ("q", "退出")]
            reserve = self.home_frame()
            self.list_rows(len(items), pos,
                           lambda i: f"{items[i][0].upper()}    {items[i][1]}",
                           top=max(1, min(3, self.end - reserve - len(items))), reserve=reserve)
            key = self.key()
            if key:
                self.notice = ""
            if key == "enter":
                return pos, items[pos][0]
            if key == "esc":
                return pos, "q"
            for i, (code, _) in enumerate(items):
                if key and key.lower() == code:
                    return i, code
            pos = moved(key, pos, len(items))

    def run(self, *, outputs_only=False):
        try:
            return self._run(outputs_only=outputs_only)
        finally:
            self.down.queue.close()

    def _run(self, *, outputs_only=False):
        if outputs_only:
            while True:
                self.outputs()
                if self.down.can_exit():
                    return 0
        if self.app.auto_login:
            self.startup_login()
        else:
            self.notice = "本地模式。配置 learning_url 和 auth_url 后可登录。"
        pos = 0
        while True:
            try:
                pos, action = self.home(pos)
                self.notice = ""
                if action == "q":
                    if not self.down.can_exit():
                        continue
                    if not self.monitor.running or self.confirm(
                            "退出训练队列", "退出将停止本机自动补位，已提交的训练继续运行。", "确认退出"):
                        return 0
                elif action == "t":
                    self.tasks()
                elif action == "p":
                    self.toggle()
                elif action == "l":
                    self.logs()
                elif action == "r":
                    self.history()
                elif action == "o":
                    self.outputs()
                elif action == "d":
                    self.down.models()
            except Cancelled:
                self.notice = "已取消"
            except KeyboardInterrupt:
                self.monitor.stop()
                self.notice = "本次操作与自动补位已停止，云端任务不受影响"
            except self.errors as exc:
                self.viewer("操作未完成", [self.public_error(exc)])
