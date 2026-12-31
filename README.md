# MiPlugMonitor · 米家智能插座功率监测台

<p align="center">
  <img src="docs/screenshot.png" alt="MiPlugMonitor 界面截图" width="900">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D6.svg" alt="Platform">
</p>

一个本地运行的米家智能插座实时功率监测工具。不依赖米家 App 的历史曲线，直接通过局域网 MIoT 协议秒级采样，自带 Web 界面（原生 JS + Canvas，无外部前端依赖），支持记录、叠加对比和按时间段截取曲线。

- 单个 Python 文件即可运行，也能用 PyInstaller 打成单文件 exe
- 用米家 App 扫码添加设备，自动获取插座 IP 和 32 位 Token，不用手动抓 Token
- 仅监听 `127.0.0.1`，数据全部保存在本机

## 功能

- **扫码添加设备**：点「＋ 扫码添加设备」，用米家 App 扫一扫授权，自动读取账号下插座的名称、IP、Token 并写入 `devices.json`，按 IP 去重（已有设备只更新 Token/名称）
- **实时监测**：一个按钮开始 / 停止，停止时自动保存为一条记录；显示瞬时功率、电压 / 电流、累计电量（积分）、峰值 / 均值、采样点数；鼠标在曲线上移动可读出该点的时间、功率、电压、电流
- **浅色 / 深色双主题**：顶栏右侧一键切换，首次打开跟随系统设置，选择会记在浏览器本地（`localStorage`）
- **曲线区三个标签**：实时监测 / 叠加对比 / 截取曲线；曲线区占满左列，画布随窗口可用空间自适应（最小 480×220，窗口变化自动重绘），没有数据时也保持铺满
- **时间范围截取**：实时 / 叠加对比页可选最近 1、5、15、60 分钟滑动窗口，或自定义起止时间；「取消截取」恢复全部
- **截取曲线**：在曲线上拖动选择时间段，拖左右橙色手柄微调、拖中间平移；实时统计选区时长、点数、峰值、均值、电量，一键「添加为对比片段」
- **时间轴缩放 / 平移**：三个曲线标签都支持——在曲线上滚动**滚轮**以鼠标位置为中心缩放时间段，**按住右键拖动**（或按住右键滚动滚轮）查看前后时段，**双击**还原（右上角显示当前缩放倍数）
- **叠加对比**：最多同时对比 8 条记录 / 片段；时间轴可切换相对起点或绝对时间；点图例显隐曲线，悬停读取同时刻功率；对比指标表；可导出宽表 CSV 方便在 Excel 里继续分析
- **历史记录与详情抽屉**：右侧紧凑列表（时间、峰值 / 均值、电量 kWh，悬停行出现导出 CSV / 删除图标，超出高度后内部滚动）；点击整行从右侧滑出**详情抽屉**显示逐点数据与导出 CSV，点遮罩、关闭按钮或按 Esc 收起；支持全选批量对比、批量删除（移入 `power_logs/trash/` 回收站，可手动找回）、导出单条或汇总 CSV
- **标签与右侧面板联动**：标签不仅切换左侧曲线，也决定右侧内容——「实时监测」「截取曲线」时右侧是满高的历史记录列表；切到「叠加对比」时右侧出现叠加对比面板（时间轴、指标表、导出 / 清空），历史记录收缩到上半部分
- **单屏 App 风格**：页面固定为窗口大小、不产生整页滚动；左侧为满高曲线区，右侧为历史记录（+ 叠加对比面板），表格在卡片内部滚动

## 快速开始

### 方式零：直接下载 exe（Windows，无需 Python）

