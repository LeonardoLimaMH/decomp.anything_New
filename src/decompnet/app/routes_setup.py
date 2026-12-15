"""Installs, agent sessions, and settings.

Setup installs toolchains and agent CLIs and starts or stops the helper agents that work on a project; this is where the
page does that. A start is a job as soon as it can take minutes (an install), a plain call when it can't.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import hostenv, toolchains
from ..network import NetworkError
from . import agents, aiaccounts, connect
from .agenttools import forget
from .serverctx import (
    ServerContext,
    _session_options,
    _spread,
)


def register(ctx: ServerContext) -> None:
    net = ctx.net
    manager = ctx.manager
    jobs = ctx.jobs
    settings = ctx.settings
    mcp = ctx.mcp
    mcp_url = ctx.mcp_url
    guard = ctx.guard
    body = ctx.body
    fail = ctx.fail
    @mcp.custom_route("/api/toolchain", methods=["POST"])
    async def api_toolchain(request: Request) -> Response:
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        tid, accept = str(data.get("id", "")), bool(data.get("accept_license"))
        return JSONResponse({"job": jobs.start("toolchain", lambda log: (toolchains.install(tid, accept_license=accept, log=log)
                                                                         and {"id": tid}))})

    @mcp.custom_route("/api/agents/install", methods=["POST"])
    async def api_agent_install(request: Request) -> Response:
        if (bad := guard(request, write=True)):
            return bad
        kind = agents.KINDS.get(agents.kind_id(str((await body(request)).get("kind", ""))))
        if kind is None or not kind.install:
            return fail(ValueError("nothing to install"))
        cmd = kind.install["windows" if sys.platform == "win32" else "unix"]
        env = None
        if sys.platform == "win32":
            env = dict(os.environ, PATH=agents.search_path())  # Node.js installed since the app started counts
            if cmd.startswith("npm ") and not shutil.which("npm", path=env["PATH"]):
                return fail(ValueError(f"{kind.name} is installed with npm: install Node.js from https://nodejs.org "
                                       "first (the LTS version), then try again"))

        def work(log):
            log(f"$ {cmd}")
            if sys.platform == "win32":
                # Node.js's npm is a PowerShell script (npm.ps1) that Windows' default execution policy won't run;
                # output as UTF-8 so it reads right here; never wait at a prompt nobody sees
                argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                        f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; {cmd}"]
            else:
                argv = ["bash", "-lc", cmd]
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", env=env)
            try:
                for line in proc.stdout or ():
                    log(line.rstrip())
                if proc.wait() != 0:
                    raise RuntimeError(f"the installer exited with code {proc.returncode}")
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()  # the pipe's file object, not left for the garbage collector
            forget(kind.id)  # ask the new install for its version next time
            return {"kind": kind.id}
        return JSONResponse({"job": jobs.start("agent-install", work)})

    @mcp.custom_route("/api/agents/start", methods=["POST"])
    async def api_agents_start(request: Request) -> Response:
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        kind, slug = str(data.get("kind", "")), str(data.get("slug", ""))
        given = data.get("options") or {}
        options = {k: v for k, v in given.items() if k in ("model", "per_session", "account", "auto_resume")}
        if given.get("max_insns"):  # only functions of up to this many instructions (a slow or small model)
            try:
                options["max_insns"] = max(1, int(given["max_insns"]))
            except (TypeError, ValueError):
                return fail(ValueError("max_insns is a number of instructions, like 100"))
        if given.get("claim_order"):  # this helper's own order, ahead of the project's (e.g. untried)
            from ..network import STRATEGIES
            if str(given["claim_order"]) not in STRATEGIES:
                return fail(ValueError(f"claim_order must be one of {', '.join(STRATEGIES)}"))
            options["claim_order"] = str(given["claim_order"])
        options.setdefault("per_session", settings.data.get("per_session", agents.PER_SESSION))
        if options.get("account") and kind in aiaccounts.PROVIDERS:  # an account picked in the launcher
            acc = str(options["account"])
            row = next((a for a in manager.accounts.list(kind) if a["id"] == acc), None)
            if row is None or not row["signed_in"]:
                return fail(ValueError(f"that {aiaccounts.PROVIDERS[kind].name} account isn't signed in: "
                                       "sign it in on the Agents page first"))
            options["account"] = acc
        else:
            options.pop("account", None)  # automatic: the least busy account with quota
        if not options.get("model") and (helper := (settings.data.get("helper_models") or {}).get(kind)):
            options["model"] = helper  # the model set for this agent on the Agents page (AI accounts)
        count = max(1, min(int(data.get("count", 1)), 8))
        picked: list[str] = []
        try:
            net.project_row(slug)
            if kind == "api":
                picked = [str(e) for e in (given.get("endpoints") or ([given["endpoint"]] if given.get("endpoint") else []))]
                plan = _spread(settings, manager, picked, count, given)
                ids = [sid for entry, n in plan for sid in manager.start(kind, slug, n, options | _session_options(entry))]
            else:
                ids = manager.start(kind, slug, count, options)
        except (NetworkError, ValueError) as e:
            return fail(e)
        # remembered, so the next start is one click; models typed in come back as suggestions
        model = str(options.get("model") or "")
        settings.data["launcher"] = {"kind": kind, "model": model, "count": count} | ({"endpoints": picked} if picked else {})
        if model and kind != "api":
            recent = settings.data.setdefault("recent_models", {}).setdefault(kind, []) or []
            settings.data["recent_models"][kind] = [model, *[m for m in recent if m != model][:7]]
        settings.save()
        return JSONResponse({"started": ids})

    @mcp.custom_route("/api/connect", methods=["GET", "POST"])
    async def api_connect(request: Request) -> Response:
        """Your agents (Claude Code, Codex, ...) with decomp.anything's tools: whether they have them, and adding them."""
        if (bad := guard(request, write=request.method == "POST")):
            return bad
        if request.method == "POST":
            kind = str((await body(request)).get("id", ""))
            try:
                msg = await anyio.to_thread.run_sync(lambda: connect.connect(kind))
            except (ValueError, OSError, subprocess.TimeoutExpired) as e:
                return fail(e)
            return JSONResponse({"ok": True, "message": msg})

        def rows():
            from concurrent.futures import ThreadPoolExecutor

            found = [a for a in agents.detect() if a["id"] in connect.LABEL]
            with ThreadPoolExecutor(len(found) or 1) as pool:  # each agent's own CLI answers; ask them all at once
                linked = list(pool.map(lambda a: a["installed"] and connect.status(a["id"]), found))
            return [{"id": a["id"], "name": a["name"], "installed": a["installed"], "connected": ok,
                     "command": connect.shown(a["id"])} for a, ok in zip(found, linked, strict=False)]
        if (host := hostenv.host_bridge()) is not None:  # the user's agents live outside decomp.anything's Linux
            return JSONResponse({"agents": [], "bridge": host, "host_bridge": host, **hostenv.info()})
        return JSONResponse({"agents": await anyio.to_thread.run_sync(rows), "bridge": connect.bridge_command()})

    @mcp.custom_route("/api/ai/accounts", methods=["GET", "POST"])
    async def api_ai_accounts(request: Request) -> Response:
        """The accounts Claude Code, Codex and Antigravity helpers run on, and the model each one uses by default:
        list them, sign one in (a new one, or again), paste the code a sign-in page gave, switch one on or off for
        helpers, sign one out or remove it (its sessions stop), set the helpers' model."""
        if (bad := guard(request, write=request.method == "POST")):
            return bad
        acc = manager.accounts
        if request.method == "POST":
            data = await body(request)
            action, kind = str(data.get("action") or ""), str(data.get("kind") or "")
            aid = str(data.get("id") or "") or None
            try:
                if action == "policy":  # what happens when an account runs out of quota
                    standins = [str(k) for k in data.get("standins") or [] if str(k) in aiaccounts.PROVIDERS]
                    settings.data["quota_failover"] = {"account": bool(data.get("account", True)),
                                                       "provider": bool(data.get("provider")) and bool(standins),
                                                       "standins": standins}
                    settings.save()
                elif action != "cancel" and action != "code" and kind not in aiaccounts.PROVIDERS:
                    raise ValueError(f"accounts aren't managed for {kind!r}")
                if action == "policy":
                    pass  # (saved above)
                elif action in ("add", "signin"):
                    await anyio.to_thread.run_sync(lambda: acc.start_login(kind, None if action == "add" else aid))
                elif action == "code":
                    await anyio.to_thread.run_sync(lambda: acc.submit_code(str(data.get("code") or "")))
                elif action == "cancel":
                    acc.cancel_login()
                elif action in ("enable", "disable") and aid:
                    acc.set_enabled(kind, aid, action == "enable")
                elif action == "rename" and aid:
                    acc.rename(kind, aid, str(data.get("name") or ""))
                elif action == "quota_back" and aid:  # the user knows its quota is back
                    acc.mark_back(kind, aid)
                elif action == "remove" and aid:
                    live = ("starting", "working", "waiting", "quota")
                    for s in list(manager.sessions.values()):
                        if s.kind == kind and (s.options.get("account") or aiaccounts.MAIN) == aid and s.state in live:
                            manager.stop(s.id)
                    await anyio.to_thread.run_sync(lambda: acc.remove(kind, aid))
                elif action == "model":
                    models = settings.data.setdefault("helper_models", {})
                    model = str(data.get("model") or "").strip()
                    if kind == "codex":
                        model = model.lower()
                    if model:
                        models[kind] = model
                    else:
                        models.pop(kind, None)
                    settings.save()
                else:
                    raise ValueError(f"unknown action {action!r}")
            except (ValueError, OSError, subprocess.TimeoutExpired) as e:
                return fail(e)

        def listing():
            return {k: {"name": p.name, "paste": p.paste, "accounts": acc.list(k),
                        "model": (settings.data.get("helper_models") or {}).get(k, "")}
                    for k, p in aiaccounts.PROVIDERS.items()}
        return JSONResponse({"kinds": await anyio.to_thread.run_sync(listing),
                             "login": acc.login.snapshot() if acc.login else None,
                             "policy": manager.quota_policy()})

    @mcp.custom_route("/api/agents/session", methods=["POST"])
    async def api_agents_session(request: Request) -> Response:
        """One helper's settings: carry on by itself when its quota comes back (auto_resume), or carry on now."""
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        sid = str(data.get("id") or "")
        if sid not in manager.sessions:
            return fail(ValueError(f"no helper {sid!r}"))
        if "auto_resume" in data:
            manager.set_auto_resume(sid, bool(data["auto_resume"]))
        if data.get("action") == "resume":
            manager.resume_now(sid)
        return JSONResponse({"ok": True})

    @mcp.custom_route("/api/agents/token", methods=["POST"])
    async def api_agents_token(request: Request) -> Response:
        """An identity for an agent the user talks to, connecting through `decomp mcp`."""
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        try:
            agent, token = net.chat_agent(str(data.get("name") or "chat"))
        except NetworkError as e:
            return fail(e)
        return JSONResponse({"agent": agent.name, "token": token, "url": mcp_url})

    @mcp.custom_route("/api/agents/stop", methods=["POST"])
    async def api_agents_stop(request: Request) -> Response:
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        if data.get("remove"):
            manager.remove(str(data.get("id")))
        elif data.get("slug"):  # every helper on one project
            for s in list(manager.sessions.values()):
                if s.slug == data["slug"] and s.state in ("starting", "working", "waiting", "quota"):
                    manager.stop(s.id)
        else:
            manager.stop(data.get("id") or None)
        return JSONResponse({"ok": True})

    @mcp.custom_route("/api/settings", methods=["POST"])
    async def api_settings(request: Request) -> Response:
        if (bad := guard(request, write=True)):
            return bad
        data = await body(request)
        if isinstance(data.get("api"), dict):  # (before 0.10.1: the one endpoint there was) the first one
            first = settings.endpoints()[0]["id"] if settings.endpoints() else ""
            settings.save_endpoint(data["api"] | {"id": first})
        if isinstance(data.get("endpoint"), dict):
            settings.save_endpoint(data["endpoint"])
        if data.get("remove_endpoint"):
            settings.remove_endpoint(str(data["remove_endpoint"]))
            for sid, sess in list(manager.sessions.items()):  # its sessions stop with it
                if sess.kind == "api" and sess.options.get("endpoint") == str(data["remove_endpoint"]):
                    manager.stop(sid)
        if "per_session" in data:
            settings.data["per_session"] = max(1, min(int(data["per_session"]), 20))
        if "autopilot" in data:
            settings.data["autopilot"] = bool(data["autopilot"])
        if "budget_usd" in data:
            settings.data["budget_usd"] = max(0.0, float(data["budget_usd"] or 0))
        if "auto_update" in data:
            settings.data["auto_update"] = bool(data["auto_update"])
        if "auto_update_rea" in data:
            settings.data["auto_update_rea"] = bool(data["auto_update_rea"])
        if "check_updates" in data:
            settings.data["check_updates"] = bool(data["check_updates"])
        settings.save()
        return JSONResponse(settings.public())

