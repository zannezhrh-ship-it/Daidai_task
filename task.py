import os
import random
import datetime
import socket
import requests
import json

print("🔴2026/12/01，22:51更新,提示不存在的JD_TASKS🔴")

# ================= 配置区 =================

WHITELIST = {
    "脚本控制": "01 0 * * *",
}

# ---------- 内置默认名单（当环境变量未设置时生效） ----------
# 值格式："时长,窗口,状态"
#   - 时长：分钟
#   - 窗口：0=不限，1=窗口1，2=窗口2
#   - 状态：e=enable（原 ENABLED_TASKS） / d=disable（原 DISABLED_TASKS）
#     也兼容写全称 enable / disable
# 示例：
#   "任务A": "5,0,e",
#   "任务B": "10,1,e",
#   "任务C": "3,0,d",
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

TIME_WINDOWS = [
    ("00:05", "03:35"),   # 时间段 1
    ("11:35", "18:35"),   # 时间段 2
]

# 每个窗口开始时间的随机抖动上限（分钟）
WINDOW_START_JITTER = [5, 5]

GAP_MINUTES = 2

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


# ---------- 时间窗口工具 ----------
def _to_minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _to_hhmm(total_minutes):
    total_minutes = total_minutes % (24 * 60)
    return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def _to_cron(total_minutes):
    total_minutes = total_minutes % (24 * 60)
    return f"{total_minutes % 60} {total_minutes // 60} * * *"


def _dur_of(v):
    if isinstance(v, str):
        return int(v.split(",")[0].strip())
    return int(v)


def _parse_task_spec(value):
    """解析任务值，返回 (时长, 允许窗口集合或None, 状态enable/disable)"""
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
        dur = int(parts[0])
        win = int(parts[1]) if len(parts) > 1 and parts[1] else 0
        raw_state = parts[2].lower() if len(parts) > 2 and parts[2] else "e"
        # 兼容 e/d 简写与 enable/disable 全称
        if raw_state in ("d", "disable", "disabled", "off", "0", "false"):
            state = "disable"
        else:
            state = "enable"
        allowed_set = {win - 1} if win in (1, 2) else None
        return dur, allowed_set, state
    return int(value), None, "enable"


def _is_disabled_task(name):
    """判断某任务在 JD_TASKS 中是否标记为 disable"""
    if name not in JD_TASKS:
        return False
    _, _, state = _parse_task_spec(JD_TASKS[name])
    return state == "disable"


