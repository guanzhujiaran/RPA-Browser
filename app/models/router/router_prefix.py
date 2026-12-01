from bili_common.models import StrEnumAutoDoc
from app.config import settings


class RouterPrefix(StrEnumAutoDoc):
    # === 核心资源层 ===
    BROWSER = "/browser"  # 浏览器指纹/插件/通知配置管理
    BROWSER_SESSION = "/browser/session"  # 浏览器会话管理（动态实例）
    BROWSER_MEMBERSHIP = (
        "/browser/membership"  # 时长 / 会员权益（余额、签到、兑换、统计）
    )

    # === 操作控制层 ===
    BROWSER_CONTROL = "/browser/control"  # 浏览器实时控制总入口

    # === 系统管理层 ===
    ADMIN = settings.admin_base_path  # 管理员接口
    SYSTEM = "/system"  # 系统级接口（健康检查等）


class BrowserFingerprintRouterPath(StrEnumAutoDoc):
    """浏览器指纹管理路由路径 - prefix: /browser"""

    gen_rand_fingerprint = "/gen_rand_fingerprint"
    list_exec_versions = "/list_exec_versions"
    upsert_fingerprint = "/upsert_fingerprint"
    read_fingerprint = "/read_fingerprint"
    delete_fingerprint = "/delete_fingerprint"
    count_fingerprint = "/count_fingerprint"
    list_fingerprint = "/list_fingerprint"
    rename_fingerprint = "/rename_fingerprint"


class BrowserMembershipRouterPath(StrEnumAutoDoc):
    """时长 / 会员权益路由路径 - prefix: /browser/membership"""

    membership_products_upsert = "/membership/products/upsert"
    membership_products_list = "/membership/products/list"
    get_account = "/get_account"
    sign_in = "/sign_in"
    sign_in_calendar = "/sign_in/calendar"
    sign_in_overview = "/sign_in/overview"
    sign_in_makeup = "/sign_in/makeup"
    sign_in_reward_exchange = "/sign_in/reward_exchange"
    redeem = "/redeem"
    ledger_list = "/ledger_list"
    usage_stats = "/usage_stats"
    payment_products = "/payment/products"
    payment_confirm = "/payment/confirm"
    payment_notify = "/payment/notify"


class BrowserSessionRouterPath(StrEnumAutoDoc):
    """会话管理路由路径 - prefix: /browser/control（与浏览器控制入口同前缀）"""

    create = "/create"
    status = "/status"
    events = "/events"  # 会话状态 SSE 事件流（状态变更即时推送）
    queue_status = "/queue_status"
    close = "/close"


class BrowserControlRouterPath(StrEnumAutoDoc):
    # === 浏览器操作信息 ===
    browser_info = "/browser/info"

    # === 操作管理 ===
    actions_registered = "/actions/registered"
    actions_execute = "/actions/execute"
    actions_batch = "/actions/batch"
    actions_preview = "/actions/preview"
    actions_validate = "/actions/validate"
    actions_execute_step = "/actions/execute-step"

    # === 自定义操作 ===
    custom_actions_list = "/custom-actions/list"
    custom_actions_reload = "/custom-actions/reload"
    custom_actions_get = "/custom-actions/get"
    custom_actions_create = "/custom-actions/create"
    custom_actions_update = "/custom-actions/update"
    custom_actions_delete = "/custom-actions/delete"
    custom_actions_import = "/custom-actions/import"
    custom_actions_export = "/custom-actions/export"
    custom_actions_tags = "/custom-actions/tags"
    custom_actions_tags_search = "/custom-actions/tags/search"
    custom_actions_names_search = "/custom-actions/names/search"

    # === 工作流管理 ===
    workflows_list = "/workflows/list"
    workflows_get = "/workflows/get"
    workflows_create = "/workflows/create"
    workflows_update = "/workflows/update"
    workflows_delete = "/workflows/delete"
    workflows_import = "/workflows/import"
    workflows_export = "/workflows/export"
    workflows_duplicate = "/workflows/duplicate"
    workflows_execute = "/workflows/execute"
    workflows_execute_step = "/workflows/execute-step"
    workflows_run = "/workflows/run"
    workflows_runs = "/workflows/runs"
    workflows_runs_get = "/workflows/runs/get"
    workflows_runs_stop = "/workflows/runs/stop"
    # 运行进度 SSE 事件流（首帧快照 + 进度推送 + 心跳，终态后关闭）
    workflows_runs_events = "/workflows/runs/events"
    # 断点恢复：手动「继续运行」被中断的运行
    workflows_runs_resume = "/workflows/runs/resume"
    # 已处理资源记录（去重数据源，含记录主键 id 与业务主键 resource_id）
    workflows_resources_list = "/workflows/resources/list"
    # 手工新增/更新一条已处理资源记录（修正去重数据）
    workflows_resources_create = "/workflows/resources/create"
    # 删除已处理资源记录（单条 / 勾选批量 / 按运行清理，支持 dry_run）
    workflows_resources_delete = "/workflows/resources/delete"

    # === MCP 调试（供 fastapi-mcp 生成工具，tag=BROWSER_CONTROL_MCP_DEBUG）===
    debug_actions_list = "/debug/actions/list"
    debug_actions_get = "/debug/actions/get"
    debug_actions_validate = "/debug/actions/validate"
    debug_actions_execute = "/debug/actions/execute"
    debug_actions_save = "/debug/actions/save"
    debug_workflows_run_and_wait = "/debug/workflows/run-and-wait"
    debug_runs_logs = "/debug/runs/logs"
    debug_action_logs_recent = "/debug/action-logs/recent"

    # === 操作日志查询 ===
    action_logs_list = "/action-logs/list"
    action_logs_get = "/action-logs/get"
    action_logs_by_execution = "/action-logs/by-execution"
    action_logs_delete = "/action-logs/delete"
    action_logs_clear = "/action-logs/clear"
    action_logs_stats = "/action-logs/stats"

    # === 系统微服务 ===
    system_services_list = "/system-services/list"

    # === WebRTC 视频流 ===
    webrtc_offer = "/webrtc/offer"
    webrtc_answer = "/webrtc/answer"
    webrtc_ice_candidate = "/webrtc/ice-candidate"
    # 批量候选端点：建连期前端攒 200ms 批量上报，替代逐个 POST（见计划书 §10.9）
    webrtc_ice_candidates = "/webrtc/ice-candidates"
    webrtc_status = "/webrtc/status"
    webrtc_close = "/webrtc/close"
    webrtc_quality = "/webrtc/quality"
    webrtc_visibility = "/webrtc/visibility"
    webrtc_pause = "/webrtc/pause"
    webrtc_heartbeat = "/webrtc/heartbeat"  # 观看者保活（多观看者并发直播）


