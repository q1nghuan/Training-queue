"""模型下载、位置管理与队列。仅在用户核对最终目录并按 Y 后启动传输。"""

import curses
import time
from pathlib import PurePosixPath

from training_api_client import TrainingError
from training_downloads import (
    SUCCESS, Download, Downloads, checkpoints, download_size, inference, model_files, output_files,
    with_folder,
)
from training_menu import Cancelled, clean, fit, moved, shorten, state_role, width, wrap
from training_outputs import Outputs, direct_cos, file_size
from training_transfer import STATE, Location, LoginRequired, link_path, locations, save_locations

DOWNLOAD_HISTORY = STATE / "download_history.sqlite3"


class DownloadScreens:
    def __init__(self, ui):
        self.ui = ui
        self.queue = Downloads(getattr(ui.app, "activity", None), history=DOWNLOAD_HISTORY)
        self.expanded = False

    @staticmethod
    def progress(job, columns):
        """底栏和展开列表共用一行。先为最右的速度预留固定宽度。"""
        pct = job.percent
        sizes = f"  {job.sizes:>21}" if columns >= 95 else ""
        tail = f"{sizes}  {job.rate:>12}"
        # 给状态、百分比和间隔留 14 列，尽量给任务名和目标保留 36 列。
        length = min(20, max(8, columns - width(tail) - 14 - 36)) if columns >= 54 else 0
        bar = ""
        if length:
            full, part = divmod(length * pct * 8 // 100, 8)
            blocks = "█" * full + (" ▏▎▍▌▋▊▉"[part] if part else "")
            bar = " " + blocks.ljust(length, "░")
        head = f"{fit(job.display_state, 6)}{bar} {pct:3}%  "
        room = columns - width(head) - width(tail)
        name, target = clean(job.name), clean(job.dest.name)
        dest = "  → " + shorten(target, room - 16) if room >= 30 else ""
        available = room - width(dest)
        base, sep, step = name.rpartition(" · ")
        if sep and available - width(sep + step) >= 3:
            name = shorten(base, available - width(sep + step)) + sep + step
        else:
            name = shorten(name, available)
        return [(state_role(job.display_state), head), ("label", fit(name + dest, room) + tail)]

    def can_exit(self):
        return not self.queue.active or self.ui.confirm(
            "仍有下载任务", "退出会暂停下载。下次可按 J 续传。", "停止下载并退出")

    def check(self, dest, files=()):
        ui = self.ui
        ui.busy("检查下载位置", f"正在连接 {dest.host} 并核对目录和磁盘空间…")
        try:
            return self.queue.channels.exchange(dest, files)
        except LoginRequired:
            if not ui.confirm("SSH 登录", f"{dest.host} 需要终端验证。同一服务器共用本次连接。",
                              "继续，使用 SSH 登录"):
                raise Cancelled
            # 终端直接交给 OpenSSH，不读取、保存或转交 SSH 密码。
            curses.def_prog_mode()
            curses.endwin()
            try:
                print("\n连接 " + dest.host + "，请按 SSH 提示登录。", flush=True)
                self.queue.channels.connect(dest.host, interactive=True)
            finally:
                curses.reset_prog_mode()
                ui.screen.clearok(True)
            return self.queue.channels.exchange(dest, files)

    def show_queue(self):
        ui = self.ui
        self.expanded = True
        pos = 0
        last_check = 0
        try:
            while True:
                now = time.monotonic()
                if now - last_check >= 30:
                    self.queue.recheck_completed()
                    last_check = now
                rows = self.queue.items[::-1]
                pos = min(pos, max(0, len(rows) - 1))
                footer = ui.frame("模型下载  /  下载队列与历史", "↑↓ 选择   Enter 详情   Esc 返回原页面",
                                  "P 暂停   R 续传   V 核验   X 移除记录", notes=1)
                page = ui.panel(2, ui.end - 4, "下载任务", range(len(rows)), pos,
                                lambda i: self.progress(rows[i], ui.w - 7), "尚未添加下载任务")
                if rows:
                    job = rows[pos]
                    ui.line(ui.end-2, f"{job.created}   {job.index+1}/{len(job.files)}   {job.sizes}", ui.accent)
                    ui.line(ui.end-1, job.dest.root + "/" + job.files[job.index]["path"])
                    note = "离开此页面后，下载会继续" if job.active else "按 X 移除本机记录"
                    ui.right(footer, job.detail or note, curses.A_DIM)
                key = (ui.key() or "").lower()
                if key in ("esc", "q", "j"):
                    return
                if not rows:
                    continue
                try:
                    if key == "enter":
                        ui.viewer("下载详情", job.details(), job.details)
                    elif key == "p" and job.active:
                        self.queue.pause(job)
                    elif key == "r" and (job.state in ("已暂停", "失败")
                                         or job.state == "已完成" and job.inspection == "missing"):
                        if not self.check(job.dest, job.files)[2]:
                            raise TrainingError("目标空间不足，下载后需保留 1 GiB")
                        self.queue.add(job)
                    elif key == "v" and job.state == "已完成":
                        self.check(job.dest)
                        self.queue.recheck_completed([job])
                    elif key == "x" and not job.active:
                        self.queue.remove(job)
                    else:
                        pos = moved(key, pos, len(rows), page)
                except Cancelled:
                    pass
                except ui.errors as exc:
                    ui.viewer("无法继续下载", [ui.public_error(exc)])
        finally:
            self.expanded = False

    def settings(self, *, pick=False):
        ui = self.ui
        rows, pos = locations(), 0
        local_cos = direct_cos()
        while True:
            action = "Enter 选用" if pick else "Enter 编辑"
            footer = ui.frame("模型下载  /  " + ("选择下载位置" if pick else "下载配置"),
                              f"↑↓ 选择   {action}   T 测试连接   Esc 返回",
                              "A 新增   E 编辑   F 设为默认   X 删除配置", notes=1)
            pos = min(pos, max(0, len(rows)-1))

            def label(i):
                row = rows[i]
                return ("★ " if i == 0 else "  ") + row.name + "   " + row.root

            page = ui.panel(2, ui.end-3, "下载位置", range(len(rows)), pos, label, "按 A 添加下载位置")
            if rows:
                row = rows[pos]
                hint = "SSH   " + row.host + ("   ·   默认" if not pos else "")
                if local_cos:
                    if link_path(row.host).is_socket():
                        hint += "   ·   临时通道已连接"
                    else:
                        hint = f"桥接命令   ./queue --bridge {row.host}"
                ui.line(ui.end-1, row.root)
                ui.right(footer, hint, ui.accent)
            key = (ui.key() or "").lower()
            if key in ("esc", "q"):
                return None
            try:
                if key == "enter" and pick and rows:
                    return row
                if key == "a" or (key in ("e", "enter") and rows):
                    adding = key == "a"
                    initial = ["", "", ""] if adding else [row.name, row.host, row.root]

                    def save(name, host, root):
                        new = rows.copy()
                        location = Location(name.strip(), host.strip(), root.strip().rstrip("/"))
                        index = len(rows) if adding else pos
                        new[index:index+1] = [location]
                        save_locations(new, rows)
                        return index

                    pos = ui.form("新增下载位置" if adding else "修改下载位置",
                                  ["名称", "SSH 别名", "根目录"], initial, accept="保存",
                                  hint="同一 SSH 别名可以配置多个目录", save=save)
                    rows = locations()
                elif rows and key == "f":
                    new = [row, *rows[:pos], *rows[pos+1:]]
                    save_locations(new, rows)
                    rows, pos = new, 0
                elif rows and key == "x":
                    if ui.confirm("移除下载配置", row.name + "   不删除服务器文件", "仅移除位置"):
                        new = rows[:pos] + rows[pos+1:]
                        save_locations(new, rows)
                        rows = new
                elif rows and key == "t":
                    free, _, _ = self.check(row)
                    ui.viewer("SSH 测试通过", [row.name, row.host, row.root,
                              "目录或上级目录可写，余量 " + file_size(free), "未创建文件，未下载数据。"])
                else:
                    pos = moved(key, pos, len(rows), page)
            except Cancelled:
                pass
            except ui.errors as exc:
                ui.viewer("操作未完成", [ui.public_error(exc)])
                rows = locations()

    def inventory(self, row):
        app = self.ui.app
        prefix = next((m["source_path"] for m in app.cfg["defaults"].get("mounts", [])
                       if m.get("usage") == "OUTPUT"), None)
        return checkpoints(row, app.online("checkpoints", self.ui.prompt, job_id=row["id"]), prefix)

    def models(self):
        ui, app = self.ui, self.ui.app
        pos, query, message = 0, "", ""
        pending, catalog, failed = [], [], []
        reload = app.api is not None
        while True:
            if reload:
                ui.busy("模型下载", "正在查询本人已成功的训练…")
                try:
                    _, past = app.online("history", ui.prompt)
                    pending = [row for row in past if row["state"] in SUCCESS]
                    catalog, failed, pos, message = [], [], 0, ""
                except Cancelled:
                    pass
                except ui.errors as exc:
                    message = ui.public_error(exc)
                reload = False
            visible = [(row, cps) for row, cps in catalog if query.casefold() in row["name"].casefold()]
            pos = min(pos, max(0, len(visible)-1))
            footer = ui.frame("模型下载  /  我的训练", "↑↓ 选择  Enter 查看步骤  / 搜索  R 刷新",
                              "S 下载配置   J 下载队列   Esc 返回", notes=2)
            heading = "已完成且有检查点" + ("   / " + query if query else "")
            if app.api is None:
                empty = "Enter 登录查看模型，可直接按 S 管理位置"
            elif pending:
                empty = ""
            else:
                empty = "无匹配任务" if query else "暂无带检查点的成功任务"

            def label(i):
                row, cps = visible[i]
                stamp = (row["ended"] or row["submitted"])[5:16]
                tag = cps[0].step if cps[0].complete else "无完成标记"
                return f"{stamp}   {row['name']}    {len(cps)} 份  ·  {tag}"

            page = ui.panel(2, ui.end-2, heading, range(len(visible)), pos, label, empty)
            if visible:
                row = visible[pos][0]
                ui.right(footer, row["name"] + "  ·", curses.A_DIM, identifier=row["id"])
            note = "仅显示本人有检查点的成功任务"
            if failed:
                note = f"{len(failed)} 项清单未读取   V 查看原因"
            if pending:
                note = f"正在读取检查点，还剩 {len(pending)} 项   ·   " + pending[0]["name"]
            ui.right(footer + 1, message or note, ui.accent)
            key = (ui.key() or "").lower()
            try:
                if key in ("esc", "q"):
                    if query and key == "esc":
                        query, pos = "", 0
                        continue
                    return
                if key == "s":
                    self.settings()
                elif key == "v" and failed:
                    ui.viewer("清单读取失败", failed)
                elif key == "r" or (key == "enter" and app.api is None):
                    reload = True
                elif key == "/":
                    query = ui.form("搜索模型", ["任务名称"], [query], accept="查找").strip()
                    pos = 0
                elif key == "enter" and visible:
                    if self.steps(*visible[pos]):
                        message = "已加入下载队列，按 J 查看"
                elif not key and pending:
                    # 每次只请求一项，释放平台锁后可继续浏览、配置或退出。
                    row = pending.pop(0)
                    try:
                        cps = self.inventory(row)
                        if cps:
                            catalog.append((row, cps))
                    except ui.errors as exc:
                        failed.append(row["name"] + "   " + ui.public_error(exc))
                        if getattr(exc, "status_code", None) in (401, 403):
                            pending.clear()
                else:
                    pos = moved(key, pos, len(visible), page)
            except Cancelled:
                pass
            except ui.errors as exc:
                ui.viewer("模型下载未完成", [ui.public_error(exc)])

    def history(self, row):
        ui = self.ui
        try:
            if row["state"] not in SUCCESS:
                raise TrainingError("请选择成功的任务。其他任务可以从 O 训练产出选择文件")
            ui.busy("模型下载", "正在读取检查点…")
            cps = self.inventory(row)
            if not cps:
                raise TrainingError("该任务尚无检查点")
            if self.steps(row, cps):
                ui.notice = "已加入下载队列"
        except Cancelled:
            pass
        except ui.errors as exc:
            ui.viewer("模型下载", [ui.public_error(exc)])

    def multi(self, title, rows, label, detail, *, custom=False):
        ui = self.ui
        marked, pos = set(), 0
        while True:
            footer = ui.frame(title, "↑↓ 选择   空格 多选   A 全选   V 详情",
                              "Enter 继续   J 下载队列   Esc 返回", notes=1)
            heading = f"已勾选 {len(marked)} 项" if marked else "默认使用高亮项"
            page = ui.panel(2, ui.end-2, heading, range(len(rows)), pos,
                            lambda i: ("[✓] " if i in marked else "[ ] ") + label(rows[i]), "")
            ui.right(footer, "完整选择才会保存 COMPLETE" if custom else
                     "优先显示带 COMPLETE 标记的最新步骤", curses.A_DIM)
            key = (ui.key() or "").lower()
            if key == "esc":
                raise Cancelled
            if key == "enter":
                return [rows[i] for i in sorted(marked or {pos})]
            if key == " ":
                marked.symmetric_difference_update([pos])
            elif key == "a":
                marked = set() if len(marked) == len(rows) else set(range(len(rows)))
            elif key == "v":
                ui.viewer("文件详情", detail(rows[pos]))
            else:
                pos = moved(key, pos, len(rows), page)

    def steps(self, row, cps):
        ui = self.ui
        selected = self.multi(
            "选择检查点  /  " + row["name"], cps,
            lambda c: f"第 {c.step} 步   {download_size(c.total)}   {len(c.files)} 个文件   "
                      + ("完整" if c.complete else "无 COMPLETE"),
            lambda c: [c.prefix, "", *[f"{file_size(n)}   {k}" for k, n in c.files.items()]])
        if len({cp.folder for cp in selected}) > 1 or len({cp.step for cp in selected}) != len(selected):
            raise TrainingError("不同实验目录或相同步数请分开下载")
        if not all(c.complete for c in selected) and not ui.confirm(
                "检查点缺少 COMPLETE", "文件可能还没写完，继续前请核对来源。", "继续选择文件"):
            raise Cancelled
        full = sum(cp.total for cp in selected)
        options = [("full", "完整文件   " + download_size(full)), ("custom", "自定义文件")]
        hint = "请核对权重和推理脚本所需文件"
        if all("model.safetensors" in c.files for c in selected):
            size = sum(n for c in selected for name, n in c.files.items() if inference(name))
            options.insert(0, ("inference", f"推理文件   {download_size(size)}   不含优化器"))
            hint = "推理文件包含 model.safetensors、assets 和已有的 metadata.pt"
        mode = ui.choose("选择下载内容", options, hint)
        if not mode:
            raise Cancelled
        custom = None
        if mode == "custom":
            candidates = [(cp, name) for cp in selected for name in cp.files if name != "COMPLETE"]
            if not candidates:
                raise TrainingError("检查点只有完成标记")
            chosen = self.multi("自定义文件", candidates,
                                lambda pair: f"{file_size(pair[0].files[pair[1]])}   {pair[0].step}/{pair[1]}",
                                lambda pair: [pair[0].prefix + pair[1]], custom=True)
            custom = {(cp.prefix, name) for cp, name in chosen}
        ui.busy("核对文件", "正在对照 COS 目录和平台清单…")
        cos = Outputs()
        try:
            files = model_files(cos, selected, mode, custom)
        finally:
            cos.close()
        name = row["name"] + " · " + ",".join(dict.fromkeys(f["path"].split("/")[0] for f in files))
        return self.plan(name, files, selected[0].folder)

    def outputs(self, browser, keys):
        ui = self.ui
        ui.busy("整理下载文件", "正在读取 COS 目录和文件信息…")
        files, omitted = output_files(browser, keys)
        name = next(iter(keys)).rstrip("/").split("/")[-1] if len(keys) == 1 else f"COS · {len(files)} 个文件"
        return self.plan(name, files, "", omitted)

    def plan(self, name, files, folder, omitted=0):
        ui = self.ui
        while True:
            dest = self.settings(pick=True)
            if dest is None:
                return False
            while True:
                final = with_folder(files, folder)
                try:
                    free, need, fits = self.check(dest, final)
                except TrainingError as exc:
                    if ui.choose("下载位置检查失败", [("back", "重选下载位置"), ("e", "E 修改子目录")],
                                 str(exc)) == "e":
                        folder = self.edit_folder(files, folder, dest.root)
                        continue
                    break
                job = Download(name, dest, final)
                root = str(PurePosixPath(dest.root, folder))
                top = 0
                while True:
                    ui.frame("确认下载  /  " + dest.name, "E 改子目录  V 文件清单  Esc 重选位置",
                             "↑↓ 滚动   Y 确认加入下载队列" if fits else "空间不足，需保留 1 GiB")
                    lines = [name, f"{dest.host}   {root}/", f"{len(final)} 个文件   共 {download_size(job.total)}",
                             f"需新增 {file_size(need)}   磁盘可用 {file_size(free)}",
                             "优先直连 COS   ·   同名文件不覆盖"]
                    if omitted:
                        lines.append(f"已略过 {omitted} 个未选全的 COMPLETE")
                    lines.extend(["", *[f"{file_size(f['size'])}   {f['path']}" for f in files[:5]]])
                    lines = list(wrap(lines, max(4, ui.w-5)))
                    size = max(1, ui.end-2)
                    top = min(top, max(0, len(lines) - size))
                    for i, line in enumerate(lines[top:top+size], 2):
                        ui.line(i, line, ui.accent if i == 3 else 0)
                    key = (ui.key() or "").lower()
                    if key == "y" and fits:
                        self.queue.add(job)
                        return True
                    if key == "esc":
                        break
                    if key == "v":
                        ui.viewer("下载文件清单", [dest.host, dest.root, "",
                                  *[f"{file_size(f['size'])}   {f['path']}" for f in final]])
                    if key == "e":
                        try:
                            folder = self.edit_folder(files, folder, dest.root)
                            break
                        except Cancelled:
                            continue
                    top = moved(key, top, len(lines)-size+1, size)
                if key == "esc":
                    break

    def edit_folder(self, files, folder, root):
        def save(value):
            value = value.strip().rstrip("/")
            with_folder(files, value)
            return value

        return self.ui.form("下载子目录", ["相对目录，留空直接使用根目录"], [folder],
                            accept="重新检查", hint=root, save=save)
