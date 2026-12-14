import os
import datetime
import socket
import requests
import json

print("🔴2026/12/12更新,22点前按名单启用并设置执行时间2355，22点后禁用所有🔴")

# ================= 配置区 =================

WHITELIST = {
    "脚本控制2": "5 23,0 * * *",
    "一键完成": "18 0 * * *",
}

# ---------- 内置默认名单 ----------
# 值格式："状态"  或  "任意内容,任意内容,状态"
#   - 状态：e=enable / d=disable（兼容 enable / disable / off / 0 / false 等）
# 说明：新逻辑不再需要"时长/窗口"，这两个字段会被忽略，仅最后一个字段（状态）生效。
_DEFAULT_JD_TASKS = {
}

# ---------- 加载环境变量覆盖配置 ----------
def _load_task_map(env_name, default_map):
    raw = os.environ.get(env_name)
    if not raw or not raw.strip():
        return dict(default_map)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("必须是 JSON 对象")
        return {str(k): str(v) for k, v in data.items()}
    except Exception as e:
        print(f"⚠️ 环境变量 {env_name} 解析失败({e})，回退内置默认值")
        return dict(default_map)

JD_TASKS = _load_task_map("JD_TASKS", _DEFAULT_JD_TASKS)

# =========================================

# ---------- 关键时间点 ----------
# 晚于/等于该时间点 → 禁用所有任务（白名单除外）；早于该时间点 → 全部排到 23:55
CUTOFF_HOUR = 22
CUTOFF_MINUTE = 0
# 统一执行时间 23:55
TARGET_CRON = "55 23 * * *"

PAGE_SIZE = 100
MAX_PAGES = 200


# ================= 容器唯一标识 =================
def _get_node_id():
    env_id = os.environ.get("SCHEDULE_NODE_ID")
    if env_id:
        return env_id.strip()

    path = os.environ.get("SCHEDULE_NODE_ID_FILE", "/data/schedule_node_id")
    try:
        if os.path.exists(path):
            with open(path, "r") as f:
                nid = f.read().strip()
                if nid:
                    return nid
        import uuid
        nid = uuid.uuid4().hex
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(nid)
        return nid
    except Exception:
        return socket.gethostname()


# ================= 干跑模式 =================
def _env_flag(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "y")

DRY_RUN = _env_flag("DRY_RUN", False)
DRY_RUN_NO_FETCH = _env_flag("DRY_RUN_NO_FETCH", False)
# ============================================


def _parse_task_state(value):
    """仅解析任务状态字段，返回 'enable' 或 'disable'。
    兼容格式：
      - "e" / "enable" / "enabled"
      - "d" / "disable" / "disabled" / "off" / "0" / "false"
      - "5,0,e"  （新逻辑忽略前两个字段，只取最后一个状态）
      - 纯数字（视为 enable）
    """
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
        raw_state = parts[-1].lower() if parts else "e"
        if raw_state in ("d", "disable", "disabled", "off", "0", "false"):
            return "disable"
        return "enable"
    return "enable"


def _is_disabled_task(name):
    """判断某任务在 JD_TASKS 中是否标记为 disable"""
    if name not in JD_TASKS:
        return False
    return _parse_task_state(JD_TASKS[name]) == "disable"


# ---------- 任务抓取 ----------
def extract_tasks(data):
    tasks = []
    if isinstance(data, list):
        for item in data:
            tasks.extend(extract_tasks(item))
    elif isinstance(data, dict):
        if 'id' in data and 'name' in data:
            tasks.append(data)
        else:
            for val in data.values():
                tasks.extend(extract_tasks(val))
    return tasks


def _fake_tasks():
    tasks = []
    i = 1
    for name in WHITELIST:
        tasks.append({
            "id": i, "name": name, "command": f"python {name}.py",
            "cron_expression": "0 0 * * *", "is_enabled": True,
        })
        i += 1
    for name, val in JD_TASKS.items():
        state = _parse_task_state(val)
        tasks.append({
            "id": i, "name": name, "command": f"python {name}.py",
            "cron_expression": "0 0 * * *",
            "is_enabled": (state != "disable"),
        })
        i += 1
    tasks.append({
        "id": i, "name": "某个未列名任务", "command": "python x.py",
        "cron_expression": "0 3 * * *", "is_enabled": True,
    })
    return tasks


