"""Windows 通知区域菜单。保留原生菜单的键盘、主题和 DPI 支持。"""

import ctypes
import os
import re
import sys


def _version():
    if getattr(sys, "frozen", False):
        from System.Diagnostics import FileVersionInfo
        return FileVersionInfo.GetVersionInfo(sys.executable).ProductVersion or ""
    path = os.path.join(os.path.dirname(__file__), "version_info.txt")
    try:
        with open(path, encoding="utf-8") as source:
            resource = source.read()
    except OSError:
        return ""
    match = re.search(r"StringStruct\('ProductVersion', '([^']+)'\)", resource)
    return match.group(1) if match else ""


def _system_dark():
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return value == 0
    except OSError:
        return False


def create_menu(form, open_window, open_panel, open_logs, quit_app):
    import System.Drawing as Drawing
    import System.Windows.Forms as Forms

    def px(value):
        return round(value * getattr(form, "DeviceDpi", 96) / 96)

    menu = Forms.ContextMenuStrip()
    menu.ShowImageMargin = True
    menu.ShowCheckMargin = False
    menu.Padding = Forms.Padding(px(5))
    menu.MinimumSize = Drawing.Size(px(221), 0)
    menu.ImageScalingSize = Drawing.Size(px(16), px(16))
    menu.DropShadowEnabled = True
    menu.AccessibleName = "AgentChat 托盘菜单"

    high_contrast = Forms.SystemInformation.HighContrast
    if high_contrast:
        fg = muted = accent = danger = Drawing.SystemColors.MenuText
    else:
        colors = (
            (0x202329, 0xEBEEF2, 0xA9B4C1, 0x07C160, 0xFF9694, 0x323841, 0x414954)
            if _system_dark() else
            (0xFCFCFD, 0x20262E, 0x536172, 0x07A852, 0xB42318, 0xEEF1F5, 0xDFE4EA)
        )
        bg, fg, muted, accent, danger, hover, line = (
            Drawing.Color.FromArgb((rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255)
            for rgb in colors
        )
        menu.BackColor = bg
        menu.ForeColor = fg
        renderer = Forms.ToolStripProfessionalRenderer()
        renderer.RoundedEdges = False

        def fill(graphics, rect, color):
            brush = Drawing.SolidBrush(color)
            try:
                graphics.FillRectangle(brush, rect)
            finally:
                brush.Dispose()

        def background(_sender, event):
            fill(event.Graphics, event.AffectedBounds, bg)

        def item_background(_sender, event):
            rect = Drawing.Rectangle(Drawing.Point.Empty, event.Item.Size)
            fill(event.Graphics, rect, bg)
            if event.Item.Selected:
                rect.Inflate(-px(2), -px(1))
                fill(event.Graphics, rect, hover)

        def separator(_sender, event):
            size = event.Item.Size
            fill(event.Graphics, Drawing.Rectangle(Drawing.Point.Empty, size), bg)
            fill(event.Graphics,
                 Drawing.Rectangle(px(10), size.Height // 2, max(0, size.Width - px(20)), 1),
                 line)

        def border(_sender, event):
            bounds = event.AffectedBounds
            pen = Drawing.Pen(line)
            try:
                event.Graphics.DrawRectangle(pen, bounds.X, bounds.Y,
                                             max(0, bounds.Width - 1), max(0, bounds.Height - 1))
            finally:
                pen.Dispose()

        renderer.RenderToolStripBackground += background
        renderer.RenderImageMargin += background
        renderer.RenderMenuItemBackground += item_background
        renderer.RenderSeparator += separator
        renderer.RenderToolStripBorder += border
        menu.Renderer = renderer

    regular = Drawing.Font("Microsoft YaHei UI", 9.0)
    bold = Drawing.Font("Microsoft YaHei UI", 9.0, Drawing.FontStyle.Bold)
    icons = Drawing.Font("Segoe MDL2 Assets", 10.0)
    menu.Font = regular
    resources = [regular, bold, icons]

    def glyph(character, color):
        edge = px(16)
        bitmap = Drawing.Bitmap(edge, edge)
        dpi = float(getattr(form, "DeviceDpi", 96))
        bitmap.SetResolution(dpi, dpi)
        graphics = Drawing.Graphics.FromImage(bitmap)
        brush = Drawing.SolidBrush(color)
        fmt = Drawing.StringFormat()
        try:
            fmt.Alignment = fmt.LineAlignment = Drawing.StringAlignment.Center
            graphics.TextRenderingHint = Drawing.Text.TextRenderingHint.AntiAliasGridFit
            graphics.DrawString(chr(character), icons, brush,
                                Drawing.RectangleF(0, 0, edge, edge), fmt)
        finally:
            fmt.Dispose()
            brush.Dispose()
            graphics.Dispose()
        resources.append(bitmap)
        return bitmap

    def add(label, icon, action, color=fg, primary=False):
        item = Forms.ToolStripMenuItem(label)
        item.Font = bold if primary else regular
        item.ForeColor = color
        item.Padding = Forms.Padding(0, px(5), px(13), px(5))
        item.Image = glyph(icon, color)
        item.Click += lambda _sender, _event: action()
        menu.Items.Add(item)

    title = "AgentChat"
    version = _version()
    if version:
        title += "   " + version
    header = Forms.ToolStripLabel(title)
    header.Font = bold
    header.ForeColor = muted
    header.Padding = Forms.Padding(px(9), px(5), px(16), px(5))
    menu.Items.Add(header)
    menu.Items.Add(Forms.ToolStripSeparator())

    add("打开主窗口", 0xE8A7, open_window, accent, primary=True)
    add("新建空间", 0xE710, lambda: open_panel("openNewRoom()"))
    add("查看当前空间任务", 0xE8FD, lambda: open_panel("toggleDrawer(true)"))
    add("查看跨空间任务总览", 0xE9D9, lambda: open_panel("openWorkboard()"))
    add("查看值守与预算", 0xE945, lambda: open_panel("openGuardModal()"))
    menu.Items.Add(Forms.ToolStripSeparator())
    add("应用设置", 0xE713, lambda: open_panel("openSettingsModal()"))
    add("检查更新", 0xE895, lambda: open_panel("openDesktopUpdates(true)"))
    add("打开值守日志目录", 0xE8B7, open_logs)
    menu.Items.Add(Forms.ToolStripSeparator())
    add("退出 AgentChat", 0xE7E8, quit_app, danger)

    def round_corners(sender, _event):
        try:
            preference = ctypes.c_int(2)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(sender.Handle.ToInt64()), 33,
                ctypes.byref(preference), ctypes.sizeof(preference))
        except (AttributeError, OSError):
            pass

    def dispose(_sender, _event):
        for resource in resources:
            resource.Dispose()

    menu.Opened += round_corners
    menu.Disposed += dispose
    return menu
