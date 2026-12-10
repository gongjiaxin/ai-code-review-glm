#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ai-code-review-glm 本地测试版(单文件)
=====================================
流程:GitLab MR Webhook -> git diff -> 智谱 GLM 审查 -> 评论写回 MR

依赖安装:
    pip install -r requirements.txt

启动:
    python review.py                # 使用同目录 config.yaml
    python review.py --port 9000    # 临时改端口
    python review.py --config D:/path/to/my.yaml

接口:
    POST /webhook   GitLab Webhook 入口(X-Gitlab-Token 鉴权)
    GET  /healthz   健康检查
    GET  /tasks     查看最近任务状态(调试用)
"""
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import uvicorn
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

# Windows 控制台(GBK)中文显示修正
for _stream in (sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.yaml"

# ---------------- 配置 ----------------
CFG = {}          # 启动时由 load_config() 填充
EXECUTOR = None   # 线程池
TASK_LOG = deque(maxlen=50)          # 最近任务状态(内存)
_RUNNING = set()                     # (project_id, iid, sha) 去重
_LOCK = threading.Lock()


def load_config(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    zai = raw.get("zai") or {}
    gl = raw.get("gitlab") or {}
    srv = raw.get("server") or {}

    # GitLab 地址规范化:只填域名时自动补 https://
    gl_url = str(gl.get("url") or "").strip().rstrip("/")
    if gl_url and "://" not in gl_url:
        gl_url = "https://" + gl_url

    cfg = {
        "zai_base_url": str(zai.get("base_url") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/"),
        "zai_api_key": str(zai.get("api_key") or ""),
        "model": str(zai.get("model") or "glm-5.3-flash"),
        "timeout": int(zai.get("timeout") or 120),
        "gitlab_url": gl_url,
        "gitlab_token": str(gl.get("token") or ""),
        "webhook_secret": str(gl.get("webhook_secret") or ""),
        "port": int(srv.get("port") or 8000),
        "workers": int(srv.get("workers") or 2),
        "diff_max_chars": int(srv.get("diff_max_chars") or 60000),
        "allowed_projects": [p.strip() for p in str(srv.get("allowed_projects") or "").split(",") if p.strip()],
    }
    # 环境变量优先级高于 config.yaml(可选)
    for env_key, cfg_key in (("ZAI_API_KEY", "zai_api_key"),
                             ("GITLAB_TOKEN", "gitlab_token"),
                             ("WEBHOOK_SECRET", "webhook_secret")):
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]
    return cfg


# ---------------- GLM 调用 ----------------
SYSTEM_PROMPT = (
    "你是一位资深代码审查专家。请审查用户提供的 git diff,输出中文审查意见。\n"
    "要求:\n"
    "1. 用 Markdown 输出,按严重程度分节:🔴 必须修改 / 🟡 建议优化 / 🟢 值得肯定;\n"
    "2. 每条意见注明涉及文件与大致位置,说明理由,必要时给出修改示例;\n"
    "3. 只关注实质性缺陷:逻辑错误、安全隐患、性能问题、边界条件、命名与可维护性;\n"
    "4. 不要复述 diff 内容,不要空泛表扬;没有问题就明确说“本次变更未发现明显问题”。"
)


def truncate_diff(diff: str, max_chars: int) -> str:
    if len(diff) <= max_chars:
        return diff
    head = diff[: int(max_chars * 0.7)]
    tail = diff[-int(max_chars * 0.25):]
    return head + "\n...[diff 过长,中间部分已截断]...\n" + tail


def call_glm(user_content: str):
    """调用智谱 GLM,返回 (回复文本, usage)。兼容 reasoning_content 模型。"""
    url = f"{CFG['zai_base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {CFG['zai_api_key']}", "Content-Type": "application/json"}
    payload = {
        "model": CFG["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.2,
        "max_tokens": 4096,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=CFG["timeout"])
    resp.raise_for_status()
    data = resp.json()
    msg = data["choices"][0]["message"]
    content = msg.get("content") or ""
    if not content and msg.get("reasoning_content"):
        content = str(msg["reasoning_content"])
    usage = data.get("usage") or {}
    return content.strip(), usage


# ---------------- Git 操作 ----------------
def run_git(args, cwd=None, timeout=600):
    result = subprocess.run(
        ["git"] + args, cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {result.stderr.strip()[:500]}")
    return result.stdout


def auth_repo_url(project_path: str) -> str:
    base = CFG["gitlab_url"]
    token = CFG["gitlab_token"]
    return f"{base.split('://')[0]}://oauth2:{token}@{base.split('://', 1)[1]}/{project_path}.git"


# ---------------- 审查任务 ----------------
import argparse
import shutil


def get_mr_diff(task):
    """克隆仓库并生成 merge-base diff。返回 (diff文本, 临时目录路径)。"""
    repo_dir = tempfile.mkdtemp(prefix="aireview_")
    url = auth_repo_url(task["project_path"])
    try:
        run_git(["clone", "--quiet", url, repo_dir], timeout=900)
        run_git(["fetch", "origin", "--quiet"], cwd=repo_dir, timeout=300)
        merge_base = run_git(
            ["merge-base", f"origin/{task['target_branch']}", task["mr_sha"]],
            cwd=repo_dir,
        ).strip()
        diff = run_git(
            ["diff", f"{merge_base}..{task['mr_sha']}", "--no-color"], cwd=repo_dir
        )
        return diff, repo_dir
    except Exception:
        shutil.rmtree(repo_dir, ignore_errors=True)
        raise


def post_comment(task, body):
    url = (f"{CFG['gitlab_url']}/api/v4/projects/{task['project_id']}"
           f"/merge_requests/{task['iid']}/notes")
    resp = requests.post(url, headers={"PRIVATE-TOKEN": CFG["gitlab_token"]},
                         json={"body": body}, timeout=30)
    resp.raise_for_status()


def review_task(task):
    key = (task["project_id"], task["iid"], task["mr_sha"])
    status = {"key": list(key), "project": task["project_path"],
              "mr": task["iid"], "commit": task["mr_sha"][:8],
              "state": "running", "detail": ""}
    TASK_LOG.append(status)
    print(f"[review] 开始 project={task['project_path']} !{task['iid']} "
          f"commit={task['mr_sha'][:8]}")
    repo_dir = None
    try:
        diff, repo_dir = get_mr_diff(task)
        if not diff.strip():
            raise RuntimeError("diff 为空(可能没有代码变更)")
        truncated = truncate_diff(diff, CFG["diff_max_chars"])
        user_content = (f"目标分支: {task['target_branch']}\n"
                        f"源分支:   {task['source_branch']}\n\n"
                        f"```diff\n{truncated}\n```")
        print(f"[review] diff {len(diff)} 字符 → 调用 GLM({CFG['model']}) ...")
        comment, usage = call_glm(user_content)
        print(f"[review] GLM 返回 {len(comment)} 字符, "
              f"tokens={usage.get('total_tokens')}")
        post_comment(task, f"## 🤖 AI 代码审查(GLM)\n\n{comment}")
        status["state"] = "done"
        status["detail"] = "评论已发布"
        print(f"[review] 完成 !{task['iid']}")
    except Exception as e:
        status["state"] = "failed"
        status["detail"] = str(e)[:300]
        print(f"[review] 失败 !{task['iid']}: {e}")
        try:
            post_comment(task,
                         "## ❌ AI 代码审查失败\n\n```\n"
                         f"{str(e)[:800]}\n```\n请检查服务日志。")
        except Exception as ce:
            print(f"[review] 失败评论也未发出: {ce}")
    finally:
        if repo_dir:
            shutil.rmtree(repo_dir, ignore_errors=True)
        with _LOCK:
            _RUNNING.discard(key)


# ---------------- Web 服务 ----------------
app = FastAPI(title="ai-code-review-glm-local", docs_url=None, redoc_url=None)


@app.post("/webhook")
async def webhook(request: Request):
    token = request.headers.get("X-Gitlab-Token", "")
    if not CFG["webhook_secret"] or token != CFG["webhook_secret"]:
        return JSONResponse({"error": "invalid token"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)

    if payload.get("object_kind") != "merge_request":
        return {"status": "ignored", "reason": payload.get("object_kind")}
    attrs = payload.get("object_attributes") or {}
    action = attrs.get("action")
    if action in ("close", "merge"):
        return {"status": "ignored", "reason": f"action={action}"}

    project = payload.get("project") or {}
    project_id = project.get("id")
    project_path = project.get("path_with_namespace") or ""
    iid = attrs.get("iid")
    mr_sha = (attrs.get("last_commit") or {}).get("id") or ""
    if not (project_id and iid and mr_sha):
        return JSONResponse({"error": "missing fields"}, status_code=400)

    if CFG["allowed_projects"] and project_path not in CFG["allowed_projects"]:
        return {"status": "ignored", "reason": f"project {project_path} not allowed"}

    key = (project_id, iid, mr_sha)
    with _LOCK:
        if key in _RUNNING:
            return {"status": "duplicate_skipped"}
        _RUNNING.add(key)

    task = {"project_id": project_id, "project_path": project_path,
            "iid": iid, "mr_sha": mr_sha,
            "source_branch": attrs.get("source_branch") or "",
            "target_branch": attrs.get("target_branch") or ""}
    EXECUTOR.submit(review_task, task)
    return {"status": "accepted", "project": project_path,
            "mr_iid": iid, "commit": mr_sha[:8]}


@app.get("/healthz")
def healthz():
    return {"status": "ok", "model": CFG.get("model"),
            "endpoint": CFG.get("zai_base_url")}


@app.get("/tasks")
def tasks_view():
    with _LOCK:
        return {"tasks": list(TASK_LOG), "running": len(_RUNNING)}


# ---------------- 启动入口 ----------------
def main():
    global CFG, EXECUTOR
    ap = argparse.ArgumentParser(description="ai-code-review-glm 本地测试版")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH),
                    help="配置文件路径(默认:脚本同目录 config.yaml)")
    ap.add_argument("--port", type=int, default=None,
                    help="监听端口(覆盖 config.yaml 的 server.port)")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"❌ 配置文件不存在: {cfg_path}")
        sys.exit(1)
    CFG = load_config(cfg_path)

    missing = [k for k in ("gitlab_url", "gitlab_token", "webhook_secret")
               if not CFG[k]]
    if missing:
        print(f"❌ config.yaml 缺少必填项: {', '.join(missing)}")
        sys.exit(1)
    if not CFG["zai_api_key"]:
        print("⚠️  未配置 zai.api_key:Webhook 可接收,但审查会失败(可先测链路)")

    EXECUTOR = ThreadPoolExecutor(max_workers=CFG["workers"])
    port = args.port or CFG["port"]

    print("=" * 56)
    print(" ai-code-review-glm 本地测试版")
    print(f"   配置:   {cfg_path}")
    print(f"   端点:   {CFG['zai_base_url']}")
    print(f"   模型:   {CFG['model']}")
    print(f"   GitLab: {CFG['gitlab_url']}")
    print(f"   监听:   http://0.0.0.0:{port}  (POST /webhook)")
    print("=" * 56)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()



