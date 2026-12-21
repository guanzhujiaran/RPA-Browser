import os

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 「推送 / 服务标识」配置片段与推送渠道配置模型统一来自 bili-common（单一来源）
from bili_common.core.push_settings import PushNotifySettingsMixin

# 兼容 re-export：存量 `app.config.PushChannelConfig` 的引用无需改动
from bili_common.models.push import PushChannelConfig

from app.models.consts.enums import ConfigRunningModeEnum

current_dir = os.path.dirname(__file__)
# 项目根目录（RPA-Browser/），所有基于项目根的运行时路径都应从这里派生，
# 不要再使用 Path(__file__).parent.parent... 层层回溯
PROJECT_ROOT = os.path.abspath(os.path.join(current_dir, ".."))


class Settings(PushNotifySettingsMixin, BaseSettings):
    mysql_browser_info_url: str
    RUNNING_MODE: ConfigRunningModeEnum
    # 业务日志（loguru）输出级别：DEBUG / INFO / WARNING / ERROR / CRITICAL，
    # 可用环境变量 LOG_LEVEL 覆盖；未设置时按运行模式推导：
    # dev → INFO（默认不打 DEBUG），prod → WARNING（压日志量）。
    log_level: str | None = None
    controller_base_path: str | None = "/api"
    chromium_executable_dir: str | None = os.path.join(current_dir, "chrome")
    # 有头(headful)模式是反自动化检测的关键，但服务器没有物理显示器，
    # 因此用 Xvfb 提供虚拟屏幕：浏览器仍是完整有头模式，只是不真的显示出来
    xvfb_enabled: bool = True
    xvfb_display: str = ":99"
    xvfb_screen: str = "1920x1080x24"
    # Xvfb 启动失败（display 被占用 / 拉起异常）时依次尝试的 display 号上限：
    # :99 失败会退化为 :100、:101 …，总共最多尝试这么多个
    xvfb_max_attempts: int = 3
    # ── 渲染 / GPU 合成（Chrome CPU 治理，2026-12）──
    # 容器里的 Xvfb 只能提供 Mesa llvmpipe（纯软件 OpenGL）。Chrome 默认把合成器
    # 也压在 GPU（llvmpipe）上：同一动画页实测单会话 203%~283% CPU，4 核宿主被一个
    # 浏览器打满。只关「GPU 合成」后实测降到 52%~63%（约 4.5 倍），而 **WebGL 仍走
    # llvmpipe**，扩展列表 / vendor / renderer 与改造前完全一致，检测面差异最小。
    # 相比 --disable-gpu（WebGL 回落 SwiftShader、扩展列表会变），这是更保守的开关。
    # 有真实 GPU 的调试机可设 BROWSER_DISABLE_GPU_COMPOSITING=false 回滚。
    browser_disable_gpu_compositing: bool = True
    jwt_algorithm: str = "HS256"  # JWT算法
    jwt_expire_minutes: int = 7 * 24 * 60  # JWT过期时间（分钟），默认30分钟
    proxy_server_url: str = "http://127.0.0.1:10809"  # 可以访问外网的代理地址
    github_proxy_urls: list[str | None] = Field(
        default_factory=lambda: [
            None,
            "https://gh-proxy.com/",
            "https://gh-proxy.org/",
            "https://ghproxy.net/",
            "https://gh.b52m.cn/",
            "https://github.xxlab.tech/",
            "https://ghproxy.053000.xyz/",
            "https://proxy.yaoyaoling.net/",
            "https://gh.aaa.team/",
            "https://g.blfrp.cn/",
            "https://github.chenc.dev/",
            "https://github.dpik.top/",
            "https://gh-proxy.com/",
            "https://github.cnxiaobai.com/",
            "https://gh.padao.fun/",
            "https://ghproxy.sakuramoe.dev/",
            "https://30006000.xyz/",
            "https://gh.monlor.com/",
            "https://ghp.keleyaa.com/",
            "https://ghproxy.mirror.skybyte.me/",
            "https://fastgit.cc/",
            "https://xiaomo-station.top/",
            "https://github-proxy.lixxing.top/",
            "https://gh.shiina-rimo.cafe/",
            "https://gh.idayer.com/",
            "https://gh.996986.xyz/",
            "https://gitproxy.mrhjx.cn/",
            "https://getgit.love8yun.eu.org/",
            "https://ghm.078465.xyz/",
            "https://gh.ddlc.top/",
            "https://git.yylx.win/",
            "https://gh.198962.xyz/",
            "https://proxy.baguoyuyan.com/",
            "https://ghproxy.imciel.com/",
            "https://jiashu.1win.eu.org/",
            "https://git.820828.xyz/",
            "https://gh.1k.ink/",
            "https://ghproxy.net/",
            "https://github.ihnic.com/",
            "https://ghpxy.hwinzniej.top/",
            "https://github.mlmle.cn/",
            "https://gp.871201.xyz/",
            "https://github.zzrbk.xyz/",
            "https://ghproxy.cxkpro.top/",
            "https://gh.catmak.name/",
            "https://ghproxy.xzhouqd.com/",
            "https://hub.ddayh.com/",
            "https://kenyu.ggff.net/",
            "https://gh.halonice.com/",
            "https://gh.nxnow.top/",
            "https://github.boringhex.top/",
            "https://github.crdz.eu.org/",
            "https://github.lsdfxdk.nyc.mn/",
            "https://github.ednovas.xyz/",
            "https://tvv.tw/",
            "https://ggg.clwap.dpdns.org/",
            "https://github.788787.xyz/",
            "https://github.tianrld.top/",
            "https://gh.chjina.com/",
            "https://github.1ms.xx.kg/",
            "https://git.951959483.xyz/",
            "https://github.880824.xyz/",
            "https://gh.chalin.tk/",
            "https://gh.noki.icu/",
            "https://www.5555.cab/",
            "https://ghf.无名氏.top/",
            "https://y.whereisdoge.work/",
            "https://gh.xxooo.cf/",
            "https://github-proxy.memory-echoes.cn/",
            "https://free.cn.eu.org/",
            "https://github.geekery.cn/",
            "https://ghps.cc/",
            "https://gitproxy.127731.xyz/",
            "https://gh.con.sh/",
            "https://gh.dpik.top/",
            "https://down.npee.cn/",
            "https://git.669966.xyz/",
            "https://ghfile.geekertao.top/",
            "https://ghproxy.cn/",
            "https://git.40609891.xyz/",
            "https://ghproxy.monkeyray.net/",
            "https://gitproxy1.127731.xyz/",
            "https://hub.gitmirror.com/",
            "https://ghproxy.xiaopa.cc/",
            "https://ghproxy.cfd/",
            "https://github.tbedu.top/",
            "https://ghproxy.vansour.top/",
            "https://gh.wsmdn.dpdns.org/",
            "https://gh.bugdey.us.kg/",
            "https://github.bullb.net/",
            "https://github.ruojian.space/",
            "https://code-hub-hk.freexy.top/",
            "https://gitproxy.197545.xyz/",
            "https://ghproxy.mf-dust.dpdns.org/",
            "https://gh.jasonzeng.dev/",
            "https://j.1lin.dpdns.org/",
            "https://j.1win.ggff.net/",
            "https://git.zeas.cc/",
            "https://gh.echofree.xyz/",
            "https://github.kkproxy.dpdns.org/",
            "https://ghb.nilive.top/",
            "https://github.cn86.dev/",
            "https://github.oterea.top/",
            "https://ghproxy.fangkuai.fun/",
            "https://gh-proxy.net/",
            "https://gitproxy.click/",
            "https://ghproxy.cc/",
            "https://cf.ghproxy.cc/",
            "https://proxy.atoposs.com/",
            "https://github-proxy.com/",
            "https://github.zjzzy.cloudns.org/",
            "https://ghfast.top/",
            "https://gp.zkitefly.eu.org/",
            "https://gh.jdck.fun/",
            "https://git.tangbai.cc/",
            "https://ghproxy.1888866.xyz/",
            "https://github.limoruirui.com/",
            "https://gh.llkk.cc/",
            "https://gh.39.al/",
        ]
    )

    # RabbitMQ 连接地址（rabbitmq_url）由 PushNotifySettingsMixin 提供，默认即
    # docker-compose 内部服务名；本服务经它做 RPC 调用（不经过网关、不依赖 JWT），
    # 后端定时执行工作流也走同一连接串。

    # be-message 服务地址：管理员身份判定（GET /api/v1/message/admin/me）统一由
    # be-message 裁决（权限数据存于其 msg_admin 表），RPA 不再持有独立 RpaAdmin 表。
    # 默认指向 docker-compose 内部服务名；本地开发在 .env.dev 覆盖为 127.0.0.1。
    message_service_url: str = "http://be-message-service:18739"

    admin_base_path: str = "/api/admin/rpa"

    # 是否强制要求执行操作（execute，如执行工作流/定时计划）前已通过对应审批单
    # 与 publish 分开管控：默认关闭，治理成熟后开启，避免连带阻断社区发布
    require_approval_enabled: bool = False

    # 是否强制要求「公开到社区」的发布动作已通过 publish 审批单
    # （未通过则资源保持 is_public=false，一直 private）
    require_publish_approval_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file=(
            os.path.join(current_dir, "../.env.prod"),
            os.path.join(current_dir, "../.env.dev"),
        ),
        case_sensitive=False,
        env_file_encoding="utf-8",
        extra="ignore",
        # 空字符串环境变量视为「未设置」，回落字段默认值。
        # docker-compose 里用 ``${VAR:-}`` 透传可选覆盖项时，变量未设置会注入空串；
        # 若不忽略空值，int / bool / list 字段会直接解析失败（float('') 之类）。
        # 默认值只在本类声明一处，compose 不再重复写死业务默认。
        env_ignore_empty=True,
    )

    @property
    def effective_log_level(self) -> str:
        """生效的业务日志级别：LOG_LEVEL 显式设置优先，否则按运行模式推导。"""
        if self.log_level:
            return self.log_level.upper()
        if self.RUNNING_MODE == ConfigRunningModeEnum.DEV:
            return "INFO"
        return "WARNING"

    # 底下是不那么重要的配置
    # 推送渠道配置（message_config）、服务标识（SERVER_NAME / SERVER_ADDRESS）、
    # 渠道默认端点（pushme_url / pushplus_url）、hitokoto_api_url 等共用项
    # 由 PushNotifySettingsMixin 提供，此处只覆盖本服务有差异的默认值。
    SERVER_NAME: str = "rpa-browser"
    GEMINI_API_KEY: str = "NotNecessary"
    default_proxy_server: str = (
        ""  # 只要ip加端口就行,别加协议,httpx的all会自动处理,类似127.0.0.1:3128
    )
    # 代理绕过列表（服务端兜底）：逗号或分号分隔的 host 规则，命中的主机直连、不走代理。
    # 单个浏览器的绕过列表由用户自己配置（userbrowserinfo.proxy_bypass），本项只在浏览器未配置时兜底。
    # 默认绕过 B 站风控指纹域名：hdaa.shuzilm.cn 只有 A 记录，IPv6 代理池无法拨通，
    # 取不到指纹时发布按钮会静默放弃提交（评论失败且页面上没有 captcha）。
    # 与 default_proxy_server 同口径：只做运行时兜底，绝不落库（随部署环境变化）。
    browser_proxy_bypass: str = "*.shuzilm.cn"

    # ==================== browser_id（短雪花 ID，分钟步进）====================
    # 对外发布 ID 统一收敛到 bili_common 的分钟级短雪花（见规则 snowflake-id.mdc）：
    # 总位数恒 39 bits，初始 7~8 位十进制，取代原先第三方 snowflake-id 包的
    # 毫秒级 63 bits（18~19 位）实现。
    #
    # browser_id epoch（秒级时间戳）：默认 2026-01-01 00:00:00 UTC+8，
    # 可通过环境变量 BROWSER_ID_EPOCH_SEC 覆盖
    browser_id_epoch_sec: int = 1767196800
    # browser_id worker 编号（0~15），通过环境变量 BROWSER_ID_WORKER_ID 设置。
    # 多实例部署时必须互不相同；且需与 uid(1)/moment_id(2)/topic_id(3) 错开，
    # 避免跨实体在共用列（如 be-message 的 bizId）上碰撞
    browser_id_worker_id: int = 4
    # browser_id 序列号位宽（默认 4 = 每 worker 每分钟最多 16 个，总位数恒 39 bits）。
    # 开发/测试环境可放宽（如 7 = 每分钟 128 个）；⚠️ 变更位宽会改变对外 ID 数值
    # 空间、与已发布 ID 可能重叠，仅限清库重建的环境启用，生产保持默认 4。
    browser_id_sequence_bits: int = 4

    # ==================== action_id / workflow_id（短雪花 ID，分钟步进）====================
    # 对外发布的资源 ID 统一使用雪花 int（见规则 snowflake-id.mdc），废弃旧的
    # ca_xxx / wf_xxx / UUID 字符串业务 ID。worker_id 与 browser_id(4)、
    # uid(1)/moment_id(2)/topic_id(3) 错开，避免跨实体在共用列（be-message bizId）碰撞。
    # epoch 与 browser_id 同一基线（2026-01-01 00:00:00 UTC+8）。
    action_id_epoch_sec: int = 1767196800
    action_id_worker_id: int = 5
    action_id_sequence_bits: int = 4

    workflow_id_epoch_sec: int = 1767196800
    workflow_id_worker_id: int = 6
    workflow_id_sequence_bits: int = 4

    # 浏览器会话默认配置
    browser_session_auto_cleanup: bool = True  # 是否启用自动清理
    # 闲置回收是否在**非 PROD**（DEV / 本地）也执行。
    # 默认 True：本地调完工作流后浏览器同样按闲置策略回收，不会一直挂着；
    # 置 False 可退回旧行为（仅 PROD 执行空闲回收）。
    # 注：pin 占用（自动化任务）与存在 WebRTC 观看者的会话照旧跳过回收，
    # 所以「调试中正在看画面」不会被误关。
    browser_session_cleanup_all_modes: bool = True
    # 最大闲置时间（秒）→ 超过后先宽限再关实例出池。
    # 全链路从「开始闲置」到「关实例出池」不超过 5 分钟（300s）：
    #   60s 降级 → 180s 挂起 → 240s 进宽限（倒计时 60s）→ 300s 关实例。
    browser_session_max_idle_time: int = 240
    browser_session_cleanup_interval: int = 60  # 清理检查间隔（秒）
    browser_session_expiration_time: int | None = (
        None  # 会话过期时间（秒），None表示不过期
    )
    # ── 会话闲置三级软着陆（详见 docs/be-message-统一计划书.md §5.15）──
    # 活跃时间戳统一由 LiveService.touch() 刷新；三级阈值须满足
    # degrade_after < suspend_after < max_idle_time
    browser_stream_degrade_after: int = 60  # 闲置降级阈值（秒）：降质降帧
    browser_stream_suspend_after: int = 180  # 闲置挂起阈值（秒）：关流保实例
    browser_session_terminate_grace: int = 60  # 关实例前宽限倒计时（秒）
    # 会话回收（关闭浏览器上下文 / 释放池对象）的整体超时（秒）。
    # 超时后不再等待优雅关闭，直接杀 user_data_dir 对应进程组并清理 entry / 池对象，
    # 避免 close_all_streams / browser_context.close 卡死让会话永远停在 terminating。
    browser_session_release_timeout: int = 45
    # state=terminating 连续回收失败的重试上限；达到后直接强制清理（不再等下一轮）。
    browser_session_terminate_max_retries: int = 3

    # ── 浏览器 profile 磁盘占用治理（docs/浏览器profile磁盘占用优化计划书.md）──
    # HTTP / 媒体磁盘缓存上限（MB，0 = 不下发对应启动参数）。
    # Chromium 不设上限时会随磁盘容量放大：长跑会话实测单 profile 的
    # `Default/Cache` 涨到 1.4 GB（14.7 万个小文件），必须显式限流。
    # 关闭即清缓存（见下方 purge_on_close），这两个上限只需要覆盖**单次会话**的峰值；
    # 多回源几次可以接受，所以按「能少占就少占」取值：
    # 128 MB ≈ 8~10 个页面加载的静态资源，媒体缓存（音视频分段）RPA 基本不依赖，压到 32 MB。
    # 设 0 = 不下发该开关，回落 Chromium 默认（不推荐）。
    browser_disk_cache_size_mb: int = 128
    browser_media_cache_size_mb: int = 32
    # 会话关闭后清该 profile 的 HTTP 缓存（保留 Code Cache 与登录态，见计划书 §3.2）
    browser_profile_cache_purge_on_close: bool = True
    # 闲置 profile 缓存清扫间隔（秒，<=0 关闭该后台任务）
    browser_profile_cache_sweep_interval: int = 3600
    # profile 最近活动超过该秒数才算「闲置」，才允许连 Code Cache / GPU 缓存一起清
    browser_profile_cache_idle_seconds: int = 1800

    # ── 会话状态 SSE 推送（详见 docs/rpa-会话状态SSE推送计划书.md）──
    # 状态变更即时推送，替代前端 20s 生命周期轮询；
    # 心跳必须小于网关空闲超时（be-gateway ProxyEndPort.js: 180s）。
    browser_session_sse_heartbeat_interval: int = 15  # SSE 心跳间隔（秒）

    # ── 业务时区（签到 / 日统计的自然日判定统一走 app/utils/time_util.py）──
    # 签到 JSON 配置（app/data/sign_in_rewards.json）的 timezone 优先级更高，
    # 此处作为冷启动兜底。
    app_timezone: str = "Asia/Shanghai"

    # ── 工作流计费心跳（详见 docs/浏览器使用时长与会员权益计划书.md §8）──
    workflow_billing_heartbeat_interval: int = 300  # 定时任务运行中预扣间隔（秒）

    # ── 僵尸运行收口（进程重启/会话丢失后仍停留在 RUNNING 的运行记录自动置中断）──
    workflow_stale_run_grace_seconds: int = 600  # 宽限期（秒），覆盖 create_running→拉起浏览器窗口
    workflow_stale_run_reap_interval: int = 300  # 自动收口扫描间隔（秒）

    # ── 停止宽限期兜底（见 docs/工作流停止计划书.md §3.1）──
    # 现在停止接口会「置标记 + 立刻 task.cancel()」，正常路径不再依赖宽限期；
    # 这两个参数只兜底「仅置标记、未直接 cancel」的调用（周期扫描发现超时后强制终止）。
    workflow_stop_grace_seconds: int = 30  # 仅置标记后等待协作式收口的宽限期（秒）
    workflow_stop_scan_interval: int = 10  # 宽限期强制终止扫描间隔（秒）

    # ── Fork 上游自动同步（详见 docs/fork-上游同步计划书.md §4.4）──
    workflow_upstream_sync_interval: int = 600  # 自动同步扫描间隔（秒）

    # ── 工作流运行进度 SSE（详见 docs/rpa-workflow-调度外壳计划书.md §10）──
    # 进度事件即时推送，替代前端轮询；心跳必须小于网关空闲超时。
    workflow_run_sse_heartbeat_interval: int = 15  # SSE 心跳间隔（秒）
    workflow_run_progress_persist_interval: float = 1.0  # 循环进度落库节流（秒）
    # 运行消息 detail（步骤返回内容）最大字符数，0=不限制「用户配置」。
    # 打印 ≠ 落库：SSE 消息只在内存里转发、不写盘，因此这里默认不按用户配置裁剪，
    # 但**不等于无上限**——detail 仍受下面的 workflow_run_log_detail_max_bytes
    # 硬上限（UTF-8 字节）约束，见 docs/长跑运行内存加固计划书.md §3.2。
    workflow_run_log_detail_max_length: int = 0
    # 单条运行消息 detail 的硬上限（UTF-8 字节）：0 只表示「不按用户配置裁剪」，
    # 不表示无上限。长循环 + 大接口响应时，一条 detail 可达数 MB，1000 条缓冲
    # 就能把主进程堆顶到 GB 级。
    workflow_run_log_detail_max_bytes: int = 32 * 1024
    # 单 run 运行消息环形缓冲的字节预算（0 = 只看条数）：超出后丢最旧消息，
    # 保证「一个 run 常驻内存的日志对象量」与循环次数无关。
    workflow_run_log_buffer_max_bytes: int = 8 * 1024 * 1024
    # 单个 SSE 订阅者运行消息队列的字节预算（0 = 只看条数）：慢消费者超预算丢最旧帧。
    workflow_run_log_queue_max_bytes: int = 8 * 1024 * 1024

    # ── 调试模式自动关闭（工作流级 log_debug，见 docs/长跑运行内存加固计划书.md §6）──
    # 开启 N 天后自动关闭；0 = 不自动关闭。只在 log_debug 由非 True → True 时写入
    # 截止时间，编辑工作流不会续期（不用 updated_at 判定）。
    workflow_log_debug_max_days: int = Field(default=3, ge=0, le=365)

    # ── 容错失败熔断（on_error=continue 的容忍上限）──
    # 一次运行里「被 on_error=continue 跳过」的失败步骤数达到该阈值时，即使顶层步骤
    # 全部成功，也把运行结论降级为 failed：避免「跑了 200 条、失败 190 条、结论成功」
    # 这种假成功。0 = 关闭该熔断（只保留运行告警与计数）。
    workflow_tolerated_fail_failed_threshold: int = 10
    # 熔断的「失败占比」下限：仅在达阈值**且**循环体内失败占比超过该值时判失败。
    # 背景：批量任务里同一处降级（如 LLM 额度耗尽→回抄评论）会在每条数据上重复出现，
    # 按绝对次数熔断会把「62 成功 / 13 失败」的正常运行打成失败。
    # 设为 0 表示只按绝对次数熔断（退回旧行为）。
    workflow_tolerated_fail_max_ratio: float = 0.3

    # ── 资源失败熔断（业务工作流的**主要**成败判据）──
    # 资源记录（workflowresourcerecord）的 failed 数达到该阈值时，即使所有步骤都执行
    # 成功，运行结论也判 failed：步骤成功只代表动作跑完，业务是否真的办成要看资源结果。
    # 有资源记录时该判据优先于「容错失败熔断」；0 = 关闭（退回纯步骤级判定）。
    # 已知边界：默认 1 意味着「任一资源失败即整轮失败」，既不看失败占比也不区分
    # fail_reason，批量工作流里「下一轮重试」这类可重试软失败会稳定触发误报。
    # 2026-11-08 run de801661：153 条资源中 134 成功 / 18 失败（11.8%），
    # 顶层步骤 18/18 全绿仍判 failed。调整方案与阈值见
    # docs/通知动作与运行告警计划书.md §D5，本处仅标注风险，不改变默认行为。
    workflow_resource_fail_failed_threshold: int = 1
    # 资源失败按 fail_reason 分类：命中任一关键词的 failed 记为「可重试软失败」，
    # 只留痕与告警、不参与运行结论降级；未命中关键词的一律按致命失败（fail-safe，
    # 保证未知错误仍能判失败）。逗号分隔；留空 = 关闭分类（退回旧行为）。
    # 关键词由配置注入，执行引擎不内置任何业务文案，见计划书 §D5.1。
    workflow_resource_soft_fail_keywords: str = "下一轮重试,可能未生效,中途异常"

    # ── 重启断点恢复（同一计划书 §10.6）──
    workflow_resume_on_startup: bool = True  # 总开关：启动时执行自动恢复扫描
    workflow_resume_max_count: int = 3  # 同一条运行最多连续恢复次数（防重启死循环）
    workflow_resume_max_age_seconds: int = 21600  # 中断超过该时长不再恢复（默认 6h）

    # ── 0 步中断自动重跑（与断点恢复解耦，见 docs/同浏览器工作流排队计划书.md §4.1）──
    # 服务重启把残留 RUNNING 收口为 INTERRUPTED；若 checkpoint=0 且无资源记录，
    # 说明一个步骤都没执行完、也没有任何资源被处理，语义等同 QUEUED，重启后
    # 自动整轮重跑一次，避免用户看到一条「非业务原因」的意外失败。
    # 与 resume_on_restart 无关（后者默认关、只管断点续跑）；False = 关闭该行为。
    workflow_auto_restart_unstarted_interrupted: bool = True

    # ── 运行结束后浏览器资源回收 ──
    # 工作流跑完后，若该浏览器没有其它工作流在运行、且未被用户占用（调试/观看），
    # 及时关闭会话释放内存。置 False 完全关闭该回收，退回旧的闲置回收兜底。
    # 运行结束是否回收浏览器：默认 False = 只关闭本次运行打开的页面，
    # 浏览器交给空闲生命周期回收（见 docs/多页面并行执行计划书.md §3）
    workflow_release_browser_after_run: bool = False


    # ── 剩余时长月度清零（每月 1 号 00:05 把上月所有账户余额清零）──
    duration_monthly_reset_enabled: bool = True  # 是否启用月初余额清零

    # ── Casdoor 支付对账（详见计划书 §3.3；Basic auth 使用应用 client 凭证）──
    casdoor_endpoint: str = (
        ""  # Casdoor 站点根地址，如 https://casdoor.example.com；空=未启用支付对账
    )
    casdoor_client_id: str = ""
    casdoor_client_secret: str = ""
    casdoor_verify_timeout: float = 5.0  # 对账请求超时（秒）

    # ── 多观看者并发直播（详见 docs/rpa-多观看者并发直播计划书.md）──
    # 同一 page 只允许一个 screencast，因此帧源为页级共享；每个观看者各持一条
    # PeerConnection 与媒体轨道（暂停 / 档位 / 可见性均为观看者级）。
    # ⚠️ 每条观看者连接都会独立编码一份 H264，CPU 随人数线性增长。
    browser_webrtc_max_viewers: int = 0  # 单会话最大观看者数，0 = 不限制
    # 非 connected 状态（新建协商中 / 断线自愈中）的宽限秒数，超时仍未恢复才回收。
    # 活性判定依据是 pc.connectionState（ICE/DTLS 自带保活），前端无需发心跳（§10.7）。
    browser_webrtc_viewer_idle_timeout: int = 60
    browser_webrtc_viewer_reap_interval: int = 20  # 观看者回收扫描间隔（秒）

    # ── 浏览器启动内存准入与排队 ──
    # 启动浏览器前先检查系统可用内存：内存充足立即放行；不足则进入启动队列排队。
    # 队列分两条：VIP 队列优先于普通用户队列；VIP 身份来自 x-bili-vip-status 请求头。
    browser_launch_queue_enabled: bool = (
        True  # 是否启用内存准入排队（关闭=不做任何限制）
    )
    browser_launch_min_available_memory_mb: int = (
        1024  # 启动单个浏览器所需的「最小可用内存」(MB)，低于该值拒绝放行
    )
    browser_launch_reserved_memory_mb: int = (
        768  # 单个浏览器启动的内存预留额度(MB)：用于并发准入记账，避免瞬时放行打爆内存
    )
    browser_launch_admit_cooldown_ms: int = (
        1000  # 两次放行的最小间隔(ms)：给浏览器进程内存爬升留出时间
    )
    browser_launch_queue_tick_interval_ms: int = 1000  # 队列兜底轮询间隔(ms)
    browser_launch_queue_max_wait_time: int = (
        600  # 排队最大等待时间(秒)，超时抛错；0 表示不限。仅手动运行生效，
        # 定时任务（后台执行）排队等启动名额不限时，见 run_workflow._queue_wait_forever
    )
    # 同步创建请求（内存已放行）等待浏览器真正落地的最长时间（秒）。
    # 超时直接返回明确错误并强制清理半成品，避免请求线程被卡死的启动流程拖住。
    # 实测冷启动（AppImage 首次 FUSE 挂载 + 指纹注入）会超过 30s：默认放到 60，
    # 机器更慢或同时启动多个时继续调大（环境变量 BROWSER_LAUNCH_SETTLE_TIMEOUT）。
    browser_launch_settle_timeout: int = 60

    # ── 排队时长估算（ETA）──
    # 用「连续放行间隔」的实测均值 × 前方人数估算等待时长，供前端展示。
    # 仅采样「放行后队列仍有等待者」的间隔：此时放行节奏由内存释放 + 冷却共同决定，
    # 才是排队时长的有效信号；队列排空后的间隔只反映空闲时长，纳入会严重高估。
    browser_launch_eta_sample_window: int = 20  # 放行间隔采样窗口（最近 N 次连续放行）
    browser_launch_eta_min_samples: int = (
        3  # 生效所需的最少样本数；不足则退化为冷却下限估算（偏乐观，标记为不可信）
    )

    # ── 浏览器内存实测估算（实测校准准入额度，防止并发启动 OOM）──
    # 实测口径：按会话的 --user-data-dir 聚合 Chromium 进程树，累加 /proc 的 PSS
    # （共享内存按比例分摊，避免多进程重复计数）。本机实测参考：
    # 有头 Chromium 空页面 ≈ 435MB，重 DOM 页面 ≈ 465MB，每多开 1 个 page ≈ +15~20MB。
    browser_memory_estimate_enabled: bool = True  # 是否按实测占用自适应调整预留额度
    browser_memory_scan_interval: int = 15  # 全量扫描浏览器进程内存的间隔(秒)
    browser_memory_post_launch_delay: int = 10  # 启动完成后延迟多久采样(秒)，等内存爬升
    browser_memory_sample_window: int = 20  # 内存样本滑动窗口长度
    browser_memory_min_samples: int = 3  # 至少积累多少样本才用实测值覆盖基准值
    browser_memory_safety_factor: float = 1.1  # 实测值的安全系数（额外留出的余量）
    browser_memory_min_sample_mb: int = (
        64  # 低于该值的采样视为噪声（进程未真正起来），丢弃
    )

    # ── 并发护栏（除内存外的硬性上限，双保险防 OOM）──
    browser_launch_max_memory_percent: float = (
        90.0  # 系统内存使用率红线(%)：超过则一律不放行，避免 OOM Killer 介入
    )
    browser_max_concurrent_instances: int = (
        0  # 同时存在的浏览器实例数上限（运行中+启动中）；0 表示仅按内存限制
    )

    # 浏览器页面数量限制配置
    browser_max_pages_per_context: int = 10  # 每个浏览器上下文的最大页面数

    # ── Cookie 批量操作（导入 / 导出 / 清空）单次请求的浏览器数量上限 ──
    # 三个批量接口都是逐项串行执行，不是免费的分页参数：每项要取会话、读写 cookie、
    # 刷新页面，批量导入在 launch_if_not_running=true 时还要串行启动浏览器（受启动队列
    # 约束），几十项就是分钟级请求；批量越大越容易撞反向代理的读超时，出现「前端报
    # 超时、后端仍在执行（已生效但显示失败）」这类最难排查的不一致。
    # 导出还额外受响应体大小约束：每个浏览器几百条 cookie 的明文 JSON 可达数 MB。
    # 超限由请求模型直接拒绝（不静默截断），调用方分批多次请求即可。
    # 环境变量：COOKIE_BATCH_MAX_BROWSERS（必须 >= 1，否则请求模型的 max_length 非法）
    cookie_batch_max_browsers: int = Field(50, ge=1)

    # 工作流控制流嵌套深度限制
    workflow_max_nesting_depth: int = 10  # 最大嵌套深度（Loop/IfElse）

    # ── 循环通用护栏（与站点/业务无关，见 docs/长跑运行内存加固计划书.md §3.5）──
    # 动作参数 max_iterations / max_duration_seconds 留空时回落到这两个默认值。
    # 0 = 不限制（保持存量工作流行为不变）；超限时循环收口并记 WARNING，
    # 按循环步骤自身的 on_error 策略决定「容忍继续」还是「判失败」。
    workflow_loop_default_max_iterations: int = 0
    workflow_loop_default_max_duration_seconds: float = 0.0
    # 每轮循环冷却的兜底秒数：动作里 `iteration_wait_seconds` 写成 {{变量}} 模板、
    # 而工作流没给该变量赋值（或值非法）时回落到这里。0 = 不额外等待
    # （此时循环体尾部自己写的固定 wait 仍照常生效）。
    workflow_loop_default_iteration_wait_seconds: float = 0.0

    # ── 长跑内存归还（见 docs/长跑运行内存加固计划书.md §3.4）──
    # 每次 run 收口后都会 gc.collect() + malloc_trim；这里的低频任务只在
    # RSS 超过阈值时再回收一次，避免堆高水位只涨不还。
    workflow_memory_trim_interval: int = 300  # 周期任务间隔（秒），0 = 关闭
    workflow_memory_trim_rss_threshold_mb: int = 1024  # 仅 RSS 超过该值才回收

    # WebRTC 视频流配置（清晰度档位见计划书 §5.18）
    # 档位只调压缩率（JPEG 质量 / 编码码率）与帧率：采集分辨率恒为页面真实视口尺寸，
    # 切档不会改变画面尺寸 / 布局，因此没有分辨率相关配置项。
    browser_webrtc_idle_timeout: int = 300  # WebRTC 流最大闲置时间（秒），默认5分钟
    # 原画档：JPEG 质量拉满、码率抬到高位近似无损
    browser_stream_original_quality: int = 100  # 原画档 JPEG 质量（0-100）
    browser_stream_original_max_fps: int = 30  # 原画档最大帧率
    # 原画档 WebRTC 编码目标码率（bps）：aiortc 默认上限仅 1.5M(VP8)/3M(H264)，
    # 1080p 桌面会被压糊（二维码/小字不可辨），需抬到高位近似无损
    browser_stream_original_bitrate: int = 15_000_000
    browser_stream_ultra_quality: int = 90  # 超清档 JPEG 质量（0-100）
    browser_stream_ultra_max_fps: int = 30  # 超清档最大帧率
    browser_stream_medium_quality: int = 65  # 标清档 JPEG 质量（0-100）
    browser_stream_medium_max_fps: int = 15  # 标清档最大帧率
    browser_stream_degrade_quality: int = 50  # 流畅档（原「降级档」）JPEG 质量（0-100）
    browser_stream_degrade_max_fps: int = 5  # 流畅档最大帧率

    # Alembic 数据库迁移配置
    # 同浏览器工作流排队：等待执行权的最长时间（秒），超时判失败（见排队计划书）
    workflow_queue_timeout_seconds: int = 1800
    alembic_auto_migrate: bool = True  # 是否在应用启动时自动执行数据库迁移
    alembic_upgrade_target: str = "heads"  # 迁移目标版本，默认为最新版本

    # 浏览器操作日志采集配置（用户未做任何设置时的服务端兜底值）
    action_log_default_enabled: bool = (
        False  # 默认是否采集操作日志（用户可按 action 覆盖）
    )
    action_log_max_payload_length: int = (
        4000  # params/result/variables 序列化后最大字符数
    )
    # debug 模式（用户级调试开关）下单字段 payload 的上限，取代历史上的 0（不截断）。
    # debug 仍保留「字段全记、成功也记」语义，但**不得**再放大成无上限：
    # 长循环 + 完整变量池会把每条日志写成 1.5MB，堆直接被顶到 GB 级。
    action_log_debug_max_payload_length: int = 64 * 1024
    # 任何单条 payload（params / result_data / variables / 页面快照）的硬上限，
    # 与用户配置、debug 配置取更严者；0 = 不限制（不推荐，仅保留逃生口）。
    action_log_max_payload_hard_limit: int = 256 * 1024
    # variables 的结构瘦身档位（调试模式下每步都记完整变量池，必须先控体积）：
    # 单个字符串字符数、单个 dict/list 项数、最大递归深度。命中即补 `_truncated`。
    action_log_variables_max_str_length: int = 2048
    action_log_variables_max_items: int = 100
    action_log_variables_max_depth: int = 4
    action_log_default_retention_days: int = (
        7  # 默认日志保留天数（超期由周期清理任务删除），0 表示永久保留
    )
    # === 操作日志表空间空洞回收（actionlogrecord 的 InnoDB data_free）===
    # DELETE 只把页标记为可复用、不缩小 .ibd；按阈值 ANALYZE + ALTER TABLE FORCE
    # 重建表把空洞还给操作系统。默认开启（P0），所有开关可用 env 覆盖。
    action_log_tablespace_reclaim_enabled: bool = True
    # 回收检查最小间隔（秒）：默认每日一次；<=0 表示关闭独立间隔任务（仍随 cleanup 检查）
    action_log_tablespace_reclaim_interval: int = 24 * 60 * 60
    # 空洞占比阈值（%）：data_free / (data_length + data_free) * 100
    action_log_tablespace_max_free_pct: float = 20.0
    # 空洞绝对值阈值（GB）：小表占比高也不值得重建
    action_log_tablespace_min_free_gb: float = 1.0
    # DDL 等待元数据锁（MDL）的上限（秒）：宁可失败等下一次，也不长挡业务查询
    action_log_tablespace_lock_wait_timeout: int = 30
    # 截图动作把 base64 内联进 ActionResult 的上限（字符数，0 = 不限制）。
    # 截图的 base64 会随 last_output / 步骤结果活到本次运行结束（调试模式下还会进
    # 操作日志），全页 PNG 动辄几十 MB，10 个页面同时跑会把进程堆顶起来；
    # 超过上限时只回 size，不再内联 base64。
    screenshot_max_inline_bytes: int = 4 * 1024 * 1024
    # 操作日志过期清理任务执行间隔（秒）。日志表按 started_at 保留
    # action_log_default_retention_days 天，防止无限增长占满硬盘
    action_log_cleanup_interval: int = 24 * 60 * 60
    # === 表容量固定上限（除时间窗口外的兜底）===
    # 时间窗口只能限制「多旧」，限制不了「窗口内写多少」：一次重负载运行就能在 7 天
    # 窗口内写入百万级日志。超过上限后按时间列从旧到新删除，保留最新 max_rows 行。
    # 0 = 不限制。
    action_log_max_rows: int = 2_000_000
    resource_record_max_rows: int = 2_000_000
    # 容量清理单批删除行数：分批提交，避免一次删除百万行造成长事务锁表
    record_cap_delete_batch_size: int = 10_000
    # 资源记录容量清理任务执行间隔（秒）
    resource_record_cleanup_interval: int = 24 * 60 * 60
    # 是否将操作日志落库改为「RabbitMQ 生产 / 消费拆分」：开启后日志投递到
    # rpa_log_exchange 由同进程消费端异步落库（与业务执行解耦），投递失败自动回落
    # 同步直写。默认开启（true）：日志不再占用 RPA 执行协程的同步写库时间；
    # RabbitMQ 本就是 RPC 的硬依赖，停用时日志自动降级为同步直写，不丢日志。
    action_log_use_mq: bool = True
    # 日志投递熔断：投递失败后进入冷却期（秒），冷却期内直接同步直写，
    # 避免队列不可用时每条日志都触发一次建连等待、拖死 RPA 执行线程
    action_log_mq_cooldown_seconds: float = 30.0


settings = Settings()


class CONF:
    """
    配置类
    """

    class Path:
        """
        路径配置
        """

        logs = os.path.join(current_dir, "./logs")
        project_root = PROJECT_ROOT
        user_data_dir = os.path.join(PROJECT_ROOT, "user_data_dir")


__all__ = ["settings", "CONF", "PushChannelConfig"]
