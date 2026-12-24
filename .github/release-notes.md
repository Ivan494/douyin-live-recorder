## 下载与启动

下载本页的 `DouyinLiveRecorder-v@VERSION@-win64.zip`，完整解压后双击根目录的 `DouyinLiveRecorder.exe`。便携包内置 Python 运行时、FFmpeg 和 FFprobe，无需另装 Python。登录与浏览器回退功能需要本机安装 Microsoft Edge；YouTube 直播需要自行配置可信的 yt-dlp。

## 本次更新

- 修复作品与日常抓取大面积失败的问题（[#29](https://github.com/Ivan494/douyin-live-recorder/issues/29)）：
  - 浏览器回退不再把所有登录 Cookie 强行标记为 `HttpOnly`，也不再向 Edge 覆盖写入过期的 `UIFID` / `UIFID_TEMP` / `bd_ticket_guard_*` / `s_v_web_id` 等前端风控 Cookie，避免抖音 `ArgusSecurityPlugin` 返回 HTTP 403；升级后会自动清理旧版残留的 `HttpOnly` 污染 Cookie，无需手动清空浏览器配置。
  - 改进 Edge 浏览器抓取的网络监听：忽略 CORS 预检、HTTP 403 与无 `aweme_list` 的空状态响应，正确等待完整作品列表返回，遇 Argus 403 时自动清理临时风控 Cookie 后重试，并顺带提取作者数字 `uid`。
  - 在各主页状态文件 `douyin_media_state.json` 中缓存已解析的 `resolved_user_id`，并在仅启用日常下载且移动端/网页 HTTP 均无法取得数字 `uid` 时通过 Edge 浏览器补查 `uid`，恢复 `/aweme/v1/story/profile/list/` 与 `/aweme/v1/story/feed/` 日常接口调用。
  - 当移动端 `/aweme/v1/aweme/post/` 返回 HTTP 200 空响应体时不再抛出原始 JSON 解析报错；日常扫描可直接复用浏览器已获取的作品列表完成兜底检查，避免误报“日常接口请求失败”。
  - 补充视频回退 `video_id` 解析与新的抖音视频 CDN 域名白名单（`v5-dy-ov-experiment.zjcdn.com`）。
- 增强直播录制封装容错：自动忽略末尾无视频帧的极小切片与零时长残片，并在单段 FLV 发生流时钟重置时自动按时钟段拆分、拼接并严格校验总时长，避免异常触发 FFmpeg 封装失败。

发布构建使用经 SHA-256 校验的 FFmpeg 8.1.2。包内附有 `release-manifest.json`，本页附有 `SHA256SUMS.txt`。

**本压缩包未做 Windows 代码签名。** Windows 智能应用控制仍可能阻止启动；[#11](https://github.com/Ivan494/douyin-live-recorder/issues/11) 尚未解决。离线自检通过不代表该功能放行。历史日常问题 [#19](https://github.com/Ivan494/douyin-live-recorder/issues/19) 仍等待报告人确认其具体主页。

请在直播结束、旧程序停止后升级。保留旧安装目录，把新版解压到新目录，再迁移自己的配置、登录文件、录制文件及各输出目录中的 `douyin_media_state.json` 下载记录。不要用新版空白 `profiles.json`、`settings.json` 覆盖个人配置。登录态使用本机 Windows DPAPI 加密，换电脑或 Windows 用户后请重新登录。
