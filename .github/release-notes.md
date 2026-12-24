## 下载与启动

下载本页的 `DouyinLiveRecorder-v@VERSION@-win64.zip`，完整解压后双击根目录的 `DouyinLiveRecorder.exe`。便携包内置 Python 运行时、FFmpeg 和 FFprobe，无需另装 Python。登录与浏览器回退功能需要本机安装 Microsoft Edge；YouTube 直播需要自行配置可信的 yt-dlp。

## 本次更新

- 修复仅开启日常下载（未开启作品下载）在主页无活跃日常时的误报与多余浏览器启动（[#29](https://github.com/Ivan494/douyin-live-recorder/issues/29)）：
  - 当移动端 `/aweme/v1/aweme/post/` 返回 HTTP 200 空响应体且未预先抓取作品列表时，日常扫描直接回退到 Edge 浏览器抓取近期作品完成保留日常检查，不再误报“日常接口请求失败”，可正确识别无活跃日常或下载保留日常。
  - 当移动端作者日常接口（`/aweme/v1/story/profile/list/` 与 `/aweme/v1/story/feed/`）已完整确认无日常或缺少数字 `uid` 时，跳过冗余的网页日常环检测与浏览器点击流程，避免多余的 Edge 启动。
  - 仅开启日常下载遇到数字 `uid` 无法通过 HTTP 解析时，改为单次 Edge 浏览器抓取同时取得数字 `uid` 与近期作品列表，并将解析结果持久化至 `douyin_media_state.json` 的 `resolved_user_id`，避免重复请求用户信息接口或二次启动浏览器。
- 包含 `v1.2.18` 的全部修复：Edge 浏览器 `HttpOnly`/前端风控 Cookie 污染自愈、Argus 403 重试、新增视频 CDN 白名单（`v5-dy-ov-experiment.zjcdn.com`）以及 FLV 录制残片忽略与流时钟重置拆分封装。

发布构建使用经 SHA-256 校验的 FFmpeg 8.1.2。包内附有 `release-manifest.json`，本页附有 `SHA256SUMS.txt`。

**本压缩包未做 Windows 代码签名。** Windows 智能应用控制仍可能阻止启动；[#11](https://github.com/Ivan494/douyin-live-recorder/issues/11) 尚未解决。离线自检通过不代表该功能放行。历史日常问题 [#19](https://github.com/Ivan494/douyin-live-recorder/issues/19) 仍等待报告人确认其具体主页。

请在直播结束、旧程序停止后升级。保留旧安装目录，把新版解压到新目录，再迁移自己的配置、登录文件、录制文件及各输出目录中的 `douyin_media_state.json` 下载记录。不要用新版空白 `profiles.json`、`settings.json` 覆盖个人配置。登录态使用本机 Windows DPAPI 加密，换电脑或 Windows 用户后请重新登录。