def get_all_tasks(api_base, headers):
    if DRY_RUN and DRY_RUN_NO_FETCH:
        print("🧪 [DRY-RUN] 离线模式，使用假任务数据")
        return _fake_tasks()

    all_tasks = []
    page = 1
    while page <= MAX_PAGES:
        url = f"{api_base}/tasks?page={page}&page_size={PAGE_SIZE}"
        try:
            res = requests.get(url, headers=headers, timeout=15)
        except Exception as e:
            print(f"❌ 请求异常: {e}")
            break
        if res.status_code != 200:
            print(f"❌ 获取第 {page} 页失败: {res.status_code}")
            break
        page_tasks = extract_tasks(res.json())
        if not page_tasks:
            break
        all_tasks.extend(page_tasks)
        if len(page_tasks) < PAGE_SIZE:
            break
        page += 1
    return all_tasks


# ---------- 状态判断 ----------
def is_task_enabled(task):
    for key in ("is_enabled", "enabled", "is_active", "active"):
        if key in task:
            return bool(task[key])
    status = task.get("status")
    if isinstance(status, bool):
        return status
    if isinstance(status, (int, float)):
        return status != 0
    if isinstance(status, str):
        s = status.strip().lower()
        if s in ("enabled", "running", "active", "on", "1", "true"):
            return True
        if s in ("disabled", "stopped", "inactive", "off", "0", "false"):
            return False
    return None


# ---------- 底层 API 封装 ----------
def _dry_log(action, detail=""):
    print(f"🧪 [DRY-RUN] {action}" + (f" | {detail}" if detail else ""))


class _FakeResp:
    status_code = 200
    text = ""
    def json(self):
        return {}


def _try_requests(url, headers, methods, payloads=None, ok_codes=(200, 201, 204)):
    payloads = [None] if payloads is None else payloads

    is_write = any(m in (requests.put, requests.patch, requests.post, requests.delete)
                   for m in methods)
    if DRY_RUN and is_write:
        method_name = methods[0].__name__.upper() if methods else "?"
        payload_desc = payloads[0] if payloads[0] is not None else "(无 body)"
        _dry_log(f"将请求 {method_name} {url}", f"payload={payload_desc}")
        return _FakeResp()

    for payload in payloads:
        for method in methods:
            try:
                kwargs = {"headers": headers, "timeout": 10}
                if payload is not None:
                    kwargs["json"] = payload
                res = method(url, **kwargs)
                if res.status_code in ok_codes:
                    return res
            except Exception:
                continue
    return None


def disable_task(api_base, headers, task_id):
    res = _try_requests(f"{api_base}/tasks/{task_id}/disable", headers,
                        (requests.put, requests.patch))
    if res:
        return res
    return _try_requests(
        f"{api_base}/tasks/{task_id}", headers,
        (requests.put, requests.patch),
        payloads=({"is_enabled": False}, {"enabled": False}, {"status": "disabled"}),
    )


def enable_task(api_base, headers, task_id):
    res = _try_requests(f"{api_base}/tasks/{task_id}/enable", headers,
                        (requests.put, requests.patch))
    if res:
        return res
    return _try_requests(
        f"{api_base}/tasks/{task_id}", headers,
        (requests.put, requests.patch),
        payloads=({"is_enabled": True}, {"enabled": True}, {"status": "enabled"}),
    )


def update_cron(api_base, headers, task_id, task_name, task_command,
                target_cron, force_disabled=False):
    payload = {
        "name": task_name,
        "command": task_command,
        "cron_expression": target_cron,
    }
    if force_disabled:
        payload["is_enabled"] = False
        payload["enabled"] = False
    return _try_requests(
        f"{api_base}/tasks/{task_id}", headers,
        (requests.put, requests.patch),
        payloads=(payload,),
    )


# ---------- 单任务处理 ----------
def set_enabled_state(api_base, headers, task_id, task_name, want_enabled):
    if want_enabled:
        res = enable_task(api_base, headers, task_id)
        action, ok_msg, fail_msg = "恢复启用", "✅", "启用接口都失败"
    else:
        res = disable_task(api_base, headers, task_id)
        action, ok_msg, fail_msg = "禁用", "✅", "禁用接口都失败"
    print(f"🔓 {action} [{task_name}] ... " if want_enabled
          else f"🔒 {action} [{task_name}] ... ", end="")
    if res is not None:
        print(ok_msg)
        return True
    print(f"❌ {fail_msg}")
    return False


def sync_cron(api_base, headers, task, target_cron, force_disabled=False):
    task_id = task.get('id')
    task_name = task.get('name', '未知')
    task_command = task.get('command', '')
    current_cron = (task.get('cron_expression') or task.get('cron')
                    or task.get('schedule') or '')

    tag = "(禁用中) " if force_disabled else ""
    if current_cron == target_cron and not force_disabled:
        print(f"⏭️ {tag}[{task_name}] 已是 {target_cron}，跳过")
        return 'skip'

    print(f"🔧 修改{tag}[{task_name}] -> {target_cron} ... ", end="")
    res = update_cron(api_base, headers, task_id, task_name, task_command,
                      target_cron, force_disabled=force_disabled)
    if res is not None:
        print("✅ 成功！")
        return 'ok'
    print("❌ PUT/PATCH 接口都请求失败")
    return 'fail'