class UserBrowserDefaultSettingRouterPath(StrEnumAutoDoc):
    """用户浏览器默认设置路由路径 - prefix: /browser"""

    get_settings = "/default-settings/get"
    create_or_update_settings = "/default-settings/create-or-update"
    delete_settings = "/default-settings/delete"
    apply_settings = "/default-settings/apply"
    get_server_user_setting_defaults = "/default-settings/server-defaults/get"


class NotifyRouterPath(StrEnumAutoDoc):
    """通知管理路由路径 - prefix: /browser"""

    upsert_notify_config = "/notify/conf/upsert"
    read_notify_config = "/notify/conf/read"
    delete_notify_config = "/notify/conf/delete"


class BrowserFeedbackRouterPath(StrEnumAutoDoc):
    """报错反馈路由路径 - prefix: /browser"""

    feedback_submit = "/feedback/submit"
    feedback_list = "/feedback/list"


class AdminPermissionRouterPath(StrEnumAutoDoc):
    """等级权限 / 指纹配额管理路由路径 - prefix: /api/admin/rpa（仅 root）"""

    permission_levels = "/permission/levels"
    permission_update = "/permission/update"
    permission_reset = "/permission/reset"


class AdminFeedbackRouterPath(StrEnumAutoDoc):
    """报错 / 反馈管理端路由路径 - prefix: /api/admin/rpa（管理员）

    管理端对**全部用户（含未登录游客）**提交的反馈做 CRUD 与状态处理，
    与用户侧 ``/browser/feedback/*``（按 mid 归属隔离）互不影响。
    """

    feedback_list = "/feedback/list"
    feedback_get = "/feedback/get"
    feedback_create = "/feedback/create"
    feedback_update = "/feedback/update"
    feedback_delete = "/feedback/delete"


class AdminWorkflowRouterPath(StrEnumAutoDoc):
    """工作流管理端路由路径 - prefix: /api/admin/rpa（仅 root）

    root 对全部用户的工作流拥有完整管理特权，与用户侧
    /browser/control/workflows/* 隔离，避免普通用户页面混入全量数据。
    """

    workflow_list = "/workflow/list"
    workflow_get = "/workflow/get"
    workflow_update = "/workflow/update"
    workflow_delete = "/workflow/delete"
    workflow_set_enabled = "/workflow/set-enabled"
    workflow_runs = "/workflow/runs"
    # 内容治理：下架封禁 / 解除封禁（见 docs/rpa-内容下架封禁计划书.md）
    workflow_ban = "/workflow/ban"
    workflow_unban = "/workflow/unban"


class AdminActionRouterPath(StrEnumAutoDoc):
    """动作管理端路由路径 - prefix: /api/admin/rpa（仅 root）

    root 对全部用户的动作拥有监督与治理权限（跨作者查看、下架封禁 / 解封），
    与用户侧 /browser/control/custom-actions/*（按 mid 归属隔离）完全分离。
    """

    action_list = "/action/list"
    action_get = "/action/get"
    action_ban = "/action/ban"
    action_unban = "/action/unban"