到 [Releases](https://github.com/One3dp/MiPlugMonitor/releases/latest) 下载 `MiPlugMonitor_windows_x64.zip`，解压后双击 `MiPlugMonitor.exe`，浏览器会自动打开 `http://127.0.0.1:8765/`。数据（`devices.json`、`power_logs/`）保存在 exe 同目录。

### 方式一：源码运行

需要 Python 3.10+（已在 3.13 上验证）。

```bash
pip install -r requirements.txt
python plug_monitor.py
```

程序会启动本地服务并自动打开浏览器访问 `http://127.0.0.1:8765/`。

### 方式二：打包成 exe（Windows）

```bat
build_exe.bat
```

或手动执行：

```bash
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --onefile --name MiPlugMonitor ^
  --hidden-import=miio --hidden-import=requests --hidden-import=Crypto.Cipher.ARC4 ^
  plug_monitor.py
```

生成的 `dist/MiPlugMonitor.exe` 可单独拷走使用，数据（`devices.json`、`power_logs/`）保存在 exe 同目录。

### 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--port 8799` | 更改监听端口（默认 8765） |
| `--no-browser` | 启动时不自动打开浏览器 |
| `--import-csv 文件路径` | 导入旧版采集 CSV 为一条历史记录（列：`timestamp, power_w, raw, cumulative_kwh`） |

示例：

```bash
# 源码
python plug_monitor.py --port 8799 --no-browser --import-csv power_logs/plug_power_20261231_083001.csv

# exe（参数完全一致）
MiPlugMonitor.exe --port 8799 --no-browser --import-csv old.csv
```

`--help` 可查看全部参数与说明。

## 使用说明

### 1. 添加插座

1. 页面右上角点「＋ 扫码添加设备」，弹出二维码
2. 打开手机米家 App →「我的」→ 右上角「扫一扫」→ 确认登录
3. 监测台自动读取账号下的插座并添加，完成后在设备下拉框中选中即可

> 扫码只用于从云端读取一次设备信息，之后监测全部走局域网直连。二维码约 3 分钟有效，过期可点「重新生成二维码」。
>
> 电脑与插座必须在同一局域网，路由器不要开启 AP 隔离。

### 2. 开始监测

选择设备、设置采样间隔（默认 2 秒），点「开始监测」。运行中按钮会变成红色「停止并保存」，点它结束本次采集并自动生成一条历史记录。

### 3. 曲线标签页

- **实时监测**：显示当前（或选定时间范围内）的实时曲线；右侧为历史记录列表
- **叠加对比**：在历史记录中勾选 2 条及以上，点「对比」（或「截取曲线」里点「添加为对比片段」）；右侧同时出现叠加对比面板（时间轴、指标表、导出 / 清空），图例显示在曲线上方
- **截取曲线**：选择数据源（实时数据或某条历史记录），在画布上拖动选择时间段，再点「添加为对比片段」

> 任意曲线标签下：滚轮缩放时间段、右键拖动 / 右键滚轮平移、双击还原；实时监测在放大状态下若停在最右端，会跟随新数据自动前移。

<p align="center">
  <img src="docs/screenshot-zoom.png" alt="滚轮缩放后的实时曲线（右上角显示缩放倍数，悬停仍有读数）" width="760">
</p>

<p align="center">
  <img src="docs/screenshot-compare.png" alt="叠加对比：标签联动右侧对比面板" width="760">
</p>

### 4. 历史记录

- 右侧列表显示时间、峰值 / 均值（W）、电量（kWh），设备名与时长 / 点数在行悬停提示与详情抽屉中；窄窗口下只显示时间
- 勾选记录后可点「对比」或「删除」
- 点整行从右侧弹出详情抽屉查看逐点数据（电压、电流、累计电量），点「导出 CSV」下载单条记录，点遮罩 / 右上角关闭 / Esc 收起
- 「汇总 CSV」导出所有记录的汇总表
- 删除的记录移入 `power_logs/trash/`，需要时可将文件改回 `rec_*.json / .csv` 并移回 `power_logs/records/`

<p align="center">
  <img src="docs/screenshot-drawer.png" alt="记录详情抽屉" width="760">
</p>

## 数据与隐私

所有数据都保存在程序（或 exe）同目录：

| 路径 | 内容 |
| --- | --- |
| `devices.json` | 设备列表，含 32 位 Token。**Token 等同于插座控制权，请勿外传或提交到公开仓库** |
| `power_logs/records/` | 历史记录 JSON + CSV |
| `power_logs/trash/` | 删除记录的回收站 |

- 服务只监听 `127.0.0.1`，不对局域网或公网开放
- 页面不加载任何外部 CDN、字体或统计脚本
- 只有「扫码添加设备」时会访问 `account.xiaomi.com` 与小米云接口；日常采样、记录、导出全部在本地完成
- 仓库的 `.gitignore` 已排除 `devices.json`、`plug_config.json`、`power_logs/` 等个人数据

## 适配说明

默认参数针对 `chuangmi.plug.212a01`（米家智能插座 2 蓝牙网关版）：

| 属性 | siid | piid | 换算 |
| --- | --- | --- | --- |
| 电功率 | 5 | 6 | × 0.01 W |
| 电压 | 5 | 3 | × 1 V |
| 电流 | 5 | 2 | × 0.01 A |
| 耗电量原始值 | 5 | 1 | 仅记录 |

扫码添加时会把同一账号下模型名包含 `plug` 且带 `localip`、`token` 的插座加入设备列表。如果其他插座模型的 siid/piid 不同，修改 `plug_monitor.py` 顶部的 `SIID_POWER`、`PIID`、`SCALE` 即可。

## 项目结构

```text
plug_monitor.py     单文件主程序：HTTP 服务 + 内嵌前端页面（原生 JS + Canvas）
requirements.txt    运行依赖
build_exe.bat       Windows 一键打包脚本
docs/screenshot.png          界面截图（实时监测）
docs/screenshot-compare.png  叠加对比与右侧面板联动截图
docs/screenshot-drawer.png   记录详情抽屉截图
docs/screenshot-zoom.png     滚轮缩放时间轴截图
```

## 常见问题

- **端口被占用**：`python plug_monitor.py --port 8799`
- **页面显示旧版本**：浏览器 `Ctrl+F5` 强制刷新
- **杀毒软件提示风险**：PyInstaller 单文件程序可能被误报，选择允许即可
- **扫码提示生成二维码失败**：确认电脑可访问 `account.xiaomi.com` 后重试
- **扫码成功但没添加设备**：确认插座已联网并出现在米家 App 中
- **读数为 0 或报错**：检查电脑与插座是否同一局域网、是否被路由器隔离；可重新扫码更新 Token

## 贡献

欢迎提 Issue 和 Pull Request。改动前建议先开 Issue 描述使用场景，便于对齐设计。

## License

[MIT](LICENSE) © 2026 一言智造 · [GitHub @One3dp](https://github.com/One3dp)