def build_daily_schedule(seed_date=None):
    if seed_date is None:
        seed_date = datetime.date.today().isoformat()
    node_id = _get_node_id()
    seed = f"{node_id}|{seed_date}"
    rng = random.Random(seed)

    # ---- 1. 构建窗口基础信息（含起点抖动）----
    windows = []
    for idx, (start, end) in enumerate(TIME_WINDOWS):
        s, e = _to_minutes(start), _to_minutes(end)
        if e <= s:
            raise ValueError(f"时间窗口非法: {start}-{end}")
        jitter_max = WINDOW_START_JITTER[idx] if idx < len(WINDOW_START_JITTER) else 0
        jitter = rng.randint(0, jitter_max) if jitter_max > 0 else 0
        windows.append({"start": s, "end": e, "cursor": s + jitter,
                        "jitter": jitter})
        print(f"ℹ️ 窗口 {start}-{end} 实际开始时间 {_to_hhmm(s + jitter)}（抖动 {jitter} 分钟）")

    # ---- 2. 按窗口约束分组（只取 enable 状态的任务）----
    pinned = {i: [] for i in range(len(windows))}
    free_tasks = []
    for name, value in JD_TASKS.items():
        dur, allowed_set, state = _parse_task_spec(value)
        if state == "disable":
            continue  # 禁用任务不参与随机排程
        if allowed_set is None:
            free_tasks.append((name, dur))
        else:
            for wi in allowed_set:
                pinned[wi].append((name, dur))

    def _assign_free_windows():
        tmp_cursor = [w["cursor"] for w in windows]
        assign = {}
        free_list = list(free_tasks)
        rng.shuffle(free_list)
        for name, dur in free_list:
            candidates = [i for i in range(len(windows))
                          if tmp_cursor[i] + dur <= windows[i]["end"]]
            if candidates:
                pick = rng.choice(candidates)
            else:
                pick = max(range(len(windows)),
                           key=lambda i: windows[i]["end"] - tmp_cursor[i])
            assign[name] = pick
            tmp_cursor[pick] += dur + GAP_MINUTES
        return assign

    def _try_arrange():
        free_assign = _assign_free_windows()
        wl = [dict(w) for w in windows]
        sch, sch_win = {}, {}

        for wi in range(len(wl)):
            items = list(pinned[wi])
            for name, dur in free_tasks:
                if free_assign.get(name) == wi:
                    items.append((name, dur))
            rng.shuffle(items)
            for name, dur in items:
                w = wl[wi]
                start_at = w["cursor"]
                w["cursor"] = start_at + dur + GAP_MINUTES
                sch[name] = _to_cron(start_at)
                sch_win[name] = wi + 1

        ok = all(wl[i]["cursor"] <= wl[i]["end"] for i in range(len(wl)))
        return sch, sch_win, wl, ok

    # ---- 3. 随机重试，找无溢出的排列 ----
    best = None
    ok = False
    MAX_RETRY = 200
    for attempt in range(MAX_RETRY):
        sch, sch_win, wl, ok = _try_arrange()
        if ok:
            best = (sch, sch_win, wl)
            if attempt > 0:
                print(f"ℹ️ 第 {attempt + 1} 次随机排程找到可行解")
            break
        if best is None:
            best = (sch, sch_win, wl)

    if not ok:
        print("⚠️ 多次随机排程仍溢出，退化为按时长降序排程")
        wl = [dict(w) for w in windows]
        all_items = []
        for wi in range(len(windows)):
            for name, dur in pinned[wi]:
                all_items.append((name, dur, wi))
        for name, dur in free_tasks:
            all_items.append((name, dur, None))
        all_items.sort(key=lambda x: x[1], reverse=True)

        sch, sch_win = {}, {}
        for name, dur, fixed_wi in all_items:
            if fixed_wi is not None:
                pick = fixed_wi
            else:
                fitted = [i for i in range(len(wl))
                          if wl[i]["cursor"] + dur <= wl[i]["end"]]
                if fitted:
                    pick = max(fitted,
                               key=lambda i: wl[i]["end"] - wl[i]["cursor"])
                else:
                    pick = max(range(len(wl)),
                               key=lambda i: wl[i]["end"] - wl[i]["cursor"])
            w = wl[pick]
            start_at = w["cursor"]
            w["cursor"] = start_at + dur + GAP_MINUTES
            sch[name] = _to_cron(start_at)
            sch_win[name] = pick + 1

        schedule, schedule_windows = sch, sch_win
    else:
        schedule, schedule_windows, wl = best

    # ---- 4. 打印窗口使用情况 ----
    for (start, end), w in zip(TIME_WINDOWS, wl):
        used = w["cursor"] - w["start"]
        cap = w["end"] - w["start"]
        if w["cursor"] > w["end"]:
            print(f"⚠️ 窗口 {start}-{end} 溢出：需 {used} 分钟 > 容量 {cap} 分钟")
        else:
            print(f"ℹ️ 窗口 {start}-{end}：已排 {used}/{cap} 分钟")

    print(f"🔑 当前容器种子: node_id={node_id} | seed={seed}")
    return schedule, schedule_windows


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
        _, _, state = _parse_task_spec(val)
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
    if current_cron == target_cron:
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

    enabled_count = sum(1 for v in JD_TASKS.values()
                        if _parse_task_spec(v)[2] != "disable")
    disabled_count = len(JD_TASKS) - enabled_count
    print(f"ℹ️ 当前生效配置：JD_TASKS={len(JD_TASKS)} 条"
          f"（启用 {enabled_count} 条 / 禁用 {disabled_count} 条）")

    today = datetime.date.today().isoformat()
    daily_cron, daily_windows = build_daily_schedule(seed_date=today)
    print(f"\n📅 今日({today})随机排程（仅启用名单）：")
    for name, cron in sorted(
            daily_cron.items(),
            key=lambda kv: _to_minutes(f"{int(kv[1].split()[1]):02d}:{int(kv[1].split()[0]):02d}")):
        w = daily_windows.get(name, 0)
        wmark = {1: "🟢窗口1", 2: "🔵窗口2"}.get(w, "⚪—")
        dur = _dur_of(JD_TASKS.get(name, 0))
        print(f"   {cron:>14}  {wmark}  {name}  ({dur}分钟)")

    if WHITELIST:
        print(f"\n📌 固定定时任务（白名单）：")
        for name, cron in sorted(
                WHITELIST.items(),
                key=lambda kv: _to_minutes(f"{int(kv[1].split()[1]):02d}:{int(kv[1].split()[0]):02d}")):
            print(f"   {cron:>14}  📌 {name}")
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
        print("ℹ️ 提示：JD_TASKS 当前为空，所有非白名单任务都会被禁用。\n")
    if missing_in_remote:
        print(f"⚠️ 以下 {len(missing_in_remote)} 个任务在 JD_TASKS 中配置了，"
              f"但定时任务列表中不存在（请检查名称是否写错）：")
        for name in missing_in_remote:
            dur, _, state = _parse_task_spec(JD_TASKS[name])
            state_mark = "启用" if state != "disable" else "禁用"
            print(f"   - {name}  ({dur}分钟, 配置为{state_mark})")
        print()

    stats = {"disabled": 0, "enabled": 0, "updated": 0,
             "skip": 0, "failed": 0}
    out_of_list_disabled = []
    out_of_list_already_disabled = []
    failed_tasks = []

    for task in tasks:
        task_id = task.get('id')
        task_name = task.get('name', '未知')
        enabled = is_task_enabled(task)

        # ---------- JD_TASKS 中的任务：按状态区分 ----------
        if task_name in JD_TASKS:
            dur, _, state = _parse_task_spec(JD_TASKS[task_name])

            if state == "disable":
                # 原 DISABLED_TASKS 分支：确保禁用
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

            # 原 ENABLED_TASKS 分支：启用 + 随机排程
            target_cron = daily_cron.get(task_name)
            if not target_cron:
                print(f"⚠️ [{task_name}] 无当日排程，跳过")
                continue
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
                stats['skip'] += 1
            else:
                stats["failed"] += 1
                failed_tasks.append(task_name)
            continue

        # ---------- 白名单任务 ----------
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
    print(f"{summary_prefix}：禁用 {stats['disabled']}，恢复启用 {stats['enabled']}，"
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
