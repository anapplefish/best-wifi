# Best Wi-Fi for Windows

在附近所有“已保存且可连接”的 Wi-Fi 中，逐个连接并实测网络质量，最后推荐或连接综合表现最好的网络。

## 使用方法

需要 Windows 10/11 和 Python 3.10+，不需要管理员权限，也不需要安装第三方包。

Windows 11 新版本会把附近 Wi-Fi 列表视为位置数据。如果看到“拒绝访问”，请进入“设置 → 隐私和安全性 → 位置”，开启“定位服务”和“允许桌面应用访问你的位置”。也可以按 `Win+R` 打开 `ms-settings:privacy-location`。

```powershell
# 只扫描，不切换网络
.\best-wifi.cmd scan

# 逐个实测，完成后恢复原连接
.\best-wifi.cmd test

# 逐个实测，最后连接并停留在最好的 Wi-Fi
.\best-wifi.cmd auto
```

实测会暂时中断当前网络。程序只会测试已有 Windows Wi-Fi 配置文件（通常代表你以前成功连接过）的网络；未保存密码的网络会列在扫描结果里，但不会自动尝试连接。

切换 Wi-Fi 后，程序默认最多等待 30 秒，让 DHCP、默认路由和 DNS 完成配置。某些路由器连接较慢时可以延长：

```powershell
.\best-wifi.cmd test --internet-wait 60
```

## “最好”的定义

综合分为 0–100，默认权重：

- 信号强度：15%
- 对同一测试地址重复请求的成功率：20%
- HTTP 往返延迟：35%
- 下载速度：30%

若测速服务不可用，会自动用其余指标重新归一化。默认通过 Microsoft、百度和腾讯的小请求等待网络就绪，然后选择其中第一个可用地址重复请求 5 次，以测量延迟、抖动和成功率；最后通过 Cloudflare 下载 2 MB 样本测速度。你也可以替换测试地址：

```powershell
.\best-wifi.cmd auto `
  --probe-url https://your-server.example/health `
  --download-url https://your-server.example/download `
  --download-bytes 5000000
```

下载地址需要接受 `bytes` 查询参数。若只想快速测试信号最强的三个已保存网络：

```powershell
.\best-wifi.cmd auto --top 3
```

使用 `--json` 可在表格后额外输出结构化结果。

## 注意事项

- 企业 Wi-Fi、门户认证网络或需要网页登录的热点，可能会连接成功但被判为无互联网。
- 测试期间 VPN、系统代理、后台下载和无线环境变化都会影响结果。
- 如果同时启用了多个无线网卡，Windows 路由优先级可能让测速流量走另一张网卡；建议测速时只启用一张无线网卡。
- 真实网络质量无法只靠扫描判断，因此 `scan` 只展示无线信号，`test`/`auto` 才测实际联网表现。
- 正常按一次 `Ctrl+C` 时程序会尝试恢复原连接；如果进程被强制结束，则可能来不及恢复。

## 更新记录

- 修复切换第一个网络后，后续 `WlanConnect` 可能返回错误 1168（找不到元素）的问题。原因是 Windows WLAN API 返回的网卡结构依赖临时内存，现在会在释放 API 缓冲区前完整复制。
- 修复探测地址返回 HTTP 错误状态时可能触发 `UnboundLocalError` 并中断整轮测试的问题；单个探测发生意外异常时现在也会继续测试其他网络。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
