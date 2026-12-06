# 浏览器 profile 磁盘占用优化计划书

> 适用：`app/services/RPA_browser/**`（会话生命周期 / 后台任务）、`app/config.py`、
> `scripts/clean_browser_profile_cache.py`（手动清理工具）。
> 对象：`CONF.Path.user_data_dir`（默认 `RPA-Browser/user_data_dir/{mid}/{browser_id}`）。

## 1. 现象（实测）

```bash
du -sh RPA-Browser/user_data_dir            # 2.1G
du -sh RPA-Browser/user_data_dir/*/*/Default/* | sort -h | tail
```

单台开发机 6 个 profile，占用分布（`149416208/104660032`，1.7G）：

| 目录 | 大小 | 性质 |
| --- | --- | --- |
| `Default/Cache` | 1.4G（**147,583 个文件**，中位 5.6KB） | HTTP 磁盘缓存 |
| `Default/Code Cache` | 293M | JS / WASM 字节码缓存 |
| `Default/History` | 11M | 浏览历史 |
| `GrShaderCache` + `GPUPersistentCache` + `BrowserMetrics-spare.pma` | 13M | GPU 着色器 / 指标 |
| 其余（Cookies / Local Storage / IndexedDB / Preferences…） | < 10M | **登录态与站点数据** |

结论：**可丢弃缓存占 97%**（1.7G / 1.7G），真正的登录态只有几 MB。

## 2. 归因

1. botright 已带 `--aggressive-cache-discard`，但该开关只影响内存压力下的淘汰策略，
   **不设磁盘上限**：Chromium 的磁盘缓存上限按磁盘容量推导，长跑会话可涨到 GB 级；
2. 会话被 SIGKILL 回收（`kill_session_processes`）时缓存索引来不及收敛，
   过期条目不会被裁剪；
3. 会话关闭 / 浏览器删除只删整个 profile 或什么都不删，**没有「只清缓存、保留登录态」的路径**
   （`browser_data_service.py` 明确不碰磁盘数据，是另一条业务路径）。

## 3. 方案

三层，从「少写」到「清掉」：

### 3.1 启动参数限流（挡住单会话膨胀）

