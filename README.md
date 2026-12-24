# 长截图工具（ChangJie Screenshot）

一个仿 **Windows 11 系统截图工具**交互的 Windows 滚动长截图工具，纯 Python 单文件实现，支持自动 / 手动两种滚动拼接方式、可自定义全局快捷键、托盘常驻和截图后预览管理。

> 默认保存目录：`C:\Users\<你的用户名>\Pictures\Screenshots`

## 功能特性

- **Windows 11 截图工具风格**：开始截图后全屏微微变暗，只有框选区域恢复原来的亮度；顶部白色圆角悬浮工具条；拖动时实时显示选区尺寸；按 `Esc`、右键或点工具条上的 `×` 取消。
- **截图区域方框提示**：框选完成后，选区四周显示一圈蓝色边框（四角带小方块），只画在选区外侧，不会被截进长图，也不阻挡鼠标点击和滚轮。
- **自动滚动拼接**：自动向选区注入鼠标滚轮，逐屏截帧后用 OpenCV 匹配相邻帧的重叠区域并拼接；顶部显示「已截帧数 / 已截高度」进度条，可随时点「完成」或按 `Esc` 提前结束。
- **手动滚动拼接**：自己慢慢向下滚轮，按 `Esc` 或点「完成」后自动拼接保存，适合自动模式不适配的页面。
- **全局快捷键**：默认 `Ctrl + Alt + S`，在任何窗口都能直接开始长截图；主界面可自定义修改。内置安全检查，拒绝单 `Ctrl + 字母/数字`（如 `Ctrl+C`）和系统保留的 `Win + Shift + S`，避免全局占用导致复制粘贴失效。
- **托盘常驻**：点右上角关闭会最小化到系统托盘，右键托盘可开始截图 / 显示主界面 / 退出，左键单击托盘图标恢复主界面。
- **截图后预览窗**：保存完成后在任务栏上方弹出预览窗，可打开图片、打开所在文件夹、复制图片、**删除图片**（带确认，删除后关闭预览窗）。
- **细节选项**：滚动步幅（小 / 中 / 大）、右侧裁边像素（裁掉滚动条，默认 18px）、保存目录可更改；支持深色页面适配与 Per-Monitor DPI 感知。
- **配置持久化**：快捷键、截图方式、保存位置、步幅、裁边自动保存到程序同目录的 `config.json`。

## 下载即用（推荐）

1. 前往 [Releases](https://github.com/qingjiulangren/changjie-screenshot/releases/latest) 下载 `changjie-screenshot-v1.0.0-win64.zip`。
2. 解压到任意文件夹，双击 `长截图工具.exe` 即可运行，无需安装 Python。
3. 程序会在 exe 同目录生成 `config.json` 保存你的设置。

> 由于个人开源项目未购买代码签名证书，Windows SmartScreen 可能提示“已保护你的电脑”，点「更多信息」→「仍要运行」即可。

## 从源码运行

要求 Windows 10 / 11、Python 3.10+（64 位）。

```powershell
git clone https://github.com/qingjiulangren/changjie-screenshot.git
cd changjie-screenshot
pip install -r requirements.txt
python 长截图.py
```

不想看到黑色控制台窗口时，可用 `pythonw 长截图.py` 启动。

## 使用方法

1. 打开要截的长页面（浏览器网页、Word / WPS、PDF、聊天记录、Excel 等），尽量避开窗口标题栏和右侧滚动条。
2. 按 `Ctrl + Alt + S`（或点击主界面蓝色按钮），屏微微变暗后在屏幕上拖拽框选要截的区域。
3. 自动模式下松开鼠标即开始滚轮并逐屏拼接；手动模式下把鼠标放到选区里自己向下滚轮，滚完按 `Esc` 结束。
4. 自动保存后右下角弹出预览窗，可打开 / 复制 / 删除图片。

详细操作与常见问题见仓库内的 [使用说明.txt](使用说明.txt)。

## 快捷键与配置

主界面点「修改快捷键」，在弹窗里按下新的组合键（需包含 `Ctrl` / `Alt` / `Shift` / `Win` 之一）后保存。

`config.json` 字段说明（位于程序同目录，首次修改设置后自动生成）：

```json
{
  "save_dir": "C:/Users/你的用户名/Pictures/Screenshots",
  "notches": 1,
  "trim_right": 18,
  "hotkey": "Ctrl+Alt+S",
  "capture_mode": "auto"
}
```

| 字段 | 说明 |
| --- | --- |
| `save_dir` | 长截图保存目录，默认 `%USERPROFILE%\Pictures\Screenshots` |
| `notches` | 自动模式每次滚轮格数：`1` / `2` / `3` |
| `trim_right` | 拼接前从每帧右侧裁掉的像素数，用于去滚动条；无滚动条时设为 `0` |
| `hotkey` | 全局快捷键，如 `Ctrl+Alt+S`、`Alt+C` |
| `capture_mode` | 截图方式：`auto`（自动滚动）或 `manual`（手动滚动） |

## 命令行模式

```powershell
python 长截图.py --region=x,y,w,h --output=输出.png [--notches=1] [--trim-right=0] [--mode=auto|manual]
```

## 自行打包 exe

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --windowed --onefile --name 长截图工具 --icon app.ico --add-data "app.ico;." 长截图.py
```

生成的 exe 位于 `dist/长截图工具.exe`，`config.json` 会保存在 exe 所在目录。

## 已知限制

- 仅支持 Windows 10 / 11。
- 自动模式依赖鼠标滚轮注入：对管理员权限窗口、UAC 安全桌面、游戏或极少数自绘界面可能无效，此时请改用手动滚动模式或右键以管理员身份运行。
- 网页 / 聊天窗口里的视频、轮播图等动画会干扰重叠区域匹配，建议先暂停动画或用手动模式。
- 一次翻一整屏的阅读器（如部分 PDF 阅读器的翻页模式）请用手动滚动。
- 相邻两帧没有足够重叠时无法自动拼接，可把滚动步幅调小或改用手动模式慢慢滚。
- 单张长图最大高度 36000 像素（可在源码中调整 `MAX_HEIGHT`）。

## 开源协议

[MIT License](LICENSE) © 2026 qingjiulangren