# ---------- 当前是否"晚于/等于 22:00" ----------
def is_after_cutoff(now=None):
    """判断当前时间是否 >= 22:00（进入禁用模式）"""
    now = now or datetime.datetime.now()
    cutoff = now.replace(hour=CUTOFF_HOUR, minute=CUTOFF_MINUTE, second=0, microsecond=0)
    return now >= cutoff


# ---------- 主流程 ----------
def main():
    API_BASE = os.environ.get("DAIDAI_API_BASE")
    TOKEN = os.environ.get("DAIDAI_TOKEN")

    if DRY_RUN and DRY_RUN_NO_FETCH:
        API_BASE = API_BASE or "http://dry-run.local"
        TOKEN = TOKEN or "dry-run-token"

    if not API_BASE or not TOKEN:
        print("❌ 缺少环境变量")
        return

    API_BASE = API_BASE.rstrip('/')
    headers = {"Authorization": f"Bearer {TOKEN}",
               "Content-Type": "application/json"}

    if DRY_RUN:
        print("=" * 60)
        print("🧪 干跑模式：只打印将要执行的操作，不会真正修改面板")
        print("   （只读 GET 仍会发送；如需完全离线加 DRY_RUN_NO_FETCH=1）")
        print("=" * 60)
    print(f"✅ 面板地址: {API_BASE}")

    now = datetime.datetime.now()
    after_cutoff = is_after_cutoff(now)

    enabled_count = sum(1 for v in JD_TASKS.values()
                        if _parse_task_state(v) != "disable")
    disabled_count = len(JD_TASKS) - enabled_count
    print(f"ℹ️ 当前生效配置：JD_TASKS={len(JD_TASKS)} 条"
          f"（启用 {enabled_count} 条 / 禁用 {disabled_count} 条）")
    print(f"🕒 当前时间: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    if after_cutoff:
        print(f"🌙 已过 {CUTOFF_HOUR:02d}:{CUTOFF_MINUTE:02d} → 本次将【禁用所有任务（白名单除外）】")
    else:
        print(f"☀️ 未到 {CUTOFF_HOUR:02d}:{CUTOFF_MINUTE:02d} → 本次将把所有任务执行时间统一设为 {TARGET_CRON}")
    print()

    tasks = get_all_tasks(API_BASE, headers)
    if not tasks:
        print("⚠️ 未获取到任务")
        return
    print(f"✅ 共 {len(tasks)} 个任务\n")

    # ---------- 检查 JD_TASKS 中配置了、但定时任务里不存在的任务 ----------
    remote_names = {t.get('name') for t in tasks if t.get('name')}
    missing_in_remote = [name for name in JD_TASKS if name not in remote_names]
    if not JD_TASKS:
        print("ℹ️ 提示：JD_TASKS 当前为空。\n")
    if missing_in_remote:
        print(f"⚠️ 以下 {len(missing_in_remote)} 个任务在 JD_TASKS 中配置了，"
              f"但定时任务列表中不存在（请检查名称是否写错）：")
        for name in missing_in_remote:
            state = _parse_task_state(JD_TASKS[name])
            state_mark = "启用" if state != "disable" else "禁用"
            print(f"   - {name}  (配置为{state_mark})")
        print()

    stats = {"disabled": 0, "enabled": 0, "updated": 0,
             "skip": 0, "failed": 0}
    out_of_list_disabled = []
    out_of_list_already_disabled = []
    failed_tasks = []

    # ================= 分支一：晚于/等于 22:00 → 禁用所有任务（白名单除外） =================
    if after_cutoff:
        print("🌙 【禁用模式】将所有任务禁用（白名单除外）...\n")
        for task in tasks:
            task_id = task.get('id')
            task_name = task.get('name', '未知')
            enabled = is_task_enabled(task)

            # ---------- 白名单任务：永远不受影响，保持启用 + 固定 cron ----------
            if task_name in WHITELIST:
                target_cron = WHITELIST[task_name]
                print(f"📌 (白名单) [{task_name}] 不受禁用模式影响，保持启用")
                if enabled is not True:
                    if set_enabled_state(API_BASE, headers, task_id,
                                         task_name, want_enabled=True):
                        stats["enabled"] += 1
                    else:
                        stats["failed"] += 1
                        failed_tasks.append(task_name)
                result = sync_cron(API_BASE, headers, task, target_cron)
                if result == 'ok':
                    stats["updated"] += 1
                elif result == 'skip':
                    stats["skip"] += 1
                else:
                    stats["failed"] += 1
                    failed_tasks.append(task_name)
                continue

            # ---------- 其他任务：全部禁用 ----------
            if enabled is False:
                print(f"⏭️ [{task_name}] 已禁用，跳过")
                stats["skip"] += 1
                if task_name not in JD_TASKS:
                    out_of_list_already_disabled.append(task_name)
                continue

            if set_enabled_state(API_BASE, headers, task_id, task_name, want_enabled=False):
                stats["disabled"] += 1
                if task_name not in JD_TASKS:
                    out_of_list_disabled.append(task_name)
            else:
                stats["failed"] += 1
                failed_tasks.append(task_name)

    # ================= 分支二：早于 22:00 → 统一设为 23:55 =================
    else:
        print(f"☀️ 【排程模式】将按 WHITELIST / JD_TASKS 设置执行时间...\n")
        for task in tasks:
            task_id = task.get('id')
            task_name = task.get('name', '未知')
            enabled = is_task_enabled(task)

            # ---------- 白名单任务（优先级最高，先于 JD_TASKS 判断） ----------
            if task_name in WHITELIST:
                target_cron = WHITELIST[task_name]
                if enabled is not True:
                    if set_enabled_state(API_BASE, headers, task_id,
                                         task_name, want_enabled=True):
                        stats["enabled"] += 1
                    else:
                        stats["failed"] += 1
                        failed_tasks.append(task_name)
                result = sync_cron(API_BASE, headers, task, target_cron)
                if result == 'ok':
                    stats["updated"] += 1
                elif result == 'skip':
                    stats["skip"] += 1
                else:
                    stats["failed"] += 1
                    failed_tasks.append(task_name)
                continue

            # ---------- JD_TASKS 中的任务（此时已排除白名单） ----------
            if task_name in JD_TASKS:
                state = _parse_task_state(JD_TASKS[task_name])

                if state == "disable":
                    # 配置为禁用：确保禁用，不动 cron
                    if enabled is not False:
                        if set_enabled_state(API_BASE, headers, task_id,
                                             task_name, want_enabled=False):
                            stats["disabled"] += 1
                        else:
                            stats["failed"] += 1
                            failed_tasks.append(task_name)
                    else:
                        print(f"⏭️ (禁用中) [{task_name}] 已禁用，跳过")
                        stats["skip"] += 1
                    continue

                # 配置为启用：启用 + 统一 cron
                if enabled is not True:
                    if set_enabled_state(API_BASE, headers, task_id,
                                         task_name, want_enabled=True):
                        stats["enabled"] += 1
                    else:
                        stats["failed"] += 1
                        failed_tasks.append(task_name)
                result = sync_cron(API_BASE, headers, task, TARGET_CRON)
                if result == 'ok':
                    stats["updated"] += 1
                elif result == 'skip':
                    stats['skip'] += 1
                else:
                    stats["failed"] += 1
                    failed_tasks.append(task_name)
                continue

            # ---------- 名单外任务 ----------
            if enabled is False:
                out_of_list_already_disabled.append(task_name)
                continue

            print(f"🔎 禁用(名单外) [{task_name}] ... ", end="")
            res = disable_task(API_BASE, headers, task_id)
            if res is not None:
                print("✅")
                stats["disabled"] += 1
                out_of_list_disabled.append(task_name)
            else:
                print("❌ 禁用接口都失败")
                stats["failed"] += 1
                failed_tasks.append(task_name)

    print("\n" + "=" * 50)
    summary_prefix = "🧪 [DRY-RUN] 预计完成" if DRY_RUN else "🎉 完成"
    mode_desc = "禁用模式（白名单除外）" if after_cutoff else f"排程模式({TARGET_CRON})"
    print(f"{summary_prefix} [{mode_desc}]：禁用 {stats['disabled']}，恢复启用 {stats['enabled']}，"
          f"修改 {stats['updated']}，跳过 {stats['skip']}，失败 {stats['failed']}")

    if out_of_list_disabled:
        print(f"\n🆕 名单外新禁用 ({len(out_of_list_disabled)} 个)：")
        for name in out_of_list_disabled:
            print(f"   - {name}")

    if out_of_list_already_disabled:
        print(f"\n💤 名单外已禁用 (未处理，{len(out_of_list_already_disabled)} 个)：")
        for name in out_of_list_already_disabled:
            print(f"   - {name}")

    if failed_tasks:
        print(f"\n❌ 失败任务 ({len(failed_tasks)} 个)：")
        for name in failed_tasks:
            print(f"   - {name}")


if __name__ == "__main__":
    main()