在 `BaseUndetectedPlaywright.launch_browser_span` 追加：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--disk-cache-size=<bytes>` | 128 MB | HTTP 磁盘缓存上限，0 = 不下发 |
| `--media-cache-size=<bytes>` | 32 MB | 媒体缓存上限，0 = 不下发 |

> 上限只需要覆盖**单次会话**的峰值（关闭即清缓存），不必按「长期驻留」预留；
> 多回源几次可以接受，因此按「能少占就少占」取值：128 MB ≈ 8~10 个页面加载的静态资源，
> 媒体缓存（音视频分段）RPA 基本不依赖。最坏情况单 profile 峰值 ≈ 160 MB
> （原无上限实测 1.4 GB）。

配置项：`browser_disk_cache_size_mb` / `browser_media_cache_size_mb`。

### 3.2 会话关闭即清「一级缓存」（保留 Code Cache）

`BaseUndetectedPlaywright.launch_browser_span` 的 `finally`（浏览器已 close）后异步清理该 profile：

- 删除：`Cache/`、`Media Cache/`（HTTP / 媒体缓存）
- **保留**：`Code Cache/`（JS 字节码，直接影响工作流起页速度）、Cookies、Local Storage、
  IndexedDB、Service Worker、History

配置项：`browser_profile_cache_purge_on_close`（默认 True）。

关闭是异步的：renderer / gpu 子进程晚几百毫秒退出，且命令行同样带 `--user-data-dir`。
清理任务先轮询等该 profile 从 `/proc` 消失（最多 3s）再动手，避免「刚关完就被判使用中」
导致清理永远不生效。

### 3.3 闲置 profile 周期清扫（清「二级缓存」）

后台任务每 `browser_profile_cache_sweep_interval`（默认 3600s）扫描一遍 `user_data_dir`，
对「超过 `browser_profile_cache_idle_seconds`（默认 1800s）未被写入」
且「当前无进程 / 无活跃会话占用」的 profile 清理**全部可丢弃缓存**（一级 + `Code Cache` +
`GPUCache` / `DawnGraphiteCache` / `DawnWebGPUCache` / `GrShaderCache` / `ShaderCache` /
`GPUPersistentCache` / `GraphiteDawnCache` / `BrowserMetrics*.pma`）。

> 为什么分两级：Code Cache 是「冷启动加速」，热 profile 清了会让每次起页重新编译 JS；
> 闲置到 30 分钟的 profile 再清，收益远大于代价。

### 3.4 不清理的部分（明确边界）

`Cookies`、`Login Data`、`Local Storage`、`Session Storage`、`IndexedDB`、`Service Worker`、
`Web Data`、`Preferences`、`History`、`Extensions`、`Network/` 一律不动 —— 清掉会掉登录态或
改变站点行为，属于 `browser_data_service` 的业务语义，不在本方案范围内。

### 3.5 手动工具

`scripts/clean_browser_profile_cache.py`：

```bash
# 只看能回收多少
.venv/bin/python scripts/clean_browser_profile_cache.py --dry-run
# 清理全部（含 Code Cache），--keep-code-cache 走一级清理
.venv/bin/python scripts/clean_browser_profile_cache.py --all
# 只清某个 profile
.venv/bin/python scripts/clean_browser_profile_cache.py --profile user_data_dir/1/2
```

## 4. 实现文件

| 文件 | 改动 |
| --- | --- |
| `app/services/RPA_browser/session/profile_storage_service.py` | 新增：目标目录清单、占用统计、进程占用判定、单 profile 清理、闲置扫描 |
| `app/services/RPA_browser/base/base_engines.py` | 追加缓存上限启动参数；`finally` 中触发关闭清理 |
| `app/services/RPA_browser/background_tasks.py` | 新增 `purge_idle_profile_cache` 任务 |
| `app/setup.py` | 注册清扫任务（间隔 <= 0 时关闭） |
| `app/services/RPA_browser/session/live_service.py` | 新增 `active_user_data_dirs()` 供清扫跳过活跃会话 |
| `app/config.py` | 5 个配置项（见 §3） |
| `scripts/clean_browser_profile_cache.py` | 手动清理 / 预演工具 |
| `test/test_profile_storage_service.py` | 覆盖：保留登录态、只删缓存、活跃 profile 跳过、dry-run |

## 5. 验收标准

1. 静态：`python -m compileall` + `pytest test/test_profile_storage_service.py
   test/test_launch_browser_cache_policy.py` 通过；
2. 现网回收：对 `user_data_dir` 执行 `--all`，`du -sh user_data_dir` 从 2.1G 降到 < 100M，
   且清理后 `Default/Cookies`、`Default/Local Storage`、`Default/IndexedDB` 仍然存在；
3. 运行态：启动一次浏览器会话 → 关闭 → 该 profile 的 `Default/Cache` 不存在或为 0，
   `Default/Code Cache` 保留（`test_launch_browser_cache_policy.py` 用替身覆盖启动参数下发
   与关闭触发清理，不依赖真实 AppImage）；
4. 清扫任务：伪造一个 30 分钟未写入的 profile 目录，跑一次任务后其 `Code Cache` 被清掉；
   有进程占用（`--user-data-dir` 命中）的 profile 必须跳过。

### 实测结果（2026-12-06，开发机）

| 阶段 | `du -sh user_data_dir` |
| --- | --- |
| 清理前 | 2.1 G |
| `--dry-run` 预估可回收 | 1.7 G（一级 + 二级） |
| `--all` 实清后 | **38 M** |

清理后逐 profile 校验：`Default/Cookies`、`Default/Local Storage`、`Default/IndexedDB`、
`Default/History` 全部存在，`Default/Cache` 全部不存在。

## 6. 风险与回滚

- 风险：清理瞬间与新会话启动竞争（同一 profile 立刻重启）→ 清理前检查
  `/proc/*/cmdline` 的 `--user-data-dir` 与活跃会话表，命中即跳过；缓存本身可重建，最坏只是
  首屏慢一点。
- 回滚：`browser_profile_cache_purge_on_close=false` + `browser_profile_cache_sweep_interval=0`
  即退回原行为；`browser_disk_cache_size_mb=0` 取消上限。
